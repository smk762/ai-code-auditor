"""Night-page view of finding-class guard coverage and shared-helper adoption (#771 task 6).

For each class with a ``class_guard`` pack, reports:
- repos covered vs affected (``governance.class_coverage``),
- open baseline size (active non-duplicate specialist packs in that class),
- new findings in the last *days* days (default 7, from ``detected_at`` in ``INDEX.json``).

Also surfaces the latest ``shared_helpers.json`` snapshot (``ai-audit shared-helpers``) when present.
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.agent_pack import ACTIVE_PACK_STATUSES, index_path, load_pack
from auditor.shared_helpers import REPORT_NAME as SHARED_HELPERS_REPORT

logger = logging.getLogger(__name__)


def _as_int(val: Any) -> int:
    if isinstance(val, bool) or val is None:
        return 0
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError):  # json reads 1e999 and Infinity as float infinity
        return 0


def _parse_iso(raw: Any) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _shared_helpers_rows(out_dir: Path) -> list[dict[str, Any]]:
    path = out_dir / SHARED_HELPERS_REPORT
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("class_night: skip unreadable %s: %s", path, exc)
        return []
    rules = data.get("rules") if isinstance(data, dict) else None
    if not isinstance(rules, dict):
        return []
    rows: list[dict[str, Any]] = []
    for rule, entry in sorted(rules.items()):
        if not isinstance(entry, dict):
            continue
        raw_summary = entry.get("summary")
        summary: dict[str, Any] = raw_summary if isinstance(raw_summary, dict) else {}
        raw_nr = summary.get("not_reached")
        not_reached: list[Any] = raw_nr if isinstance(raw_nr, list) else []
        rows.append({
            "rule": str(rule),
            "since": str(entry.get("since") or ""),
            "done": _as_int(summary.get("done")),
            "repos": _as_int(summary.get("repos")),
            "copies": _as_int(summary.get("copies")),
            "exempt": _as_int(summary.get("exempt")),
            "not_reached": [str(r) for r in not_reached],
        })
    return rows


def class_coverage_report(
    output_dir: str | Path,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Per-class coverage, open baseline, and weekly new findings, plus shared-helper adoption."""
    out_dir = Path(output_dir)
    ref_now = now or datetime.now(UTC)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    cutoff = ref_now - timedelta(days=days)
    idx_file = index_path(out_dir)
    entries: list[dict[str, Any]] = []
    if idx_file.is_file():
        try:
            raw = json.loads(idx_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("packs"), list):
                entries = [e for e in raw["packs"] if isinstance(e, dict)]
        except (OSError, ValueError) as exc:
            logger.warning("class_night: skip unreadable %s: %s", idx_file, exc)

    open_by_class: Counter[str] = Counter()
    new_by_class: Counter[str] = Counter()
    class_entries: list[dict[str, Any]] = []

    for e in entries:
        if e.get("kind") == "class_guard":
            class_entries.append(e)
            continue
        if e.get("layer") != "specialist" or e.get("duplicate_of"):
            continue
        cls = str(e.get("finding_class") or "")
        if not cls:
            continue
        if str(e.get("status") or "") in ACTIVE_PACK_STATUSES:
            open_by_class[cls] += 1
        dt = _parse_iso(e.get("detected_at"))
        if dt is not None and dt >= cutoff:
            new_by_class[cls] += 1

    classes: list[dict[str, Any]] = []
    for e in class_entries:
        pid = str(e.get("id") or "")
        if not pid:
            continue
        pack = load_pack(out_dir, pid) or {}
        raw_gov = pack.get("governance")
        gov: dict[str, Any] = raw_gov if isinstance(raw_gov, dict) else {}
        cls = str(gov.get("class_id") or pid.removeprefix("pack-class-").replace("-", "_"))
        raw_cov = gov.get("class_coverage")
        cov: dict[str, Any] = raw_cov if isinstance(raw_cov, dict) else {}
        raw_rem = cov.get("remaining")
        remaining: list[Any] = raw_rem if isinstance(raw_rem, list) else []
        classes.append({
            "class_id": cls,
            "pack_id": pid,
            "status": str(e.get("status") or pack.get("status") or "open"),
            "guard_type": str(gov.get("guard_type") or ""),
            "reference_helper": str(gov.get("reference_helper") or cov.get("reference_helper") or "") or None,
            "repos_covered": _as_int(cov.get("n_covered")),
            "repos_affected": _as_int(cov.get("n_total")),
            "remaining": [str(r) if r else "(unreadable child)" for r in remaining],
            "done": bool(cov.get("done")),
            "open_baseline": int(open_by_class.get(cls, 0)),
            "new_last_week": int(new_by_class.get(cls, 0)),
        })

    classes.sort(key=lambda r: (-r["open_baseline"], r["class_id"]))
    return {
        "days": days,
        "classes": classes,
        "shared_helpers": _shared_helpers_rows(out_dir),
    }
