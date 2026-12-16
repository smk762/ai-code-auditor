"""Quick jump for the web app's search box."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.search import Jump
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/jump.json", responses=answers(Jump))
def get_jump_json(
    q: str = Query(default="", max_length=200, description="words, a pack id, and repo: severity: status: filters"),
    out_dir: str = Depends(output_dir),
) -> JSONResponse:
    """Packs, repos, runs and wiki pages matching what is typed. Reads files and the audit DB only: no model, and no
    search service (``GET /audit/search`` is the meaning-based one)."""
    from auditor.ui_jump import jump

    return JSONResponse(jump(out_dir, q))
