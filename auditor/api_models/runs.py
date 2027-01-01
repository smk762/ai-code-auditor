"""Runs: the list, one run's summary (``auditor/ui_runs.py``)."""
from __future__ import annotations

from typing import Any, Literal

from auditor.api_models import Shape

Severity = Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]


class Run(Shape):
    run_id: str
    pipeline: str
    status: str
    started_at: str | None
    finished_at: str | None
    scanned_repos: list[str]
    scanned_files: int
    code_units: int
    findings: int
    violations: int
    errors: list[Any]
    duration_ms: int | None
    current_stage: str
    repos_total: int
    repos_completed: int
    stage_timings_ms: dict[str, int | float]
    stage_status: dict[str, str]
    extra: dict[str, Any]


class RunRow(Run):
    findings_stored: int


class RunFilters(Shape):
    pipeline: str
    status: str
    limit: int
    offset: int


class RunsList(Shape):
    runs: list[RunRow]
    total: int
    pipelines: dict[str, int]
    statuses: dict[str, int]
    filters: RunFilters


class RepoRunRow(Shape):
    repo_name: str
    status: str
    attempts: int
    error_message: str
    updated_at: str | None


class FindingRef(Shape):
    id: int
    repo: str
    file_path: str
    path: str
    line: int
    type: str
    severity: Severity
    title: str
    source: str


class FindingsDelta(Shape):
    new: int
    fixed: int
    not_reviewed: int  # gone, but in a file this run didn't review all of: not known to be fixed
    reworded: int
    by_severity: dict[str, int]
    new_findings: list[FindingRef]
    fixed_findings: list[FindingRef]


class RunFindings(Shape):
    stored: int
    by_severity: dict[str, int]
    by_repo: dict[str, dict[str, int]]
    delta: FindingsDelta | None


class ReportFile(Shape):
    name: str
    url: str
    modified_at: str
    from_this_run: bool


class RunSummary(Shape):
    run: Run
    repos: list[RepoRunRow]
    previous: Run | None
    findings: RunFindings
    reports: list[ReportFile]
    combined_report_url: str | None
