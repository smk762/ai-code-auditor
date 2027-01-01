"""The per-PR lease: one session works an agent PR at a time, and only as the agent that opened it.

:func:`claim` and :func:`release` are compare-and-set under a file lock (``pack_loop/pr_leases.json``), so two
sessions told the same PR can't both hold it; a lease nobody releases expires after :data:`LEASE_S`. The lease is
shared by every way a PR gets worked: an interactive agent's claim (``POST /audit/work/unblock/{repo}/{pr}/claim``,
:mod:`auditor.unblock`) and the pack loop's CI pass. Each lease carries a token that only its claim returns, and
:func:`release` needs it: an agent id alone doesn't tell two sessions of one agent apart.
:func:`unattended_model` says which model an unattended session may run as: the author's, never another.

Its own module, below both :mod:`auditor.pack_loop` and :mod:`auditor.unblock`, so neither imports the other.
"""
from __future__ import annotations

import fcntl
import json
import secrets
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argus_cortex.fs import safe_name

from auditor.fsutil import atomic_write_text
from auditor.textio import read_text_lenient

REPORT_DIR = "pack_loop"  # pack_loop.REPORT_DIR, which is this
LEASE_NAME = "pr_leases.json"
# Agents that are one model in two harnesses, so the fix loop's session on it is that author's own work (owner,
# 2026-12-19: Grok 4.7 in Cursor is Grok 4.7 over the API; 2026-12-24: every interactive agent's model). Agent id → the model its unattended session runs on. Only
# who may work a PR: each id keeps its own trust record and its own suspensions.
SAME_MODEL = {"cursor:grok-4.7": "xai/grok-4.7", "antigravity:gemini-4-neon": "gemini/gemini-4-neon"}
LEASE_S = 2 * 3600  # a session's longest run: a fix session's cap ends it well before


class Held(Exception):
    """Another agent holds the PR's lease."""

    def __init__(self, holder: dict[str, Any]) -> None:
        super().__init__(f"{holder.get('agent')} holds it until {holder.get('until')}")
        self.holder = public(holder)


def unattended_model(item: Mapping[str, Any]) -> tuple[str, str]:
    """The model the pack loop can run a session on, unattended, as *item*'s author in its state; ("", why) when it
    has no such harness, so the PR waits for its author to take it interactively. Never another model: an agent in
    :data:`SAME_MODEL` is the same one in another harness."""
    from auditor.trailers import CLAUDE_CODE_TOOL, agent_for, harness_for, parse_agent

    author = parse_agent(str(item.get("author") or ""))
    tool, _, model = author.partition(":")
    run = str(item.get("model") or "")
    if not run and tool == CLAUDE_CODE_TOOL and model.startswith("claude-"):
        run = model.replace(".", "-")  # a registered Claude Code PR: claude-opus-5.5 runs as claude-opus-5-5
    if not run:
        run = SAME_MODEL.get(author, "")
    if not run or (agent_for(run, harness_for(run)) != author and SAME_MODEL.get(author) != run):
        return "", f"the pack loop has no unattended harness that runs as {author or 'its author'}: it waits for that agent"
    return run, ""


# ── the lease ────────────────────────────────────────────────────────────────

def _lease_file(output_dir: str | Path) -> Path:
    return Path(output_dir) / REPORT_DIR / LEASE_NAME


@contextmanager
def locked(file: Path) -> Iterator[None]:
    file.parent.mkdir(parents=True, exist_ok=True)
    with (file.parent / safe_name(file.name + ".lock")).open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def read_map(file: Path) -> dict[str, dict[str, Any]]:
    """Read a JSON object mapping keys to dict entries. A missing file is ``{}``; unreadable or corrupt
    files, non-object JSON, and non-object entries raise so callers never overwrite state with ``{}``."""
    try:
        text = read_text_lenient(file)
    except FileNotFoundError:
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{file}: expected JSON object, got {type(data).__name__}")
    bad = [k for k, v in data.items() if not isinstance(v, dict)]
    if bad:
        raise ValueError(f"{file}: expected object entry for {bad[0]!r}")
    return {str(k): v for k, v in data.items()}


def _live(lease: Mapping[str, Any] | None, now: datetime) -> bool:
    """Whether *lease* still holds at *now*. A missing or unparseable ``until`` is not live. A naive timestamp, or
    one ending in ``Z``, is UTC: mixing a naive datetime with an aware one raises TypeError, which
    ``except ValueError`` would miss, and that must not crash the check or drop a lease that is still held."""
    if not lease:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    try:
        raw = str(lease.get("until") or "")
        if raw.endswith("Z"):
            raw = f"{raw[:-1]}+00:00"
        until = datetime.fromisoformat(raw)
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        return until > now
    except (ValueError, TypeError):
        return False


def public(lease: Mapping[str, Any]) -> dict[str, Any]:
    """A lease as anyone may see it: who holds it and until when, never its token."""
    return {k: lease[k] for k in ("agent", "at", "until") if k in lease}


def leases(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """The live leases, ``{url: {agent, at, until}}``."""
    now = now or datetime.now(UTC)
    return {u: public(v) for u, v in read_map(_lease_file(output_dir)).items() if _live(v, now)}


def claim(output_dir: str | Path, url: str, agent: str, *, seconds: int = LEASE_S,
          now: datetime | None = None) -> dict[str, Any]:
    """Take *agent*'s lease on *url*; :class:`Held` while any lease on it is live, *agent*'s own included: an
    interactive session and the loop's can share an agent id (and a token), so the agent alone can't tell two
    sessions apart, and a lease is never renewed. It ends at :func:`release` or after *seconds*. The answer carries
    the lease's ``token``, which :func:`release` needs; nothing else ever shows it."""
    now = now or datetime.now(UTC)
    file = _lease_file(output_dir)
    with locked(file):
        held = read_map(file)
        cur = held.get(url)
        if cur and _live(cur, now):
            raise Held(cur)
        lease = {"agent": agent, "at": now.isoformat(timespec="seconds"),
                 "until": (now + timedelta(seconds=seconds)).isoformat(timespec="seconds"),
                 "token": secrets.token_urlsafe(18)}
        kept = {u: v for u, v in held.items() if _live(v, now)}  # an expired lease goes when the file is next written
        atomic_write_text(file, json.dumps({**kept, url: lease}, indent=1, sort_keys=True))
        return lease


def release(output_dir: str | Path, url: str, agent: str, token: str) -> bool:
    """Drop the lease on *url* that *agent*'s claim got *token* for. False for any other: another agent's, another
    session's of the same agent, or one that expired and was claimed again since."""
    file = _lease_file(output_dir)
    with locked(file):
        held = read_map(file)
        cur = held.get(url) or {}
        # Bytes, not str: compare_digest raises on a non-ASCII str, and a token that isn't ASCII can't match one.
        held_token = str(cur.get("token") or "").encode("utf-8")
        if cur.get("agent") != agent or not token or not secrets.compare_digest(held_token, token.encode("utf-8")):
            return False
        del held[url]
        atomic_write_text(file, json.dumps(held, indent=1, sort_keys=True))
        return True
