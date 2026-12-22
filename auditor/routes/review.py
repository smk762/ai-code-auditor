"""The Overview, Repos, pull requests, reports and MCP pages."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from auditor.api_models import answers
from auditor.api_models.review import McpPage, Overview, PrReport, RepoPage, ReportView, ReposSummary
from auditor.routes import UI_TAG, output_dir, person

router = APIRouter(tags=[UI_TAG])


@router.get("/audit/summary.json", responses=answers(Overview))
def get_summary_json(out_dir: str = Depends(output_dir), detail: bool = Depends(person)) -> JSONResponse:
    """Headline numbers for the landing page and what needs attention; sections that fail to load are listed in
    ``errors``."""
    from auditor.ui_overview import overview_data

    return JSONResponse(overview_data(out_dir, detail=detail), headers={"Cache-Control": "no-store"})


@router.get("/audit/repos/summary.json", responses=answers(ReposSummary))
def get_repos_summary_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Per-repo cards: dev tip + commit time, last audit, findings, packs by status, violations."""
    from auditor.ui_repos import repos_data

    return JSONResponse(repos_data(out_dir))


@router.get("/audit/repos/{repo}/page.json", responses=answers(RepoPage))
def get_repo_page_json(repo: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One repo: its card, recent audits, worst findings, packs still to do and open pull requests."""
    from auditor.ui_repos import repo_page

    d = repo_page(out_dir, repo)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No enabled repo named {repo!r}.")
    return JSONResponse(d)


@router.get("/audit/prs.json", responses=answers(PrReport))
def get_pr_intel_json(out_dir: str = Depends(output_dir)) -> JSONResponse:
    """Cached PR intel (refreshed by the hourly merge poll). 404 until the first refresh."""
    from auditor.pr_intel import load_report

    report = load_report(out_dir)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail="No PR intel yet: run `ai-audit pr-intel` or POST /audit/prs/refresh.",
        )
    return JSONResponse(report)


@router.get("/audit/reports/{name}/view.json", responses=answers(ReportView))
def get_report_view_json(name: str, out_dir: str = Depends(output_dir)) -> JSONResponse:
    """One markdown report from the output dir, rendered to HTML."""
    from auditor.ui import report_view

    d = report_view(name, out_dir)
    if d is None:
        raise HTTPException(status_code=404, detail=f"No report named {name!r}.")
    return JSONResponse(d)


@router.get("/audit/mcp.json", responses=answers(McpPage))
def get_mcp_json(request: Request) -> JSONResponse:
    """The MCP server: its address, how to connect a client, and its tools, from docs/mcp.md and the registered tools."""
    from auditor.ui_mcp import page_data
    from conductor.publish import public_base_url

    # The base this request reached the API on, when no public base is set: the URL a client on this network uses.
    # Shown to a person, whose own browser set that Host (INVARIANTS.md); text an agent runs uses agent_api_base.
    return JSONResponse(page_data(public_base_url() or str(request.base_url).rstrip("/")))
