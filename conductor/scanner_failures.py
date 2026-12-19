"""Which scanner a night's ``scanner_errors`` entry is about, and whether it failed the night before too.

A ``scanner_errors`` entry is ``"<repo>: <error>[; <error>...]"`` (``conductor.session``), each error written by
``conductor.scanners.run_scanners``: ``"semgrep.sarif missing"``, ``"gitleaks not installed or failed (exit 127)"``,
``"run-scanners.sh timed out after 1800s"`` and so on. :func:`scanner_keys` names the scanner(s) of one entry; an
error naming none of them counts under its own stable ``unidentified:<hash>`` key, never as "every scanner".

The same scanner failing two nights running raises the night status to ``warning`` (owner, 2026-12-13): one night is
a ``notice``. Two nights running means the night before this one, by the rest window's clock, has a record whose
errors name that scanner, in any repo. A missing or unreadable record of the night before reads as "not repeated":
looking it up never stops a wrap-up.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from conductor.scanners import SCANNER_TOOLS

logger = logging.getLogger(__name__)

RUNNER = "run-scanners"
UNIDENTIFIED = "unidentified:"
_RUN_ID_RE = re.compile(r"^rest-(\d{8}T\d{6})-[0-9a-f]+$")
# A session that starts before noon belongs to the night that began the evening before.
_NIGHT_SHIFT = timedelta(hours=12)
_TOOL_RE = re.compile(rf"^(?:(osv)-scanner|({'|'.join(map(re.escape, SCANNER_TOOLS))}))\b", re.IGNORECASE)
_RUNNER_RE = re.compile(r"^(?:run-scanners(?:\.sh)?\b|exit-codes\.txt missing)", re.IGNORECASE)
_REPO_RE = re.compile(r"^[\w.-]+:\s+")


def _parts(entry: str) -> list[str]:
    """The single errors of one ``"repo: e1; e2"`` entry, repo dropped."""
    text = _REPO_RE.sub("", str(entry or "").strip(), count=1)
    return [p.strip() for p in text.split(";") if p.strip()] or [text or "no error text"]


def scanner_key(error: str) -> str:
    """The scanner one error (no repo prefix) is about: a tool name, ``run-scanners`` for the wrapper script, or a
    stable ``unidentified:<hash>`` of the normalised text."""
    if m := _TOOL_RE.match(error):
        return (m.group(1) or m.group(2)).lower()
    if _RUNNER_RE.match(error):
        return RUNNER
    norm = re.sub(r"\d+", "#", re.sub(r"\s+", " ", error.strip().lower()))
    return UNIDENTIFIED + hashlib.sha256(norm.encode()).hexdigest()[:8]


def scanner_keys(entry: str) -> set[str]:
    """Every scanner a ``scanner_errors`` entry names."""
    return {scanner_key(p) for p in _parts(entry)}


def label(key: str) -> str:
    """Speakable name of a scanner key: never the error text behind an unidentified one."""
    return "an unidentified scanner" if key.startswith(UNIDENTIFIED) else key


def hint(key: str, errors: list[str]) -> str:
    """What to do about *key*'s failure, from a fixed vocabulary, when its error text makes that knowable."""
    texts = [p.lower() for e in errors for p in _parts(e) if scanner_key(p) == key]
    if any("not installed" in t or "not on path" in t for t in texts):
        return "not installed: install it on the conductor's PATH"
    if any("timed out" in t for t in texts):
        return "timed out"
    return ""


def repeated_scanners(errors: list[str], previous: list[str] | None) -> list[str]:
    """Sorted scanner keys that failed tonight and the night before."""
    if not errors or not previous:
        return []
    now = set().union(*(scanner_keys(e) for e in errors))
    before = set().union(*(scanner_keys(e) for e in previous))
    return sorted(now & before)


def describe(repeated: list[str], errors: list[str]) -> str:
    """``"semgrep failed two nights running (timed out)"``; speakable: names and fixed hints only."""
    bits = []
    for key in repeated:
        h = hint(key, errors)
        bits.append(f"{label(key)} ({h})" if h else label(key))
    return f"{_join(bits)} failed two nights running"


def _join(bits: list[str]) -> str:
    if not bits:
        return ""
    return bits[0] if len(bits) == 1 else ", ".join(bits[:-1]) + " and " + bits[-1]


def errors_of(rec: dict[str, Any]) -> list[str]:
    """A record's scanner errors; records before #648 kept them only in ``worker_stats``."""
    errs = rec.get("scanner_errors")
    if errs is None:
        errs = (rec.get("worker_stats") or {}).get("scanner_errors")
    return [str(e) for e in errs or []] if isinstance(errs, list) else []


def _start(rec: dict[str, Any]) -> datetime | None:
    if m := _RUN_ID_RE.match(str(rec.get("run_id") or "")):
        return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(rec.get("generated_at") or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def night_of(started: datetime, tz: str) -> date:
    """The night a session started at *started* belongs to, by the rest window's clock."""
    return (started.astimezone(ZoneInfo(tz)) - _NIGHT_SHIFT).date()


def previous_night_errors(output_dir: str | Path, run_id: str, tz: str = "UTC") -> list[str] | None:
    """Scanner errors of the last session of the night before *run_id*'s, from the mithrandir records
    (``LATEST.json`` and ``archive/``). None when there is no readable record of that night, or on any failure."""
    try:
        started = _start({"run_id": run_id})
        if started is None:
            return None
        want = night_of(started, tz) - timedelta(days=1)
        root = Path(output_dir) / "mithrandir"
        best: tuple[datetime, dict[str, Any]] | None = None
        for path in sorted((root / "archive").glob("*.json")) + [root / "LATEST.json"]:
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(rec, dict) or rec.get("run_id") == run_id or (at := _start(rec)) is None:
                continue
            if night_of(at, tz) == want and (best is None or at >= best[0]):
                best = (at, rec)
        return errors_of(best[1]) if best else None
    except Exception as exc:  # the lookup must never stop the night's wrap-up
        logger.warning("previous night's scanner errors unavailable: %s", exc, exc_info=True)
        return None
