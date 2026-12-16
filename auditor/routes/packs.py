"""Packs: the list, one pack's page, and the earlier packs near it by meaning."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from auditor.api_models import answers
from auditor.api_models.packs import PackDetail, PacksList, SimilarPacks
from auditor.routes import UI_TAG, output_dir

logger = logging.getLogger(__name__)
router = APIRouter(tags=[UI_TAG])


@router.get("/audit/packs/list.json", responses=answers(PacksList))
def get_packs_list_json(
    repo: str = Query(default=""),
    layer: str = Query(default="", description="world_model | specialist"),
    kind: str = Query(default=""),
    severity: str = Query(default="", description="comma-separated, e.g. CRITICAL,HIGH"),
    q: str = Query(default="", description="substring of id, title, file or repo"),
    cls: str = Query(default="", description="finding class (#53): its packs and its class pack"),
    status: str = Query(default="", description="comma-separated statuses; default: every one"),
    sort: Literal["priority", "found", "moved"] = Query(default="priority", description="most severe first, or newest"),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """One page of packs, filtered, with how many the filters match in each status."""
    from auditor.ui_packs import packs_list

    return JSONResponse(packs_list(out_dir, status=status, sort=sort, limit=limit, offset=offset, repo=repo,
                                   layer=layer, kind=kind, severity=severity, q=q, cls=cls))


@router.get("/audit/packs/{pack_id}/detail.json", responses=answers(PackDetail))
def get_pack_detail_json(pack_id: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One pack for its page: the brief as safe HTML, status history, evidence, feedback, class guard, and the
    finding, PRs and wiki pages it goes with. ``/audit/packs/{pack_id}`` is the pack as stored."""
    from auditor.ui_packs import pack_detail

    out = pack_detail(out_dir, pack_id)
    if out is None:
        raise HTTPException(status_code=404, detail=f"Pack {pack_id!r} not found.")
    return JSONResponse(out)


@router.get("/audit/packs/{pack_id}/similar", responses=answers(SimilarPacks))
def get_similar_packs(
    pack_id: str,
    status: str = Query("resolved", description="Comma-separated statuses to search"),
    repo: str = Query("", description="Repo to search (default: the pack's; * for any)"),
    before: str = Query("", description="ISO time: detected before (default: the pack's detection time)"),
    after: str = Query("", description="ISO time: detected at or after"),
    max_distance: float = Query(0.35, ge=0.0, le=2.0, description="Cosine distance cap"),
    k: int = Query(10, ge=1, le=100),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Earlier findings near this pack by meaning (pgvector, #335): one query filtered by repo, status, time and
    distance. Candidates only: they change no status, metric or autonomy level until #336's gate passes.
    ``available: false`` on SQLite or a Postgres without pgvector."""
    from auditor import finding_embeddings as fe

    def when(s: str) -> datetime | None:
        if not s:
            return None
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422, detail=f"not an ISO time: {s!r}") from None

    try:
        res = fe.similar(pack_id, repo=repo, statuses=[s.strip() for s in status.split(",") if s.strip()],
                         before=when(before), after=when(after), max_distance=max_distance, k=k)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:  # the DB down: expected, "unavailable" (no pgvector reads as unavailable already)
        logger.warning("similar packs for %s: %s", pack_id, exc)
        res = {"available": False, "matches": [], "reason": type(exc).__name__}
    except Exception as exc:  # anything else is a bug, and still "unavailable", never a 500 page
        logger.warning("similar packs for %s: %s", pack_id, exc, exc_info=True)
        res = {"available": False, "matches": [], "reason": type(exc).__name__}
    if res.get("matches"):
        from auditor import area_recurrence

        area_recurrence.annotate(res, area_recurrence.gate(out_dir))
    return JSONResponse(res)
