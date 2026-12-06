from __future__ import annotations

from pathlib import Path

from auditor.chunker import extract_code_units
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit, Finding
from auditor.ecosystem_briefing import build_repo_briefing
from auditor.llm_client import LLMClient
from auditor.repo_resolver import resolve_repo_path, resolve_scan_root
from auditor.repo_scanner import scan_repo
from auditor.static_tools import drop_excluded, run_static_checks


def run_repo_audit(
    repo: RepoConfig,
    llm: LLMClient | None = None,
    graph=None,
    unreviewed: set[str] | None = None,
    lease_events: list[dict] | None = None,
) -> tuple[list[CodeUnit], list[Finding]]:
    """Units and findings for one repo. Files with a unit the model didn't review are added to
    *unreviewed*, when given: the scan can't vouch for their silence. With a local-Ollama
    provider the model calls hold one GPU lease (argus-iris), whose outcome is appended to
    *lease_events* when given (nothing when no lease was asked for)."""
    resolved_root = resolve_scan_root(repo)

    # Build a repo-scoped briefing and give the client a context-aware copy.
    # Each repo gets its own LLMClient so the briefing doesn't bleed across repos.
    briefing = build_repo_briefing(repo.name, resolved_root, graph=graph)
    if llm is None:
        llm = LLMClient(repo_briefing=briefing)
    else:
        llm = LLMClient(
            provider_config=llm.provider_config,
            num_gpu_layers=llm.num_gpu_layers,
            repo_briefing=briefing,
        )

    files = scan_repo(repo)
    all_units: list[CodeUnit] = []
    findings: list[Finding] = []

    for file_path in files:
        all_units.extend(extract_code_units(repo.name, file_path))

    total = len(all_units)
    try:
        with llm.gpu_lease(repo.name):
            for i, unit in enumerate(all_units, start=1):
                findings.extend(llm.analyze_code(unit, repo_path=str(resolved_root)))
                llm.report_gpu_progress(i, total, stage=f"{repo.name}: {i}/{total} units")
    finally:
        if lease_events is not None:
            lease_events.extend(llm.lease_events)

    static = run_static_checks(repo.name, str(resolved_root))
    exclude = tuple(getattr(repo, "exclude", ()) or ())
    if exclude:  # scanned whole, then the repo's excluded files (test samples, not product code) are dropped
        static = drop_excluded(static, str(resolve_repo_path(repo)), exclude)
    findings.extend(static)
    if unreviewed is not None:
        unreviewed.update(llm.unreviewed_files)
    return all_units, findings
