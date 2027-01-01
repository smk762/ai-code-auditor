"""Findings: the list, the trend, one finding, dropped candidates (``auditor/ui_findings.py``)."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from auditor.agent_pack import PackStatus
from auditor.api_models import Shape
from auditor.api_models.runs import FindingRef


class WikiPage(Shape):
    slug: str
    title: str
    cites: bool


class MergedPr(Shape):
    repo: str
    number: int
    title: str
    url: str
    merged_at: str


class RunRef(Shape):
    run_id: str
    pipeline: str
    started_at: str | None


class PackRef(Shape):
    id: str
    status: PackStatus
    kind: str


class FindingRow(FindingRef):
    """``is_new`` is missing on a fixed finding: it isn't in the run the list is about."""
    pack: PackRef | None
    is_new: bool | None = None


class PackWork(Shape):
    """Counts by pack status; "none" is a finding without a pack."""
    by_status: dict[str, int]
    resolved_by_severity: dict[str, int]
    open_by_severity: dict[str, int]


class FindingFacets(Shape):
    repos: list[str]
    sources: list[str]
    types: list[str]


class ListDelta(Shape):
    new: int
    fixed: int
    not_reviewed: int  # gone, but in a file this run didn't review all of: not known to be fixed
    reworded: int
    first_scan_repos: list[str]
    first_scan_new: int


class FindingFilters(Shape):
    repo: str
    severity: str
    source: str
    type: str
    q: str
    change: Literal["all", "new", "fixed"]
    pack_status: str
    limit: int
    offset: int


class ListPacks(Shape):
    by_status: dict[str, int]
    open_total: int
    open_ids: list[str]


class FindingsList(Shape):
    run: RunRef | None
    previous: RunRef | None
    matrix: dict[str, dict[str, int]]
    matrix_prev: dict[str, dict[str, int]] | None
    pack_matrix: dict[str, PackWork] | None
    facets: FindingFacets
    delta: ListDelta | None
    total: int
    filtered_total: int
    findings: list[FindingRow]
    trend: dict[str, list[int]]
    trend_all: list[int]
    packs: ListPacks
    filters: FindingFilters


class HistoryPoint(RunRef):
    scanned_repos: list[str]
    new_repos: list[str]
    unreviewed: dict[str, int]
    by_repo: dict[str, dict[str, int]]
    wontfix: dict[str, dict[str, int]]  # the part of by_repo whose pack is wontfix now; only severities it has


class WontfixFinding(Shape):
    """``note`` closed the pack; ``feedback`` is what an agent reported, where the note is empty or points at it."""
    id: int
    repo: str
    path: str
    line: int
    severity: str
    title: str
    source: str
    pack_id: str
    decided_at: str | None
    note: str
    feedback: str
    kind: Literal["false_positive", "fixed", "bulk", "other", "none"]


class WontfixFindings(Shape):
    run: RunRef | None
    findings: list[WontfixFinding]
    by_kind: dict[str, int]


class FindingsTrends(Shape):
    run: RunRef | None
    history: list[HistoryPoint]
    pack_matrix: dict[str, PackWork]  # over the findings the last point counts: each repo's latest audit


class SeenFinding(Shape):
    id: int
    title: str
    severity: str
    line: int
    reworded: bool


class Sighting(Shape):
    """``unreviewed``: the run didn't review all of the file, so a missing finding there isn't known to be gone."""
    run_id: str
    started_at: str | None
    finding: SeenFinding | None
    unreviewed: bool


class FindingPack(PackRef):
    title: str
    description_html: str
    recommendation_html: str
    draft_pr_url: str
    merged_prs: list[MergedPr]


class FindingDetail(Shape):
    finding: FindingRef
    run: RunRef
    previous: Sighting | None
    newest: Sighting | None
    pack: FindingPack | None
    same_file: list[FindingRef]
    same_file_total: int
    wiki: list[WikiPage]


class DropStage(Shape):
    n_in: int = Field(alias="in")
    kept: int
    dropped: int


class DropExample(Shape):
    """Which keys an example has depends on the stage that dropped it."""
    file: str | None = None
    line: int | None = None
    unit: str | None = None
    rule: str | None = None
    title: str | None = None
    type: str | None = None
    severity: str | None = None
    source: str | None = None
    duplicate_of: str | None = None
    item: str | None = None
    reply: str | None = None


class DropRow(Shape):
    repo: str
    stage: str
    reason: str
    count: int
    examples: list[DropExample]


class DroppedFindings(Shape):
    run_id: str
    at: str
    stages: dict[str, DropStage]
    drops: list[DropRow]
