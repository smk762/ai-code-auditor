"""Agent trust: ranks, gates, tagging, harness changes, evidence, activity and comparisons (``auditor/ui_trust.py``,
``auditor/trust_status.py``, ``auditor/harness_changes.py``, ``auditor/comparison_report.py``)."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from auditor.api_models import Shape

Rank = Literal["report", "pr", "merge"]
Tier = Literal["LOW", "MEDIUM", "HIGH"]
Verdict = Literal["short", "below", "above", "unclear"]
TagLevel = Literal["nightly", "rc", "release"]


class CodeText(Shape):
    code: str
    text: str


# ── ranks ────────────────────────────────────────────────────────────────────

class EffectivenessRule(Shape):
    signal: str
    window: int
    min_sample: int
    tolerance: dict[str, float]


class RankPolicy(Shape):
    default: Rank
    floor: Rank
    ceiling: Rank
    mature_days: int
    earn: dict[str, int]
    effectiveness: EffectivenessRule
    page: str


class Pin(Shape):
    agent: str
    tier: str
    repo: str
    rank: Rank
    reason: str


class SuspendedScope(Shape):
    id: str
    repo: str
    finding_class: str
    agent: str
    reason: str
    by: str | None
    at: str | None


class GrantView(Shape):
    id: str
    agent: str
    repos: list[str]
    tier_ceiling: Tier | None
    reason: str
    by: str
    at: str
    expires: str


class Badges(Shape):
    provisional: bool
    inherited_from: str | None
    eligible_for: Rank | None
    earned: Rank | None
    pinned: Pin | None
    repo_pins: list[Pin]
    suspended: list[SuspendedScope]
    suspended_everywhere: bool
    grants: list[GrantView]


class UnitRow(Shape):
    unit: str
    agent: str
    tier: Tier
    in_state: bool
    rank: Rank
    badges: Badges
    may_merge: bool
    merge_by_grant: bool
    next_rank: Rank | None
    blocker: str | None
    blockers: int
    run: int
    n: int
    fraction: float
    harms: int
    maturing: int
    waiting_labels: int
    verdict: Verdict
    came_back: int
    packs: int
    min_sample: int
    lower: float
    upper: float
    tolerance: float


class NoHistory(Shape):
    agent: str
    tier: Tier
    rank: Rank


class TrustUnits(Shape):
    generated_at: str
    refreshed_at: str | None
    state_has_ranks: bool
    policy: RankPolicy
    grants_live: int
    suspensions_active: int
    harm_label_page: str
    pending_harm_candidates: int
    pending_harm_candidates_verified: int
    units: list[UnitRow]
    no_history: list[NoHistory]


class FlowRecord(Shape):
    """When the claims were counted, and the window they are from."""
    generated_at: str | None
    since: str | None
    until: str | None


class FlowLink(Shape):
    """Packs of one tier that one agent claimed, by who would merge their fix now: ``person``, ``earned`` (the
    server, on the agent's rank), ``grant:<id>`` (the server, on that grant) or ``no_pr``."""
    tier: Tier
    agent: str
    merger: str
    packs: int


class FlowResult(Shape):
    agent: str
    tier: Tier
    resolved: int
    unverified: int
    wontfix: int
    returned: int
    none: int


class FlowGrant(Shape):
    id: str
    agent: str
    repos: list[str]
    tier_ceiling: Tier | None
    reason: str | None
    by: str | None
    expires: str


class TrustFlow(Shape):
    generated_at: str
    record: FlowRecord
    range: Literal["day", "week"]
    note: str
    repo: str | None
    repos: dict[str, int]
    shared_token_packs: int
    open: dict[str, int]
    flows: list[FlowLink]
    results: list[FlowResult]
    ranks: list[NoHistory]
    reasons: dict[str, dict[str, int]]
    grants: list[FlowGrant]


class Decision(Shape):
    rank: Rank
    level: str
    may_open_pr: bool
    may_merge: bool
    reason: str
    unit: str
    scope: str
    sensitive: bool
    irreversible: bool
    eligible_for: Rank | None
    provisional: bool
    tiers: dict[str, str]


class Need(CodeText):
    more: int | None = None
    have: int | None = None
    need: int | None = None


class Progress(Shape):
    run: int
    n: int
    fraction: float


class NextRank(Shape):
    rank: Rank | None
    needs: list[Need]
    keeps: str | None = None
    progress: Progress


class MaturingPr(Shape):
    pr: str | None
    merged_at: str | None
    matures_at: str | None


class Maturing(Shape):
    count: int
    prs: list[MaturingPr]
    oldest_matures_at: str | None
    listed: bool
    mature_days: int


class WaitingLabels(Shape):
    count: int
    ids: list[str]
    page: str


class HarmRun(Shape):
    run: int
    n: int
    to_go: int
    prs: int
    harms: int
    unproven: int
    not_counted: int
    fixed_forward: int
    bounds_harm_below: float | None
    maturing: Maturing
    candidates: WaitingLabels


class UnitEffectiveness(Shape):
    verdict: Verdict
    came_back: int
    packs: int
    rate: float | None
    lower: float
    upper: float
    tolerance: float
    window: int
    min_sample: int
    signal: str
    sample_fraction: float


class LastHarm(Shape):
    pr: str | None
    at: str | None
    why: str
    kind: str
    candidate: str | None = None
    reverts: list[str] | None = None
    labelled_by: str | None = None
    labelled_at: str | None = None
    note: str | None = None


class Unlocks(Shape):
    may_open_pr: bool
    may_merge: bool
    route_may_merge_by_grant: bool
    lines: list[str]


class Prior(Shape):
    prs: int
    reverted: int
    fixed_forward: int
    packs: int
    by: str
    attributions: dict[str, int]
    came_back: dict[str, int]
    rate: float | None
    text: str


class CostRow(Shape):
    action_type: str
    model: str | None
    n: int
    resolved: int
    correct_verdict: int
    nothing: int
    usd: float | None
    priced: int
    usd_per_success: float | None
    usd_per_success_interval: list[float | None] | None
    tokens_in: int | None
    tokens_out: int | None
    tokens_per_success: int | None
    usd_estimate: float | None
    estimated: int | None
    estimate_per_success: float | None
    is_estimate: bool


class UnitCost(Shape):
    rows: list[CostRow]
    note: str


class RecentMerge(Shape):
    at: str | None
    repo: str
    pr: int | None
    url: str | None = None
    outcome: str
    who: str
    grant: str | None = None
    merge_sha: str | None = None
    codes: list[CodeText]
    reasons: list[str]
    source: str


class Unit(Shape):
    unit: str
    agent: str
    tier: Tier
    history: bool
    in_state: bool
    rank: Rank
    reason: str
    since: str | None
    decide: Decision
    badges: Badges
    next: NextRank
    run: HarmRun
    effectiveness: UnitEffectiveness
    last_harm: LastHarm | None
    unlocks: Unlocks
    prior: Prior | None
    cost: UnitCost
    recent: list[RecentMerge]
    by_repo: dict[str, int]
    by_class: dict[str, int]


class CostSource(Shape):
    generated_at: str | None
    window_days: int | None
    by_agent: bool
    note: str
    page: str
    missing: str | None


class ComparisonsLink(Shape):
    json_url: str = Field(alias="json")
    page: str


# ── tagging ──────────────────────────────────────────────────────────────────

class TagLevelRule(Shape):
    level: TagLevel
    tags: str
    requires: list[CodeText]
    includes: list[TagLevel]


class TagGrantView(Shape):
    id: str
    repo: str
    level: TagLevel
    by: str
    reason: str
    at: str
    expires: str


class TagMade(Shape):
    at: str | None
    repo: str
    level: str
    tag: str
    sha: str | None
    caller: str | None
    grant: str | None


class NightlyTagCall(Shape):
    repo: str
    level: str
    outcome: str
    tag: str | None
    sha: str | None
    codes: list[str]
    reasons: list[str]
    text: str


class NightlyTags(Shape):
    at: str
    date: str
    dry_run: bool
    grants: int
    repos: list[str]
    calls: list[NightlyTagCall]
    failed: bool
    counts: dict[str, int]
    note: str | None


class Tagging(Shape):
    levels: list[TagLevelRule]
    every_level: list[CodeText]
    grants: list[TagGrantView]
    recent: list[TagMade]
    nightly: NightlyTags | None
    forecast: str
    source: str


class TrustRanks(Shape):
    generated_at: str
    refreshed_at: str | None
    state_has_ranks: bool
    profile: str | None
    policy: RankPolicy
    ranks: list[Rank]
    tiers: list[Tier]
    agents: list[str]
    units: list[Unit]
    grants_live: int
    suspensions_active: int
    cost: CostSource
    comparisons: ComparisonsLink
    tagging: Tagging
    harm_label_page: str
    source: str


class OtherHarm(Shape):
    """Harm that doesn't block a tag, counted, with where a person looks."""
    blocking_kinds: list[str]
    window: str
    came_back: int
    unlabelled: int
    where: dict[str, str]
    note: str


class ForecastLevel(Shape):
    level: TagLevel
    would_tag: bool
    tag: str | None
    sha: str | None
    text: str
    harm: OtherHarm | None
    not_checked: dict[str, str]
    codes: list[CodeText]
    reasons: list[str]


class ForecastRepo(Shape):
    repo: str
    granted: list[TagLevel]
    levels: list[ForecastLevel]


class TagForecast(Shape):
    generated_at: str
    repos: list[ForecastRepo]
    not_checked: dict[str, str]
    source: str
    cached: bool


# ── gates and headline numbers ───────────────────────────────────────────────

class GateRow(Shape):
    id: str
    component: str
    issue: int
    description: str
    op: Literal["<=", ">="]
    threshold: float
    min_n: int
    informational: bool
    suspends_on_fail: bool
    status: Literal["pass", "fail", "insufficient", "pending"] | None
    value: float | None
    n: int | None
    note: str
    source: str
    interval: list[float] | None
    bound_note: str


class GateSummary(Shape):
    passed: int = Field(alias="pass")
    fail: int
    insufficient: int
    pending: int
    informational: int


class GateWeek(Shape):
    week: str
    green: bool


class GatesExit(Shape):
    met: bool
    weeks: list[GateWeek]


class WorseMetric(Shape):
    metric: str
    before: float = Field(alias="from")
    after: float = Field(alias="to")


class MetricsExit(Shape):
    met: bool
    weeks: int
    worse: list[WorseMetric] | None = None
    note: str | None = None


class EpicExit(Shape):
    gates_two_weeks: GatesExit
    metrics_four_weeks: MetricsExit
    met: bool


class TrustGates(Shape):
    evaluated_at: str | None
    gates: list[GateRow]
    rule: str
    source: str
    summary: GateSummary | None
    exit: EpicExit | None


class BarWindow(Shape):
    days: int
    since: str
    resolutions: int
    lint_only: int
    waived: int
    rate: float | None
    waiver_rate: float | None


class LintOnly(Shape):
    validator: int
    lint_only: int
    manual: int
    rate: float | None
    since_bar: int
    lint_only_since_bar: int
    rate_since_bar: float | None
    waiver_rate: float | None
    window: BarWindow


class CameBack(Shape):
    observed: int
    regressed: int
    disputed: int
    disputed_rereports: int
    pending: int
    unlanded: int
    rate: float | None


class RevertedPrs(Shape):
    observed: int
    mature: int
    reverted: int
    fixed_forward: int
    rate: float | None
    mature_days: int


class Persistence(Shape):
    findings: int
    refound: int
    rate: float | None


class ClosedByHand(Shape):
    closed: int
    reopened: int


class PackGc(Shape):
    closed: int
    rate: float | None
    not_gc: ClosedByHand


class HeadlineInputs(Shape):
    finding_packs: int
    open_finding_packs: int
    runs: int
    first_scan: str | None


class TrustHeadline(Shape):
    generated_at: str
    inputs: HeadlineInputs
    unverified_packs: int
    false_resolve: LintOnly
    recurrence: CameBack
    agent_prs: RevertedPrs | None
    scan_persistence: Persistence
    reopen_rate: float | None
    gc: PackGc


class HistoryPoint(Shape):
    """One measurement. A field added later is absent from the rows before it."""
    at: str
    false_resolve_rate: float | None = None
    false_resolve_rate_since_bar: float | None = None
    false_resolve_rate_window: float | None = None
    reopen_rate: float | None = None
    recurrence_rate: float | None = None
    recurrence_observed: int | None = None
    unlanded_fixes: int | None = None
    dispute_rate: float | None = None
    waiver_rate: float | None = None
    gc_closed: int | None = None
    gc_reopen_rate: float | None = None
    unverified_packs: int | None = None
    scan_persistence: float | None = None
    revert_rate: float | None = None
    agent_prs: int | None = None
    verified_agent_prs: int | None = None
    verified_mature_share: float | None = None
    pack_revert_rate: float | None = None
    trailer_packs: int | None = None
    open_finding_packs: int | None = None
    introduced_medium_plus_per_merge: float | None = None
    pr_fix_cleared_rate: float | None = None
    pr_fixes_judged: int | None = None


class TrustHistory(Shape):
    history: list[HistoryPoint]


# ── evidence ─────────────────────────────────────────────────────────────────

class RepoRates(Shape):
    repo: str
    validator: int
    lint_rate: float | None
    observed: int
    regressed: int
    disputed: int
    persistence: float | None


class CauseExample(Shape):
    pack_id: str
    repo: str
    title: str


class CausePrecision(Shape):
    n: int
    precision: float


class CausesPrecision(Shape):
    n: int
    min_sample: int
    status: Literal["insufficient", "measured"]
    overall: float | None = None
    by_cause: dict[str, CausePrecision] | None = None


class Causes(Shape):
    causes: list[str]
    total: int
    by_cause: dict[str, int]
    by_outcome: dict[str, dict[str, int]]
    by_repo: dict[str, dict[str, int]]
    precision: CausesPrecision
    examples: dict[str, list[CauseExample]]


class Fidelity(Shape):
    repro_resolved: int
    labels: dict[str, int]
    n: int
    min_sample: int
    status: Literal["insufficient", "measured"]
    exercises_rate: float | None


class RuntimeItem(Shape):
    pack_id: str
    repo: str
    title: str
    needs: str
    waiver: str
    resolved_at: str | None


class RuntimeUnchecked(Shape):
    total: int
    by_repo: dict[str, int]
    not_runtime: dict[str, int]
    items: list[RuntimeItem]


class TrustEvidence(Shape):
    generated_at: str
    repos: list[RepoRates]
    causes: Causes
    fidelity: Fidelity
    runtime: RuntimeUnchecked


# ── activity ─────────────────────────────────────────────────────────────────

class Recurrence(Shape):
    pack_id: str
    repo: str
    path: str
    title: str
    kind: str
    resolved_at: str
    resolve_note: str
    evidence: str


class AgentPr(Shape):
    repo: str
    number: int
    title: str
    url: str | None
    merged_at: str | None
    pack_ids: list[str] | None
    agent: str | None
    attribution: str | None
    attribution_problem: str | None
    claimed_agents: list[str] | None
    mature: bool
    observed: bool
    reverts: list[str] | None
    fixes: list[str] | None


class AgentPrs(Shape):
    merged: int
    mature_days: int
    attribution: dict[str, int]
    prs: list[AgentPr]


class WeekFlow(Shape):
    new: dict[str, int]
    gone: dict[str, int]


class TrustActivity(Shape):
    generated_at: str
    recurrences: list[Recurrence]
    recurrences_total: int
    agent_prs: AgentPrs | None
    flow: dict[str, WeekFlow]


class Refusals(Shape):
    day: str
    route: str
    count: int


class WriteRequests(Shape):
    days: int
    requests: int
    by_route: dict[str, int]
    by_caller: dict[str, int]
    by_origin: dict[str, int]
    refused: list[Refusals]


# ── harness changes ──────────────────────────────────────────────────────────

ChangeState = Literal["waiting", "as_expected", "no_change", "contrary", "insufficient"]


class Reading(Shape):
    value: float | None = None
    n: int | None = None
    min_n: int | None = None
    status: str | None = None
    since: str | None = None
    measured_at: str | None = None


class Observation(Shape):
    type: str
    change_id: str
    at: str
    window: str | None = None
    source: str | None = None
    after: Reading
    verdict: ChangeState
    final: bool | None = None
    before: Reading | None = None
    also_judged: list[str] | None = None
    margin: float | None = None


class ChangeSpend(Shape):
    usd: float | None
    ledger_usd: float | None
    manual_usd: float | None
    lanes: list[str]
    note_prefix: str
    since: str | None
    until: str | None
    profile: str
    accruing: bool
    status: Literal["unknown", "known", "accruing", "ledger_unreadable"]


class SpendLine(Shape):
    type: str
    change_id: str
    at: str
    usd: float
    note: str


class HarnessChange(Shape):
    id: str
    type: str
    at: str
    component: str
    change: str
    rationale: str
    problem: str | None = None
    gulf: str | None = None
    metric: str
    expect: str
    better: str
    judge_after: str
    before: Reading
    expected_effect: float | None = None
    expected_value: str | None = None
    latest: Observation | None
    state: ChangeState
    observations: int
    window: str
    give_up_after: str | None
    due: bool
    unjudgeable: str
    spend: ChangeSpend
    spend_lines: list[SpendLine]
    observed_effect: float | None
    gain: float | None
    usd_per_unit: float | None


class SpendTotal(Shape):
    usd: float
    changes_priced: int
    changes_unknown: int


class HarnessChanges(Shape):
    changes: list[HarnessChange]
    total: int
    counts: dict[str, int]
    by_gulf: dict[str, dict[str, int]]
    spend: SpendTotal


# ── comparisons ──────────────────────────────────────────────────────────────

class NotCounted(Shape):
    packs: int
    sessions: int


class HandedOver(Shape):
    packs: int
    sessions: int
    resolved: int
    to: dict[str, int]
    reasons: dict[str, int]


class AfterOutsideFailed(Shape):
    packs: int
    sessions: int
    resolved: int
    outcomes: dict[str, int]
    usd: float


class SkippedPacks(Shape):
    runs: int
    events: int
    packs: int
    never_attempted: int
    budget: bool
    text: str
    last_why: str


class LaterOutcomes(Shape):
    known: bool
    why: str | None = None
    prs: int | None = None
    mature: int | None = None
    reverted: int | None = None
    harm_labelled: int | None = None
    harm_pending_label: int | None = None
    came_back: int | None = None
    signal: str | None = None
    packs_without_pr: int | None = None


class ArmCost(Shape):
    usd: float | None
    priced_packs: int
    ci_fix_sessions: int
    usd_per_resolved: float | None
    usd_per_resolved_interval: list[float | None] | None
    tokens: int | None
    tokens_per_resolved: int | None
    plan_sessions: int
    plan_estimate_usd: float | None


class ArmOutcomes(Shape):
    resolved: int
    resolved_not_credited: int
    wontfix: int
    unverified: int
    error: int
    no_verdict: int


class ArmReport(Shape):
    agent: str
    model: str
    share_pct: float | None
    assigned: int
    assigned_open: int
    assigned_open_by_repo: dict[str, int]
    assigned_share: float | None
    held: dict[str, int]
    attempted: int
    sessions: int
    forced_not_counted: NotCounted
    refused_not_counted: NotCounted | None = None  # None: a report stored before refusals were kept apart
    handed_over: HandedOver | None = None  # None: a report stored before hand-overs
    after_outside_failed: AfterOutsideFailed | None = None  # None: a report stored before they were kept apart
    resolved: int
    resolve_rate: float | None
    resolve_interval: list[float] | None
    by_evidence: dict[str, int]
    outcomes: ArmOutcomes
    errors: dict[str, int]
    skipped: dict[str, SkippedPacks]
    skipped_for_budget: int
    later: LaterOutcomes
    cost: ArmCost


class PairGap(Shape):
    a: str
    b: str
    n_a: int
    n_b: int
    rate_a: float | None
    rate_b: float | None
    gap: float | None
    gap_interval: list[float] | None
    detectable_gap: float | None
    n_for_10_points: int | None
    state: Literal["not_enough_data", "no_gap_shown", "gap_shown"]
    text: str


class ComparisonReport(Shape):
    name: str
    tier: Tier
    salt: str
    deal: str
    start: str | None
    covers_pct: float
    rule: str
    note: str
    source: str
    sample: str | None
    sample_per_arm: dict[str, int] | None
    arms: list[ArmReport]
    started: bool
    in_use: bool = True  # False: task routing deals its packs now (config/routing.yaml)
    pairs: list[PairGap]
    eligible_in_tier: int
    no_sessions_why: str | None


class Comparisons(Shape):
    generated_at: str
    config: str
    task_routing: bool = False
    comparisons: list[ComparisonReport]
    tier_model: dict[str, int]
    eligible: dict[str, int]
    min_per_arm: int
    rule: str
    method: dict[str, str]


# ── the finder models of a mix (auditor/finder_report.py) ────────────────────

class CountedShare(Shape):
    k: int
    n: int
    share: float | None
    interval: list[float] | None


class PerHundred(Shape):
    n: int
    rate: float | None
    interval: list[float] | None


class FinderUnits(Shape):
    dealt: int
    closed_left_out: int
    nights: int
    reviewed: int
    reviewed_share: CountedShare
    not_reviewed: dict[str, int]
    deferred_ever: int
    asked_again: int
    nights_deferred: int
    why: dict[str, int]


class DelegatedUnits(Shape):
    handed_over: int
    why: dict[str, int]
    taken_on: int
    taken_reviewed: int
    taken_new_packs: int
    taken_confirmed: int


class SharedNights(Shape):
    a: int
    b: int
    shared: int


class FinderFindings(Shape):
    total: int
    by_severity: dict[str, int]
    per_100_units: PerHundred


class FinderPacks(Shape):
    new: int
    confirmed: int
    fixed: int
    wrong: int
    no_verdict: int
    undecided: int
    false_positive: int
    confirmed_medium_up: int
    decided_share: CountedShare
    confirmed_share: CountedShare
    wrong_share: CountedShare
    confirmed_per_100_units: PerHundred


class DollarsPer(Shape):
    usd: float | None
    interval: list[float | None] | None


class FinderCost(Shape):
    usd: float | None
    per_unit: float | None
    per_finding: DollarsPer
    per_confirmed: DollarsPer


class DecisionSpeed(Shape):
    days: int
    decided_in_time: CountedShare
    median_days: float | None


class JudgedPacks(Shape):
    confirmed: int
    fixed: int
    wrong: int


class FactorBalance(Shape):
    difference: float
    group: str
    off: bool


class FinderArm(Shape):
    model: str
    share_pct: float
    units: FinderUnits
    delegated: DelegatedUnits
    findings: FinderFindings
    packs: FinderPacks
    cost: FinderCost
    speed: DecisionSpeed
    judged_by: dict[str, int]
    own: JudgedPacks
    others: JudgedPacks
    balance: dict[str, FactorBalance]


FinderVerdict = Literal["better", "worse", "not_enough_data"]


class FinderMeasure(Shape):
    state: FinderVerdict
    a: float | None
    b: float | None
    n_a: int
    n_b: int
    gap: float | None
    interval: list[float | None] | None
    detectable: float | None
    covers: float | None
    why: str


class FinderPair(Shape):
    a: str
    b: str
    adjusted_for: list[str]
    nights: SharedNights
    measures: dict[str, FinderMeasure]
    verdict: FinderVerdict


class HuntTurns(Shape):
    tasks: dict[str, int]
    text: str


class FinderSpend(Shape):
    own: float
    taken_on: float
    closed_repos: float
    reviewed_again: float
    not_matched: float


class Finders(Shape):
    generated_at: str
    mix: str
    from_: str | None = Field(alias="from")
    to: str
    missing: list[str]
    arms: list[FinderArm]
    spend: FinderSpend
    pairs: list[FinderPair]
    measures: dict[str, str]
    hunt: HuntTurns
    limits: list[str]


class AssignStep(Shape):
    comparison: str | None
    outcome: str
    agent: str | None = None
    model: str | None = None
    why: str


class LoopRoute(Shape):
    model: str | None  # None: no model may take the pack now, and why says so
    agent: str | None
    tier: str
    why: str
    comparison: str | None


class PackArm(Shape):
    pack_id: str
    repo: str | None
    severity: str | None
    status: str | None
    tier: str
    excluded: str | None
    comparison: str | None
    agent: str | None
    model: str | None
    steps: list[AssignStep]
    task_routing: bool  # on: agent, model and comparison are loop_route's
    deterministic: str
    loop_route: LoopRoute


# ── grants (the routes are in api_merge) ─────────────────────────────────────

class MergeGrant(Shape):
    action: str
    id: str
    at: str
    agent: str
    repos: list[str]
    tier_ceiling: Tier | None
    reason: str
    by: str
    recorded_by: str
    expires: str


class MergeGrants(Shape):
    grants: list[MergeGrant]
    max_days: int
    min_reason: int


class GrantRevoked(Shape):
    action: str
    id: str
    grant: str
    at: str
    reason: str
    by: str
    recorded_by: str


class TagGrant(Shape):
    action: str
    id: str
    at: str
    repo: str
    level: TagLevel
    reason: str
    by: str
    recorded_by: str
    expires: str


class TagDecision(Shape):
    would_tag: bool
    repo: str
    level: str
    tag: str | None
    sha: str | None
    grant: str | None
    codes: list[str]
    reasons: list[str]
    facts: dict[str, Any]
    not_checked: dict[str, str]
    text: str
    how: str


class TagGrantDecided(TagGrant):
    decide: TagDecision


class TagGrants(Shape):
    grants: list[TagGrantDecided]
    levels: list[TagLevel]
    max_days: int
    min_reason: int


class EarnedUnit(Shape):
    """One agent's merged PRs in one tier, by what they count for. ``needs`` is the clean run the next rank asks
    for; ``earlier`` PRs came before the last harm and no longer count; ``uncounted`` were never checked."""
    agent: str
    tier: Tier
    rank: str
    needs: int
    prs: int
    run: int
    pending: int
    unproven: int
    harms: int
    uncounted: int
    earlier: int


class TrustEarned(Shape):
    generated_at: str
    note: str
    mature_days: int
    unnamed_prs: int
    units: list[EarnedUnit]
