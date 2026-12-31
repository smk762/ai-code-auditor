"""What the merge route and the landing queue share (#2660): the queue's config, and the PRs the route queued by merge rank.

The route (``server_merge``) writes an entry with :func:`enter` once every one of its conditions held, and no one else
does. The queue (``landing_queue``) reads them, asks the conditions again, and ends them with :func:`drop`. They are in
``reports/landing_by_rank.json`` with a lock of its own, held for a write only: a queue pass holds the queue's own lock for
minutes, and the route never waits for that. A commit that left the queue for good is remembered for :data:`KEEP_LEFT`, so
its agent can't bring it back. This file is merge policy (``protected_paths.MERGE_POLICY``).
"""
from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import fsutil, pr_labels

HOLDS = frozenset({pr_labels.NEEDS_HUMAN, pr_labels.HUMAN_ONLY, pr_labels.TEST_FAILING})
PARKED = frozenset({pr_labels.WAITING_FOR_PR, pr_labels.BLOCKED_BY_DEV})
NOT_BY_RANK = HOLDS | PARKED  # the route asks for the evidence itself
UNPROVEN = pr_labels.EVIDENCE_REASONS | {pr_labels.NEEDS_EVIDENCE, pr_labels.LEGACY_EVIDENCE, pr_labels.SWEEP_FAILED}
# On a PR when a person approves it, one of these turns the approval down; put on later, it makes the PR wait.
# Not the touches-* labels: they say what a PR changes, and stay on once a person took needs-human off.
BLOCKING = NOT_BY_RANK | UNPROVEN
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "landing_queue.yaml"
ENTRIES_NAME, ENTRIES_LOCK = "landing_by_rank.json", "landing_by_rank.lock"
KEEP_LEFT = timedelta(days=30)


@dataclass(frozen=True)
class Config:
    enabled: bool
    repos: tuple[str, ...]
    approvers: frozenset[str]  # lowercased
    max_batch: int
    ci_timeout: timedelta
    workflows: frozenset[str]
    by_rank: bool = False  # the merge route hands its PRs over


def load_config(path: Path = CONFIG_PATH) -> Config:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    cfg = Config(enabled=raw["enabled"] is True, repos=tuple(map(str, raw["repos"])),
                 approvers=frozenset(str(a).lower() for a in raw["approvers"]), max_batch=int(raw["max_batch"]),
                 ci_timeout=timedelta(minutes=float(raw["ci_timeout_minutes"])),
                 workflows=frozenset(map(str, raw["workflows"])), by_rank=raw.get("by_rank") is True)
    if not cfg.workflows or cfg.max_batch < 1:
        raise ValueError(f"{path.name}: a batch needs at least one PR and one workflow that tests it")
    return cfg


def when(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def out_dir(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def takes(repo: str) -> bool:
    """Whether the merge route hands *repo*'s PRs to the queue. Raises when the config can't be read."""
    from auditor import profile

    if profile.active() is not None:
        return False
    cfg = load_config()
    return cfg.enabled and cfg.by_rank and repo in cfg.repos


def _entries(out: Path) -> dict[str, Any]:
    """``{repo: {"queued": {PR: entry}, "left": {commit: {pr, why, at}}}}``. Raises when it can't be read."""
    try:
        return dict(json.loads((out / ENTRIES_NAME).read_bytes()))
    except FileNotFoundError:
        return {}


@contextmanager
def _editing(repo: str, output_dir: str | Path | None) -> Iterator[dict[str, Any]]:
    """*repo*'s part of the entry file, saved when the block ends. Its lock is held for that long only."""
    out = out_dir(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    with (out / ENTRIES_LOCK).open("w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        whole = _entries(out)
        before = json.dumps(whole, sort_keys=True)
        yield whole.setdefault(repo, {"queued": {}, "left": {}})
        if json.dumps(whole, sort_keys=True) != before:
            fsutil.atomic_write_text(out / ENTRIES_NAME, json.dumps(whole, indent=1, sort_keys=True))


def read_entries(output_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """The PRs queued by rank: repo → PR number → its commit, title, agent and when it was queued."""
    return {repo: got["queued"] for repo, got in _entries(out_dir(output_dir)).items()}


def turned_away(repo: str, head: str, output_dir: str | Path | None = None) -> str:
    """Why this commit left the queue for good, or ""."""
    return str(_entries(out_dir(output_dir)).get(repo, {}).get("left", {}).get(head, {}).get("why", ""))


def enter(repo: str, pr: int, head: str, *, title: str, agent: str, output_dir: str | Path | None, now: datetime) -> str:
    """Queue *pr* at *head* for *agent*, for the merge route, which checked it. The same commit asked for again keeps
    its place. Why it isn't taken when this commit left for good, else ""."""
    if not head or not agent:
        raise ValueError("an entry names a commit and an agent")
    with _editing(repo, output_dir) as mine:
        if head in mine["left"]:
            return str(mine["left"][head]["why"])
        old = mine["queued"].get(str(pr), {})
        if (old.get("head"), old.get("agent")) != (head, agent):
            mine["queued"][str(pr)] = {"head": head, "title": title, "agent": agent,
                                       "at": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return ""


def drop(repo: str, pr: int, head: str, *, output_dir: str | Path | None, now: datetime, for_good: str = "") -> None:
    """End the entry for *pr* at *head*; one the route wrote meanwhile for a newer commit stays. *for_good*: why that
    commit isn't taken again."""
    with _editing(repo, output_dir) as mine:
        if mine["queued"].get(str(pr), {}).get("head") == head:
            del mine["queued"][str(pr)]
        if for_good:
            mine["left"] = {h: x for h, x in mine["left"].items() if now - when(x["at"]) < KEEP_LEFT}
            mine["left"][head] = {"pr": pr, "why": for_good, "at": now.isoformat(timespec="seconds")}
