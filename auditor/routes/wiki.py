"""The wiki's pages: home, one rendered page, search, and how the last regenerate went."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.wiki import WikiHome, WikiPageView, WikiRefresh, WikiSearch
from auditor.public_errors import public_error
from auditor.routes import UI_TAG, output_dir

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/wiki", responses=answers(WikiHome))
def get_wiki_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Built wiki repos (source SHA, pages, behind-dev state) and enabled repos without one."""
    from auditor.ui_wiki import wiki_repos

    return JSONResponse(wiki_repos(out_dir))


@router.get("/audit/wiki/search.json", responses=answers(WikiSearch))
def get_wiki_search_json(q: str = Query(..., min_length=1, max_length=2000), repo: str = "",
                         limit: int = Query(default=10, ge=1, le=20)) -> JSONResponse:
    """Wiki sections that match, as plain text for a person. Agents use ``GET /audit/search``."""
    from auditor.ui_wiki import search_view

    try:
        return JSONResponse(search_view(q, repo, limit))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=public_error(exc)) from exc


@router.get("/audit/wiki/{repo}/refresh.json", responses=answers(WikiRefresh))
def get_wiki_repo_refresh_json(repo: str, request: Request, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Whether a wiki refresh is running or paused, and how the last one asked for this repo ended."""
    from auditor.ui_wiki import last_regenerate
    from wiki.refresh import is_running, last_run, paused

    running = request.app.state.wiki_regenerating() or is_running(out_dir)  # claimed here, or any process's
    return JSONResponse({"running": running, "paused": paused(), "last": last_regenerate(last_run(out_dir), repo)})


@router.get("/audit/wiki/{repo}/{page}/view.json", responses=answers(WikiPageView))
def get_wiki_page_view_json(repo: str, page: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One page rendered to HTML, its citations linked to GitHub at the built SHA, with the repo's page list."""
    from auditor.ui_wiki import page_view

    d = page_view(out_dir, repo, page)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No wiki page {page!r} for {repo!r}.")
    return JSONResponse(d)
