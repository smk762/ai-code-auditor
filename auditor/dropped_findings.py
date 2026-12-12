"""Candidate findings the scan drops, and why (#166).

A candidate that never becomes a finding used to leave no trace, so a recall problem and a filter doing its
job looked the same. While a repo audit runs inside :func:`collecting`, every place that drops a candidate
reports it here with a stage, a reason code and the candidate's identity:

==============  ======================  ==================================================================
Stage           Reason                  What was dropped
==============  ======================  ==================================================================
``response``    ``unparseable``         A model reply that isn't a JSON array (its candidates are unknown;
                                        the file is listed as unreviewed and heuristics stand in)
``parse``       ``not_an_object``       An item of the reply's array that isn't a JSON object
``suite``       ``malformed_hit``       A suite-rule hit without a rule name or path, or one outside the repo
``suite``       ``convention_rule``     A hit of a convention rule: it enforces a shape, it's not a finding
``suite``       ``unknown_rule``        A hit of a rule the catalogue doesn't describe
``dedupe``      ``duplicate``           A finding repeating another's file, type, line and title
==============  ======================  ==================================================================

Each stage keeps how many candidates came in and how many it kept, so ``in == kept + dropped`` holds per
stage. A finding the model never emitted is out of scope: nothing exists to record.

These are not findings rows: nothing here is stored in the database, and nothing that counts scans,
closes packs or measures trust reads it. Outside :func:`collecting` every call is a no-op. Each run's
record (``reports/dropped_findings/<run_id>.json``, gitignored: it quotes finding titles) keeps counts per
repo, stage and reason and up to ``EXAMPLES`` examples of each; only the newest ``KEEP_RUNS`` are kept.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DIR_NAME = "dropped_findings"
KEEP_RUNS = 14
EXAMPLES = 5
TEXT_LIMIT = 200
STAGES = ("response", "parse", "suite", "dedupe")


@dataclass
class Record:
    run_id: str
    # stage -> {"in": n, "kept": n}
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    # (repo, stage, reason) -> count
    drops: dict[tuple[str, str, str], int] = field(default_factory=dict)
    examples: dict[tuple[str, str, str], list[dict[str, Any]]] = field(default_factory=dict)

    def seen(self, stage: str, *, n_in: int, kept: int) -> None:
        c = self.counts.setdefault(stage, {"in": 0, "kept": 0})
        c["in"] += n_in
        c["kept"] += kept

    def drop(self, stage: str, reason: str, *, repo: str, example: dict[str, Any]) -> None:
        key = (repo or "", stage, reason)
        self.drops[key] = self.drops.get(key, 0) + 1
        ex = self.examples.setdefault(key, [])
        if len(ex) < EXAMPLES:
            ex.append({k: (str(v)[:TEXT_LIMIT] if isinstance(v, str) else v) for k, v in example.items()})

    def merge(self, other: Record) -> None:
        """Add an attempt's record that succeeded (a retried repo's failed attempts are never merged)."""
        for stage, c in other.counts.items():
            self.seen(stage, n_in=c["in"], kept=c["kept"])
        for key, n in other.drops.items():
            self.drops[key] = self.drops.get(key, 0) + n
            ex = self.examples.setdefault(key, [])
            ex.extend(other.examples.get(key, [])[:max(0, EXAMPLES - len(ex))])

    def dropped(self, stage: str) -> int:
        return sum(n for (_, s, _), n in self.drops.items() if s == stage)

    def to_dict(self, *, at: str = "") -> dict[str, Any]:
        rows = [{"repo": r, "stage": s, "reason": why, "count": n, "examples": self.examples.get((r, s, why), [])}
                for (r, s, why), n in sorted(self.drops.items())]
        return {"run_id": self.run_id, "at": at or datetime.now(UTC).isoformat(timespec="seconds"),
                "stages": {s: {**self.counts.get(s, {"in": 0, "kept": 0}), "dropped": self.dropped(s)}
                           for s in STAGES},
                "drops": rows}


_current: contextvars.ContextVar[Record | None] = contextvars.ContextVar("dropped_findings", default=None)


@contextmanager
def recording(rec: Record) -> Iterator[Record]:
    """Record drops into *rec* until the block ends, whatever was recording before."""
    token = _current.set(rec)
    try:
        yield rec
    finally:
        _current.reset(token)


@contextmanager
def collecting(run_id: str) -> Iterator[Record]:
    """Record drops for the duration of one run into a fresh record."""
    with recording(Record(run_id=run_id)) as rec:
        yield rec


def current() -> Record | None:
    return _current.get()


# ── the drop points call these; each is a no-op outside collecting() ─────────

def model_reply(unit: Any, raw: str, payload: Any) -> None:
    """One model reply for *unit*: its JSON array (*payload*), or anything else when it couldn't be read."""
    rec = _current.get()
    if rec is None or not raw:
        return  # no reply at all (budget, backend down) has no candidates; the file is already unreviewed
    where = {"file": _rel(unit), "unit": str(getattr(unit, "symbol", "") or getattr(unit, "id", ""))}
    if not isinstance(payload, list):
        rec.seen("response", n_in=1, kept=0)
        rec.drop("response", "unparseable", repo=str(getattr(unit, "repo", "")),
                 example={**where, "reply": " ".join(raw.split())[:TEXT_LIMIT]})
        return
    rec.seen("response", n_in=1, kept=1)
    objects = [i for i in payload if isinstance(i, dict)]
    rec.seen("parse", n_in=len(payload), kept=len(objects))
    for item in payload:
        if not isinstance(item, dict):
            rec.drop("parse", "not_an_object", repo=str(getattr(unit, "repo", "")),
                     example={**where, "item": json.dumps(item, default=str)[:TEXT_LIMIT]})


def suite_hits(repo: str, n_in: int, kept: int) -> None:
    rec = _current.get()
    if rec is not None:
        rec.seen("suite", n_in=n_in, kept=kept)


def suite_drop(repo: str, reason: str, hit: Any) -> None:
    rec = _current.get()
    if rec is None:
        return
    h = hit if isinstance(hit, dict) else {}
    rec.drop("suite", reason, repo=repo, example={
        "rule": str(h.get("rule") or "")[:TEXT_LIMIT] if isinstance(h.get("rule"), str) else "",
        "file": str(h.get("path") or "") if isinstance(h.get("path"), str) else "", "line": _int(h.get("line"))})


def dedupe(n_in: int, kept: int) -> None:
    rec = _current.get()
    if rec is not None:
        rec.seen("dedupe", n_in=n_in, kept=kept)


def duplicate(finding: Any, kept_id: str) -> None:
    rec = _current.get()
    if rec is None:
        return
    rec.drop("dedupe", "duplicate", repo=str(getattr(finding, "repo", "")), example={
        "file": _rel(finding), "line": _int(getattr(finding, "line", 0)), "type": str(getattr(finding, "type", "")),
        "severity": str(getattr(finding, "severity", "")), "title": str(getattr(finding, "title", "")),
        "source": str(getattr(finding, "source", "")), "duplicate_of": kept_id})


def _rel(obj: Any) -> str:
    """The repo-relative path, so no host path is written."""
    path, repo = str(getattr(obj, "file_path", "") or ""), str(getattr(obj, "repo", "") or "")
    if not path:
        return ""
    try:
        from auditor.repo_paths import rel_path

        return rel_path(repo, path)
    except Exception:  # noqa: BLE001 — a path this can't anchor keeps its base name rather than a host path
        logger.debug("dropped findings: could not anchor %s", path, exc_info=True)
        return Path(path).name


def _int(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


# ── storage and reading ──────────────────────────────────────────────────────

def out_dir(output_dir: str | Path | None = None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / DIR_NAME


_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")


def write(rec: Record, output_dir: str | Path | None = None) -> Path:
    """Write one run's record and keep only the newest ``KEEP_RUNS``."""
    from auditor.fsutil import atomic_write_text

    d = out_dir(output_dir)
    d.mkdir(parents=True, exist_ok=True)
    name = (_SAFE_ID.sub("_", rec.run_id) or "run") + ".json"
    path = d / name
    atomic_write_text(path, json.dumps(rec.to_dict(), indent=1))
    for old in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP_RUNS:]:
        old.unlink(missing_ok=True)
    return path


def write_quietly(rec: Record, output_dir: str | Path | None = None) -> str:
    """The nightly step's write. Never raises: a lost record must not fail the run."""
    try:
        return str(write(rec, output_dir))
    except Exception as exc:  # noqa: BLE001 — reported, never fatal to the nightly run
        logger.exception("dropped findings: write failed")
        return f"failed: {exc}"


def latest(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """The newest run's record, or None when no run has written one."""
    d = out_dir(output_dir)
    try:
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for p in files:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None
