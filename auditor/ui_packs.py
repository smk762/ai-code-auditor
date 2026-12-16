"""Data for the packs list and the pack page of the web app (``auditor/routes/packs.py``)."""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from auditor import pack_feedback, ui, ui_wiki
from auditor.agent_pack import AgentCodingPack, load_pack
from auditor.db import FindingRecord
from auditor.trust_metrics import PRS_CACHE_NAME
from auditor.ui_repos import _class_meta, filter_packs, pack_card, pack_facets
from auditor.ui_runs import _display_path

logger = logging.getLogger(__name__)

LIST_LIMIT = 100


def packs_list(output_dir: str | Path, *, status: str = "", sort: str = "priority", limit: int = LIST_LIMIT,
               offset: int = 0, **filters: str) -> dict[str, Any]:
    """One page of packs. ``statuses`` counts what the other filters match, so each status tab can show its number;
    ``total`` counts the rows with the status filter on.

    ``sort``: ``priority`` (most severe, then highest score), ``found`` or ``moved`` (newest first)."""
    entries, rows = filter_packs(output_dir, **filters)
    statuses = Counter(str(e.get("status") or "open") for e in rows)
    wanted = {x.strip() for x in status.split(",") if x.strip()}
    rows = [e for e in rows if not wanted or str(e.get("status") or "open") in wanted]
    if sort != "priority":
        key = "detected_at" if sort == "found" else "status_updated_at"
        rows.sort(key=lambda e: str(e.get(key) or ""), reverse=True)  # stable: ties keep their priority order
    return {
        "packs": [pack_card(e) | {"status": str(e.get("status") or "open")} for e in rows[offset:offset + limit]],
        "total": len(rows),
        "statuses": {s: statuses.get(s, 0) for s in [*ui.PACK_STATUSES, *sorted(set(statuses) - set(ui.PACK_STATUSES))]},
        "facets": pack_facets(entries),
        "filters": {k: filters.get(k, "") for k in ("repo", "layer", "kind", "severity", "q", "cls")}
        | {"status": status, "sort": sort, "limit": limit, "offset": offset},
    }


def merged_prs(output_dir: str | Path, pack_id: str) -> list[dict[str, Any]]:
    """The merged PRs whose commits name *pack_id*, from the trust metrics' PR cache. [] when there is none."""
    try:
        prs = json.loads((Path(output_dir) / PRS_CACHE_NAME).read_text(encoding="utf-8")).get("prs") or []
    except (OSError, ValueError, AttributeError):
        return []
    return [{"repo": str(p.get("repo") or ""), "number": int(p.get("number") or 0), "title": str(p.get("title") or ""),
             "url": str(p.get("url") or ""), "merged_at": str(p.get("merged_at") or "")}
            for p in prs if isinstance(p, dict) and pack_id in (p.get("pack_ids") or [])]


def _finding_of(pack: AgentCodingPack) -> dict[str, Any] | None:
    """The newest stored finding this pack is about: the same repo, file and title. None too when the database is
    down: the pack itself is a file, and its page shows without it."""
    repo, path = str(pack.repo.get("name") or ""), str(pack.location.get("file_path") or "")
    title = str(pack.narrative.get("title") or "")
    if not (repo and path and title):
        return None
    try:
        with ui._db_session() as s:
            row = s.execute(select(FindingRecord.id, FindingRecord.run_id).where(
                FindingRecord.repo == repo, FindingRecord.file_path == path, FindingRecord.title == title,
            ).order_by(FindingRecord.id.desc()).limit(1)).first()
    except SQLAlchemyError as exc:
        logger.warning("pack %s: no finding link: %s", pack.work_item_id, exc)
        return None
    return {"id": row.id, "run_id": row.run_id} if row else None


def _evidence(ev: dict[str, Any] | None) -> dict[str, Any] | None:
    """What validate_patch saw when it last judged the pack: why it resolved, or what's missing."""
    if not ev:
        return None
    run = ev.get("repro") or {}
    proves = [str(t) for t in run.get("repro") or []]
    base = run.get("base") or {}
    return {
        "kind": str(ev.get("kind") or ""),
        **{k: str(ev.get(k) or "") for k in ("reason", "waiver", "tool", "at", "base_sha")},
        "repro": proves,
        "others": [{"test": str(t), "patched": str(s), "base": str(base.get(t) or "not run")}
                   for t, s in (run.get("patched") or {}).items() if t not in proves],
        "notes": [str(n) for n in run.get("notes") or []],
    }


def _guard(meta: dict[str, Any]) -> dict[str, Any] | None:
    """A class pack's guards, one per repo, and the findings it stands for."""
    if "children" not in meta:
        return None
    return {
        "class_id": str(meta["class_id"]), "guard_type": str(meta["guard_type"]),
        "guards": [{"repo": g["repo"], "commit": str(g["commit"]), "proof_test": str(g["proof_test"]),
                    "status": str(g["proof"].get("status") or "pending"), "note": str(g["proof"].get("note") or "")}
                   for g in meta["guards"]],
        "children": [{**c, "path": _display_path(c["repo"], c["path"]), "line": int(c["line"] or 0)}
                     for c in meta["children"]],
    }


def pack_detail(output_dir: str | Path, pack_id: str) -> dict[str, Any] | None:
    """Everything the pack page shows, its brief rendered to safe HTML; None for an unknown id."""
    data = load_pack(output_dir, pack_id)
    if data is None:
        return None
    pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
    entry = pack.to_index_entry(path="")
    meta = _class_meta(output_dir, pack)
    path = pack.shown_path()
    exception = meta["class_exception"]
    return {
        "id": pack.work_item_id,
        "title": str(entry["title"] or pack.work_item_id),
        "status": str(pack.status or "open"),
        "kind": pack.kind,
        "layer": pack.layer(),
        "severity": str(entry["severity"]).upper(),
        "score": float(entry["score"] or 0),
        "repo": str(entry["repo"]),
        "path": path,
        "line": entry["line"],
        "run_id": str(entry["run_id"] or ""),
        "detected_at": str(entry["detected_at"] or ""),
        "draft_pr_url": str(entry["draft_pr_url"]),
        "merged_prs": merged_prs(output_dir, pack.work_item_id),
        "duplicate_of": str(entry["duplicate_of"]),
        "recurrence_of": str(entry["recurrence_of"]),
        # the page's heading already shows the title, so the brief's own "# …" heading is dropped
        "brief_html": ui.render_markdown(re.sub(r"\A# [^\n]*\n", "", pack.to_brief_md()), id_prefix="brief-"),
        "history": [{"status": str(h.get("status") or ""), "at": str(h.get("at") or ""), "note": str(h.get("note") or ""),
                     "agent": str(h.get("agent") or "")} for h in pack.status_history],
        "evidence": _evidence((pack.verification or {}).get("evidence")),
        "feedback": [{k: str(f.get(k) or "") for k in ("category", "message", "agent", "at", "copied_from")}
                     for f in pack_feedback.for_pack(output_dir, pack.work_item_id)],
        "finding_class": str(meta["finding_class"]),
        "class_unverified": meta["class_unverified"],
        "class_parent": str(meta["class_parent"]),
        "class_exception": str(exception.get("reason") or "no reason recorded") if exception else "",
        "guard": _guard(meta),
        "finding": _finding_of(pack),
        "wiki": ui_wiki.pages_about(output_dir, str(entry["repo"]), path),
    }
