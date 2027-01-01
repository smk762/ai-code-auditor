"""The stored action record and per-agent usage: built outside the API process, served from a file.

Both reports read the ``status_history`` and validation attempts of every pack changed in their window, which is
seconds of YAML parsing (about 4.7 s for 8,000 changed packs), and the API must do no CPU-bound work that long in
its own process (INVARIANTS, the hot-path row). So they are built here and written to the output dir:

- ``action_records.json``: the action record (:mod:`auditor.action_record`) of the last :data:`WINDOW_DAYS` days.
- ``agent_usage.json``: the per-agent table (:mod:`auditor.agent_usage`), this budget month and the last 7 days.

Each is rebuilt by the nightly tail, at the end of a pack-loop run (its sessions are most of the records), and by
``POST /audit/actions/refresh``, which builds them in a child process (:func:`refresh_isolated`), never in the
server's. The API's GETs serve the files and filter or group the stored records (:func:`load_records`, cached in
memory per file version); a window the file doesn't hold is refused with a pointer to ``ai-audit actions``, which
builds any window live on the host.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

RECORDS_NAME = "action_records.json"
USAGE_NAME = "agent_usage.json"
WINDOW_DAYS = 7
REFRESH_TIMEOUT_S = 600

_cache_lock = threading.Lock()
_cache: dict[str, tuple[tuple[int, int], Any]] = {}


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def refresh(output_dir: str | Path | None = None, *, dest: str | Path | None = None,
            ledger_path: str | Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Build both reports from the records under *output_dir* and write them to *dest* (default: the same dir).
    Returns a headline."""
    from auditor import action_record, agent_usage

    out = _out(output_dir)
    to = Path(dest) if dest else out
    now = now or datetime.now(UTC)
    recs, meta = action_record.records(out, since=now - timedelta(days=WINDOW_DAYS), until=now,
                                       ledger_path=ledger_path)
    stored = {"generated_at": now.isoformat(timespec="seconds"), "window_days": WINDOW_DAYS, **meta,
              "records": [r.to_dict() for r in recs]}
    to.mkdir(parents=True, exist_ok=True)
    atomic_write_text(to / RECORDS_NAME, json.dumps(stored, separators=(",", ":")) + "\n")
    usage = agent_usage.usage(out, now=now)
    atomic_write_text(to / USAGE_NAME, json.dumps(usage, default=str) + "\n")
    return {"generated_at": stored["generated_at"], "records": len(recs), "since": meta["since"],
            "until": meta["until"], "agents": sum(1 for r in usage["rows"] if r.get("kind") == "agent")}


def refresh_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline tail: never fail the caller over a report."""
    try:
        return refresh(output_dir)
    except Exception as exc:  # pipeline tail: never fail the caller over a report
        logger.warning("action record / agent usage refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}


def refresh_isolated(output_dir: str | Path) -> dict[str, Any]:
    """:func:`refresh` in a child process, for the API: the build never runs in the server's own process.
    Raises TimeoutError past :data:`REFRESH_TIMEOUT_S` (the child is killed)."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    from auditor.ui_topology import _reap

    ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        # the child inherits the env (the ledger path, the profile) and gets the output dir as an argument
        head = ex.submit(refresh, str(output_dir)).result(timeout=REFRESH_TIMEOUT_S)
    except FutureTimeout:
        _reap(ex)
        raise TimeoutError(f"the action record build took over {REFRESH_TIMEOUT_S}s") from None
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    ex.shutdown(wait=True)
    return head


def _cached(path: Path, parse: Any) -> Any:
    """*parse*(text) of *path*, kept in memory until the file changes (its mtime and size); None when unreadable."""
    try:
        st = path.stat()
    except OSError:
        return None
    version = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[0] == version:
            return hit[1]
    try:
        value = parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError) as exc:
        logger.warning("stored report %s unreadable: %s", path, exc)
        return None
    with _cache_lock:
        _cache[key] = (version, value)
    return value


def _parse_records(text: str) -> tuple[dict[str, Any], list[Any]]:
    from auditor.action_record import ActionRecord

    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    recs = [ActionRecord(**r) for r in data.pop("records", [])]
    return data, recs


def load_records(output_dir: str | Path | None = None) -> tuple[dict[str, Any], list[Any]] | None:
    """(meta, records oldest first) of the stored action record, or None when there is none."""
    return _cached(_out(output_dir) / RECORDS_NAME, _parse_records)


def load_usage(output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """The stored per-agent usage report, or None when there is none."""
    data = _cached(_out(output_dir) / USAGE_NAME, json.loads)
    return data if isinstance(data, dict) else None


def query(output_dir: str | Path | None = None, *, since: str | None = None, until: str | None = None,
          group_by: str | None = None, limit: int = 500, offset: int = 0, **filters: str | None) -> dict[str, Any]:
    """``action_record.query`` over the stored records. Raises LookupError when nothing is stored, ValueError on a
    bad argument or a window the stored file doesn't hold."""
    from auditor import action_record as ar

    keys = [k.strip() for k in (group_by or "").split(",") if k.strip()]
    if keys:
        ar.summarise([], keys)  # validate before reading anything
    list(ar.matching([], **filters))
    start, end = ar._parse_when(since), ar._parse_when(until, end=True)
    stored = load_records(output_dir)
    if stored is None:
        raise LookupError("no stored action record yet: it is written by the nightly run and the pack loop, or "
                          "POST /audit/actions/refresh")
    meta, recs = stored
    have_from, have_to = ar._ts(meta.get("since")), ar._ts(meta.get("until"))
    last = have_to + timedelta(days=1) if have_to else None
    if (start and have_from and start < have_from) or (last and ((end and end > last) or (start and start > last))):
        raise ValueError(f"the stored record holds {meta.get('since')} to {meta.get('until')}; for another window "
                         "run `ai-audit actions --since … --until …` on the host")
    picked = [r for r in ar.matching(recs, **filters)
              if (not start or r.at >= ar._iso(start)) and (not end or r.at < ar._iso(end))]
    base = {"generated_at": meta.get("generated_at"), "since": ar._iso(start) if start else meta.get("since"),
            "until": ar._iso(end) if end else meta.get("until"), "ledger_readable": meta.get("ledger_readable"),
            "unmapped": meta.get("unmapped") or {}, "filters": {k: v for k, v in filters.items() if v},
            "coverage": ar.coverage(picked)}
    if keys:
        return {**base, "group_by": keys, "groups": ar.summarise(picked, keys)}
    limit = max(1, min(int(limit), ar.MAX_LIMIT))
    offset = max(0, int(offset))
    newest = picked[::-1]
    return {**base, "total": len(newest), "offset": offset, "limit": limit,
            "records": [r.to_dict() for r in newest[offset:offset + limit]]}
