from __future__ import annotations

from typing import Any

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

    # Build a repo-scoped briefing and apply it to the client only for this call
    # so the briefing doesn't bleed across repos while keeping the caller's client.
    briefing = build_repo_briefing(repo.name, resolved_root, graph=graph)
    injected = llm is not None
    if llm is None:
        llm = LLMClient(repo_briefing=briefing)
        has_prev_briefing = False
        prev_briefing: Any = ""
    else:
        has_prev_briefing = hasattr(llm, "_repo_briefing")
        prev_briefing = getattr(llm, "_repo_briefing", "")

    files = scan_repo(repo)
    all_units: list[CodeUnit] = []
    findings: list[Finding] = []

    for file_path in files:
        all_units.extend(extract_code_units(repo.name, file_path))

    total = len(all_units)
    llm_lease_events = getattr(llm, "lease_events", None)
    lease_start = len(llm_lease_events) if llm_lease_events is not None else 0
    llm_unreviewed = getattr(llm, "unreviewed_files", None)
    prev_unreviewed = set(llm_unreviewed) if llm_unreviewed is not None else None
    if llm_unreviewed is not None:
        llm_unreviewed.clear()
    call_unreviewed: set[str] = set()
    briefing_set = False
    try:
        if injected:
            try:
                llm._repo_briefing = briefing
                briefing_set = True
            except AttributeError:
                pass
        with llm.gpu_lease(repo.name):
            for i, unit in enumerate(all_units, start=1):
                findings.extend(llm.analyze_code(unit, repo_path=str(resolved_root)))
                llm.report_gpu_progress(i, total, stage=f"{repo.name}: {i}/{total} units")
    finally:
        if injected and briefing_set:
            if not has_prev_briefing:
                if hasattr(llm, "_repo_briefing"):
                    delattr(llm, "_repo_briefing")
            else:
                llm._repo_briefing = prev_briefing
        current_lease_events = getattr(llm, "lease_events", None)
        if lease_events is not None and current_lease_events is not None:
            lease_events.extend(current_lease_events[lease_start:])
        current_unreviewed = getattr(llm, "unreviewed_files", None)
        if current_unreviewed is not None:
            call_unreviewed = set(current_unreviewed)
            if prev_unreviewed is not None:
                current_unreviewed.update(prev_unreviewed)

    static = run_static_checks(repo.name, str(resolved_root))
    exclude = tuple(getattr(repo, "exclude", ()) or ())
    if exclude:  # scanned whole, then the repo's excluded files (test samples, not product code) are dropped
        static = drop_excluded(static, str(resolve_repo_path(repo)), exclude)
    findings.extend(static)
    if unreviewed is not None:
        unreviewed.update(call_unreviewed)
    return all_units, findings
