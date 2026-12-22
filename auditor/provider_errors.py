"""The errors the pack loop's sessions ended in, per model provider, for the night page (the page half of #613).

Read from what the loop already writes, ``pack_loop/<date>.jsonl`` (one line per session, ``auditor/pack_loop.py``);
nothing here is stored. Errors are grouped by their text with the parts that change each time masked: ids, quoted
values, file paths, query strings, amounts and numbers. An HTTP status stays, since 402 and 429 are different faults.
Masking also keeps a host's paths and a URL's parameters off the page. The masking and what counts as an error are
``auditor/error_signatures.py``'s (the other half of #613, which tells a person of a new one): one of each.

A session that stopped at one of its own limits (turns, budget, a plan's usage limit) is counted apart: the provider
answered as it should. So is a boxed session that ended without a PR: the loop adds where it kept the box to that
session's ``error``, whatever its verdict, so that note is taken off first.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.error_signatures import AT_LIMIT, ended_in, signature
from auditor.provider_credit import account_of
from auditor.providers import BY_ID
from auditor.textio import read_text_lenient

__all__ = ["AT_LIMIT", "provider_errors", "signature"]

DAYS = 30
MAX_SIGNATURES = 50
def _rows(output_dir: Path, first: str, last: str) -> list[tuple[str, dict[str, Any]]]:
    """(date, line) of each pick the loop worked in [*first*, *last*]; a line it can't read is left out."""
    from auditor.pack_loop import REPORT_DIR

    out = []
    for path in sorted((output_dir / REPORT_DIR).glob("20[0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl")):
        if not first <= path.stem <= last:
            continue
        for line in read_text_lenient(path, default="").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and not row.get("preflight"):
                out.append((path.stem, row))
    return out


def provider_errors(output_dir: str | Path, *, days: int = DAYS, now: datetime | None = None) -> dict[str, Any]:
    """``providers`` (sessions, how many ended in an error, how many at a limit) and ``signatures``, the latest first:
    the masked text, the models, how often, on how many nights, first and last seen. ``started`` is false for an error
    before the model was asked anything. ``new``: first seen on the loop's latest day, with earlier days on record."""
    from auditor.pack_loop import UNRECORDED_MODEL

    today = (now or datetime.now(UTC)).date()
    rows = _rows(Path(output_dir), (today - timedelta(days=days - 1)).isoformat(), today.isoformat())
    dates = [d for d, _ in rows]
    earliest, latest = min(dates, default=None), max(dates, default=None)
    providers: dict[str, dict[str, Any]] = {}
    found: dict[tuple[str, str, bool], dict[str, Any]] = {}
    for day, row in rows:
        model = str(row.get("model") or UNRECORDED_MODEL)
        pid = account_of(model)
        label = BY_ID[pid].label
        p = providers.setdefault(pid, {"id": pid, "label": label, "sessions": 0, "errors": 0, "at_limit": 0})
        p["sessions"] += 1
        how, error = ended_in(row)
        if how == "limit":
            p["at_limit"] += 1
        if how != "error":
            continue
        p["errors"] += 1
        text, started = signature(error), bool(row.get("subtype"))
        s = found.setdefault((pid, text, started), {
            "provider": pid, "label": label, "models": set(), "text": text, "started": started, "sessions": 0,
            "nights": set(), "first_seen": day})
        s["models"].add(model)
        s["nights"].add(day)
        s["sessions"] += 1
    out = [{**s, "models": sorted(s["models"]), "nights": len(s["nights"]), "last_seen": max(s["nights"]),
            "new": s["first_seen"] == latest != earliest} for s in found.values()]
    out.sort(key=lambda s: (s["last_seen"], s["sessions"], s["text"]), reverse=True)
    return {"days": days, "latest": latest, "providers": sorted(providers.values(), key=lambda p: p["label"]),
            "signatures": out[:MAX_SIGNATURES], "total": len(out)}
