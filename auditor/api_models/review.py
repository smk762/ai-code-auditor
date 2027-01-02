"""The Overview, Repos, pull requests, reports and MCP pages."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from auditor.api_models import Shape
from auditor.api_models.runs import FindingRef, Run

# ── Overview (auditor/ui_overview.py) ────────────────────────────────────────


class LatestFindings(Shape):
    run_id: str
    pipeline: str
    started_at: str | None
    repos: int
    by_severity: dict[str, int]
    total: int


class PackCounts(Shape):
    total: int
    status_counts: dict[str, int]
    updated_at: str | None


class MonthSpend(Shape):
    spent: float
    cap: float | None
    month_start: str


class PrCounts(Shape):
    generated_at: str | None
    open: int
    blocked: int
    ready: int
    p0: int


class NightHeadline(Shape):
    run_id: str
    generated_at: str | None
    headline: str
    decisions_needed: int


class Attention(Shape):
    kind: Literal["suspended", "run", "spend", "jobs", "prs_p0", "prs_blocked", "decisions", "packs_high",
                  "packs_unverified", "merges_unread", "merges_unproven", "pack_decisions", "alert"]
    level: Literal["critical", "warn"]
    text: str


class Overview(Shape):
    generated_at: str
    last_run: Run | None
    findings: LatestFindings | None
    packs: PackCounts | None
    spend: MonthSpend | None
    prs: PrCounts | None
    night: NightHeadline | None
    attention: list[Attention]
    errors: list[str]


# ── Repos (auditor/ui_repos.py) ──────────────────────────────────────────────


class RepoTip(Shape):
    branch: str | None
    sha: str
    committed_at: str | None
    checked_at: str | None
    mirror_sha: str | None
    mirror_behind: bool


class RepoAudit(Shape):
    run_id: str
    pipeline: str
    status: str
    at: str | None


class FindingsRun(Shape):
    run_id: str
    pipeline: str
    started_at: str | None


class RepoFindings(Shape):
    by_severity: dict[str, int]
    total: int
    new: int
    run: FindingsRun  # the newest one that scanned this repo
    latest: bool  # False: the newest findings run left this repo out, so the numbers are older
    has_baseline: bool


class RepoPacks(Shape):
    open: int
    claimed: int
    in_progress: int
    unverified: int
    resolved: int
    wontfix: int
    obsolete: int
    open_high: int


class ProjectEnv(Shape):
    project: str
    status: str
    missing: list[str]


class RepoTestEnv(Shape):
    projects: int
    ready: int
    failing: list[ProjectEnv]
    error: str
    at: str | None


class ReadinessCheck(Shape):
    id: str
    label: str
    level: int
    status: str
    detail: str | None


class FixOutcomes(Shape):
    resolved: int
    waived: int
    unverified: int
    waived_rate: float | None
    waived_n: int
    unverified_rate: float | None
    unverified_n: int
    insufficient: bool


class RepoReadiness(Shape):
    level: int | None
    name: str | None
    at_least: int | None
    reason: str
    next_level: list[ReadinessCheck]
    failing: list[ReadinessCheck]
    outcomes: FixOutcomes | None


class RankPin(Shape):
    repo: str
    agent: str
    tier: str
    rank: str
    reason: str


class RankUnit(Shape):
    unit: str
    agent: str
    tier: str
    rank: str
    run: int
    n: int | None
    eligible_for: str | None
    harms: int
    waiting: int
    verdict: str | None
    prior: str | None
    reason: str | None
    prs_here: int


class RepoAutonomy(Shape):
    default: str
    pinned: RankPin | None
    units: list[RankUnit]


class OpenWork(Shape):
    open: int
    blocked: int


class RepoGithub(Shape):
    prs: OpenWork
    issues: OpenWork | None  # None: the GitHub token may not read this repo's issues (unknown, not zero)


class RepoCard(Shape):
    name: str
    github_url: str | None
    tip: RepoTip | None
    last_audit: RepoAudit | None
    findings: RepoFindings | None
    packs: RepoPacks
    violations: int | None
    wiki: bool
    test_env: RepoTestEnv | None
    readiness: RepoReadiness | None
    autonomy: RepoAutonomy | None
    github: RepoGithub | None


class AutonomyDefaults(Shape):
    default: str
    ceiling: str
    earn: dict[str, int]


class LevelOutcomes(FixOutcomes):
    level: str
    name: str
    repos: list[str]


class ReadinessComparison(Shape):
    min_sample: int
    by_level: list[LevelOutcomes]


class ReadinessSummary(Shape):
    at: str | None
    comparison: ReadinessComparison | None


class ReposSummary(Shape):
    repos: list[RepoCard]
    findings_run: FindingsRun | None
    findings_has_baseline: bool
    poll_updated_at: str | None
    pr_intel_at: str | None
    autonomy: AutonomyDefaults | None
    readiness: ReadinessSummary | None
    errors: list[str]


class RepoPackRef(Shape):
    id: str
    title: str
    severity: str
    status: str
    path: str


class RepoPrRef(Shape):
    ref: str
    number: int
    title: str
    url: str
    state: str
    next_action: str
    idle_days: float


class RepoPage(Shape):
    repo: RepoCard
    poll_updated_at: str | None
    pr_intel_at: str | None
    audits: list[RepoAudit]
    top_findings: list[FindingRef]
    top_packs: list[RepoPackRef]
    prs: list[RepoPrRef]
    errors: list[str]


# ── Pull requests (auditor/pr_intel.py) ──────────────────────────────────────


class PrCheck(Shape):
    name: str
    url: str


class PrDep(Shape):
    slug: str
    number: int
    verb: str


class PrLink(Shape):
    slug: str
    number: int


class PrBlocker(Shape):
    kind: str
    detail: str
    ref: str
    url: str


class Pr(Shape):
    repo: str
    slug: str
    number: int
    title: str
    url: str
    author: str
    base: str
    head: str
    default_branch: str
    draft: bool
    created_at: str
    updated_at: str
    mergeable: str
    merge_state: str
    review_decision: str
    failed_checks: list[PrCheck]
    pending_checks: int
    labels: list[str]
    release: bool
    deps: list[PrDep]
    dependants: list[PrLink]
    closes: list[PrLink]
    blockers: list[PrBlocker]
    blocks: list[str]
    state: str
    next_action: str
    score: float
    p0: bool
    linchpin: list[str]
    cross_repo: bool
    ref: str
    idle_days: float
    open_days: float


class PlanStep(Shape):
    step: int
    ref: str
    url: str
    title: str
    state: str
    action: str
    after: list[str]
    unblocks: list[str]
    release: bool
    p0: bool
    score: float


class Linchpin(Shape):
    ref: str
    slug: str
    number: int
    kind: str
    repo: str
    title: str
    url: str
    external: bool
    labels: list[str]
    reasons: list[str]
    cycle: str
    holds: list[str]
    repos_held: list[str]
    chains: list[list[str]]
    waits_on: list[str]
    state: str
    draft: bool
    next_action: str


class Edge(Shape):
    """``from`` waits on ``to``."""

    waiting: str = Field(alias="from")
    to: str
    source: str


class CycleCut(Edge):
    suggestion: str


class Cycle(Shape):
    id: str
    members: list[str]
    repos: list[str]
    cross_repo: bool
    loop: list[str]
    edges: list[Edge]
    cut: CycleCut


class OpenIssue(Shape):
    ref: str
    repo: str
    number: int
    title: str
    url: str
    labels: list[str]
    waits_on: list[str]
    holds: list[str]
    p0: bool


class PrStateCounts(Shape):
    open: int
    blocked: int
    waiting: int
    pending: int
    ready: int
    draft: int
    p0: int
    cycles: int


class RepoError(Shape):
    repo: str
    error: str


class RefError(Shape):
    ref: str
    error: str


class LabelRun(Shape):
    label: str
    dry_run: bool
    added: list[str]
    removed: list[str]
    errors: list[RefError]


class PrReport(Shape):
    generated_at: str
    repos_checked: int
    counts: PrStateCounts
    stale_days: int
    stale: int
    prs: list[Pr]
    plan: list[PlanStep]
    linchpins: list[Linchpin]
    cycles: list[Cycle]
    issues: list[OpenIssue]
    edges: list[Edge]
    errors: list[RepoError]
    issues_unread: list[str] | None = None  # repos whose PRs were read but not their issues; absent in an older report
    spoken: str
    labels: LabelRun | None = None  # only when the P0 label is switched on


# ── Reports and MCP ──────────────────────────────────────────────────────────


class ReportView(Shape):
    name: str
    bytes: int
    modified_at: str
    html: str


class McpArgument(Shape):
    name: str
    type: str
    default: str


class McpTool(Shape):
    name: str
    read_only: bool
    html: str
    arguments: list[McpArgument]


class McpPage(Shape):
    endpoint: str
    connect_html: str
    loop: str
    tools: list[McpTool]


# ── Stage 2 PR-free landing submissions (#2660) ─────────────────────────────


class SubmissionStages(Shape):
    submitted: str
    validated: str
    queued: str
    tested: str
    landed: str


class SubmissionEvidence(Shape):
    pack: str
    kind: str
    tool: str
    reason: str
    at: str


class LandingSubmissionView(Shape):
    id: str
    repo: str
    agent: str
    unit: str
    grant: str
    title: str
    commit_message: str
    base_sha: str
    fingerprint: str
    context_fingerprint: str
    packs: list[str]
    classes: list[str]
    paths: list[str]
    added_lines: int
    evidence: list[SubmissionEvidence]
    trial_arm: Literal["direct_land", "control_pr"]
    state: Literal["queued", "testing", "held", "landed", "left", "superseded"]
    held: bool
    hold_reason: str
    held_by: str
    held_at: str
    batch_id: str
    tested_sha: str
    commit_sha: str
    commit_url: str
    left_code: str
    left_reason: str
    left_at: str = ""
    conflicts: int = 0
    pr: int = 0
    superseded_by: str
    superseded_at: str = ""
    stages: SubmissionStages
    stale: bool
    stale_reason: str


class LandedCommitRow(Shape):
    id: str
    repo: str
    slug: str
    commit_sha: str
    url: str
    title: str
    landed_at: str
    pack_ids: list[str]
    claimed_agents: list[str]
    batch_id: str = ""


class LandingSubmissionsReport(Shape):
    submissions: list[LandingSubmissionView]
    landed: list[LandedCommitRow]


class LandingHoldAnswer(Shape):
    ok: bool
    submission: LandingSubmissionView
