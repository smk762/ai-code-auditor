"""Packs: one pack, the packs near it, and a status change (``auditor/ui_packs.py``)."""
from __future__ import annotations

from typing import Literal

from auditor.agent_pack import PackStatus
from auditor.api_models import Blocked, Shape
from auditor.api_models.findings import MergedPr, WikiPage
from auditor.api_models.runs import Severity


class HistoryEntry(Shape):
    status: str
    at: str
    note: str
    agent: str


class PatchTest(Shape):
    test: str
    patched: str
    base: str


class Evidence(Shape):
    kind: str
    reason: str
    waiver: str
    tool: str
    at: str
    base_sha: str
    tests_from: Literal["named", "matched", "whole_run", "not_recorded", ""]
    repro: list[str]
    others: list[PatchTest]
    notes: list[str]


class Feedback(Shape):
    category: str
    message: str
    agent: str
    at: str
    copied_from: str
    blocked_on: str


class RepoGuard(Shape):
    repo: str
    commit: str
    proof_test: str
    status: str
    note: str


class GuardedPack(Shape):
    id: str
    title: str
    repo: str
    path: str
    line: int
    status: str
    severity: str
    exception: bool


class ClassGuard(Shape):
    class_id: str
    guard_type: str
    guards: list[RepoGuard]
    children: list[GuardedPack]


class StoredFinding(Shape):
    id: int
    run_id: str


class PackDetail(Shape):
    id: str
    title: str
    status: PackStatus
    kind: str
    layer: str
    severity: Severity
    score: float
    repo: str
    path: str
    line: int
    run_id: str
    detected_at: str
    draft_pr_url: str
    merged_prs: list[MergedPr]
    duplicate_of: str
    recurrence_of: str
    brief_html: str
    history: list[HistoryEntry]
    evidence: Evidence | None
    feedback: list[Feedback]
    blocked: Blocked | None
    finding_class: str
    class_unverified: bool
    class_parent: str
    class_exception: str
    guard: ClassGuard | None
    finding: StoredFinding | None
    wiki: list[WikiPage]


class SimilarMatch(Shape):
    pack_id: str
    repo: str
    file_path: str
    kind: str
    finding_class: str | None
    title: str
    status: str
    severity: str
    detected_at: str | None
    resolved_at: str | None
    same_file: bool
    distance: float
    area_recurrence: bool


class SimilarQuery(Shape):
    pack_id: str | None
    repo: str | None
    statuses: list[str]
    before: str | None
    after: str | None
    max_distance: float
    k: int


class AreaRecurrence(Shape):
    threshold: float
    gate_passes: bool
    precision: float | None
    n: int | None
    evidence_only: bool
    any: bool


class SimilarPacks(Shape):
    """What is left out depends on why there are no matches; ``reason`` says it in words."""
    available: bool
    matches: list[SimilarMatch]
    reason: str | None = None
    dialect: str | None = None
    embedded: bool | None = None
    matchable: bool | None = None
    embedder: str | None = None
    evidence_only: bool | None = None
    query: SimilarQuery | None = None
    area_recurrence: AreaRecurrence | None = None


class AgentCredit(Shape):
    agent: str


class NoAgentCredit(AgentCredit):
    caller: str
    warning: str


class StatusSaved(Shape):
    id: str
    status: str
    status_note: str
    status_updated_at: str
    draft_pr_url: str | None
    attribution: AgentCredit | NoAgentCredit
    cap_note: str
