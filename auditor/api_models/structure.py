"""Architecture (violations, extraction candidates, module cycles, patterns) and the ecosystem map
(``auditor/ui_arch.py``, ``auditor/structure_packs.py``, ``auditor/ui_topology.py``)."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from auditor.api_models import Shape

DecisionStatus = Literal["approved", "dismissed"]


class PackRef(Shape):
    id: str
    status: str


# ── violations and patterns ──────────────────────────────────────────────────

class Violation(Shape):
    rule: str
    repo: str
    path: str
    severity: str
    evidence: str
    entities: list[str]
    pack: PackRef | None


class ViolationFilters(Shape):
    rule: str
    repo: str
    limit: int
    offset: int


class Violations(Shape):
    source: Literal["json", "markdown"] | None  # None: no report has been written
    generated_at: str | None
    violations: list[Violation]
    total: int
    by_rule: dict[str, int]
    by_repo: dict[str, int]
    filters: ViolationFilters


class Pattern(Shape):
    name: str
    status: str
    domain: str
    recommendation: str
    risk: str


class Patterns(Shape):
    patterns: list[Pattern] | None  # None: no report has been written
    by_status: dict[str, int]


# ── extraction candidates ────────────────────────────────────────────────────

class CopyRisk(Shape):
    score: float
    copies: int
    churn: float
    agent_prs: int


class ExtractionDecision(Shape):
    status: DecisionStatus
    target_repo: str
    target_module: str
    note: str
    decided_at: str


class CandidateRow(Shape):
    id: str
    title: str
    domain: str
    priority: str
    score: float | None
    copy_risk: CopyRisk | None
    repos: list[str]
    copies: int
    left: int | None  # copies not gone yet, once approved
    reported: bool
    decision: ExtractionDecision | None
    pack: PackRef | None


class CandidateCopy(Shape):
    repo: str
    path: str
    symbol: str
    key: str
    suggested: bool
    chosen: bool
    state: Literal["left", "gone", "unknown"] | None  # None: not a copy its pack tracks


class Candidate(CandidateRow):
    units: list[CandidateCopy]
    rationale: list[str]
    risks: list[str]


class CandidateFilters(Shape):
    view: str
    repo: str
    limit: int
    offset: int


class CandidateList(Shape):
    found: bool  # False: no report and no decision yet
    generated_at: str | None
    candidates: list[CandidateRow]
    total: int
    views: dict[str, int]
    by_repo: dict[str, int]
    decisions_error: str
    candidates_error: str
    filters: CandidateFilters


class CandidateDetail(Shape):
    candidate: Candidate
    repos: list[str]
    default_target: str


class ExtractionDecided(Shape):
    id: str
    decision: DecisionStatus
    pack_id: str | None
    status: str | None
    left: int | None = None  # with the two below, only on an approval
    copies: int | None = None
    done: bool | None = None


class DecisionWithdrawn(Shape):
    id: str
    decision: None
    pack_status: Literal["obsolete"] | None


# ── module cycles ────────────────────────────────────────────────────────────

ProposalState = Literal["none", "offered", "review", "leave", "stale"]


class ModulePair(Shape):
    importer: str = Field(alias="from")
    to: str


class Cut(ModulePair):
    names: list[str]


class CycleImport(Cut):
    lazy: bool
    implicit: bool = False
    sites: list[str]


class ProposalBrief(Shape):
    author: str
    verdict: Literal["fix", "leave"]
    confidence: Literal["high", "medium", "low"]
    at: str


class CycleProposal(ProposalBrief):
    note: str
    why: str
    edges_key: str
    remove: list[ModulePair]
    add: list[ModulePair]
    repo: str
    stale: bool
    offered: bool


class UsedProposal(Shape):
    used: Literal["as_written", "edited"]
    author: str
    at: str
    note: str


class CycleDecision(Shape):
    status: DecisionStatus
    repo: str
    note: str
    decided_at: str
    members: list[str]
    edges: list[CycleImport]
    cuts: list[Cut]
    proposal: UsedProposal | None = None
    gone_at: str | None = None


class CycleRow(Shape):
    id: str
    repo: str
    members: list[str]
    cuts: list[Cut]
    reported: bool | None  # None: the repo couldn't be read whole
    decision: DecisionStatus | None
    decision_note: str
    was: str | None
    pack: PackRef | None
    proposal_state: ProposalState
    proposal: ProposalBrief | None


class CycleList(Shape):
    at: str | None
    cycles: list[CycleRow]
    unread: list[str]
    decisions_error: str


class ProposalAgent(Shape):
    id: str
    name: str


class CycleDetail(Shape):
    id: str
    repo: str
    members: list[str]
    reported: bool | None
    edges: list[CycleImport]
    cuts: list[Cut]
    edges_key: str
    decision: CycleDecision | None
    was: str | None
    pack: PackRef | None
    proposal_state: ProposalState
    proposal: CycleProposal | None
    note_min: int
    agents: list[ProposalAgent]  # who may be asked for a proposal on this repo


class CycleHandoff(Shape):
    id: str
    repo: str
    agent: str
    prompt: str
    url: str
    instruction: str


class CycleDecided(Shape):
    id: str
    decision: DecisionStatus
    pack_id: str | None
    status: str | None


# ── ecosystem map ────────────────────────────────────────────────────────────

class CodeRef(Shape):
    path: str
    line: int


class Facet(Shape):
    facet: str
    evidence: str


class RepoNode(Shape):
    id: str
    label: str
    kind: Literal["repo"]
    group: str
    mark: bool
    area: str
    role: str
    service_role: str | None
    violations: int
    files: int
    facets: list[Facet]
    badges: list[str]
    wiki: bool
    github: str | None
    head: str | None


class ServiceNode(Shape):
    id: str
    label: str
    kind: Literal["service"]
    category: str
    side: Literal["left", "right", "top"]


class FlowEdge(Shape):
    source: str
    target: str
    kind: Literal["flow"]
    weight: int
    label: str


class ImportEdge(Shape):
    source: str
    target: str
    kind: Literal["imports"]
    weight: int
    label: str
    evidence: list[CodeRef]


class UseEdge(Shape):
    source: str
    target: str
    kind: Literal["uses"]
    weight: int
    service: str
    label: str
    evidence: list[CodeRef]


class ViolationEdge(Shape):
    source: str
    target: str
    kind: Literal["violation"]
    weight: int
    label: str
    pack: str


class TopologyMap(Shape):
    nodes: list[RepoNode | ServiceNode]
    edges: list[FlowEdge | ImportEdge | UseEdge | ViolationEdge]
    mentions: list[UseEdge]
    groups: dict[str, str]
    stage_colours: dict[str, dict[str, str]]
    counts: dict[str, int]
    topology_generated_at: str | None
    min_files: int
