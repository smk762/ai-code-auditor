"""Spend: the usage sections (``auditor/usage_dashboard.py``), the forecast (``auditor/spend_forecast.py``), cost
efficiency (``auditor/cost_efficiency.py``), usage per PR (``auditor/pr_usage.py``) and pack savings (``auditor/pack_savings.py``)."""
from __future__ import annotations

from typing import Literal

from auditor.api_models import Shape


class Counts(Shape):
    calls: int
    input_tokens: int
    output_tokens: int
    cost: float


# ── usage ────────────────────────────────────────────────────────────────────

class AccountBudget(Shape):
    cap: float | None
    spent: float
    left: float | None


class CreditReading(Shape):
    reading: float
    note: str
    spent_since: float
    read_at: str
    age_days: float


class RunOut(Shape):
    date: str
    days: int
    warn: bool


class Account(Shape):
    id: str
    label: str
    budget: AccountBudget
    burn_per_day: float
    resets: str
    credit: CreditReading | None
    credit_left: float | None
    run_out: RunOut | None


class BudgetMonth(Shape):
    start: str
    resets: str
    days_left: int
    spent: float
    other_profiles: float  # the part of ``spent`` other audit profiles made: in no lane, but in the same cap
    cap: float | None
    burn_per_day: float
    one_off: float
    projected: float


class LaneSpend(Shape):
    lane: str
    cost: float
    month_spent: float
    cap: float | None


class UsageSection(Shape):
    generated_at: str  # the server's local time, with no offset
    range: str
    range_start: str


class UsageBudget(UsageSection):
    month: BudgetMonth
    accounts: list[Account]
    lanes: list[LaneSpend]


class MonthDay(Shape):
    date: str
    actual: float | None
    projected: float | None


class UsageBurn(UsageSection):
    month: BudgetMonth
    cumulative: list[MonthDay]


class Process(Counts):
    name: str
    lane: str


class HourSpend(Shape):
    date: str
    hour: int
    cost: float
    calls: int
    lanes: dict[str, float]
    top_lane: str


class UsageLanes(UsageSection):
    range_totals: Counts
    lanes: list[LaneSpend]
    days: list[str]
    daily: dict[str, dict[str, float]]
    heatmap: dict[str, list[float]]
    processes: list[Process]
    top_hours: list[HourSpend]


class MonthSpan(Shape):
    start: str
    until: str


class ProviderModelMonths(Shape):
    model: str
    this: Counts
    last: Counts


class ProviderMonths(Shape):
    id: str
    label: str
    this: Counts
    last: Counts
    models: list[ProviderModelMonths]


class SpendByProvider(Shape):
    months: dict[str, MonthSpan]
    providers: list[ProviderMonths]
    totals: dict[str, Counts]


class ModelCounts(Counts):
    model: str


class ProviderPanel(Shape):
    id: str
    label: str
    key_env: str
    key_set: bool
    key_source: str
    own_key_env: str | None
    cap: float | None
    free_tier: bool
    month: Counts
    range: Counts
    today_calls: int
    last_used: str | None
    models: list[ModelCounts]
    lanes: dict[str, float]


class ModelSpend(Shape):
    model: str
    cost: float


class UsageModels(UsageSection):
    range_totals: Counts
    spend_by_provider: SpendByProvider
    providers: list[ProviderPanel]
    models: list[ModelSpend]


# ── Google's own figures (auditor/provider_usage.py) ─────────────────────────

class UsageSource(Shape):
    id: str
    label: str
    status: str  # ok | error | off | never
    detail: str
    tried_at: str | None
    ok_at: str | None


class BilledService(Shape):
    service: str
    projects: list[str]
    gross: float
    credits: float  # negative, as Google writes them
    net: float


class GoogleBill(Shape):
    month_start: str
    through: str | None
    services: list[BilledService]
    gross: float
    credits: float
    net: float
    ledger_gemini: float  # this auditor's own count of its Gemini calls over the same month


class BilledBalance(Shape):
    provider: str
    reading: float
    read_at: str
    net_since: float
    left: float
    through: str | None


class LiveRequests(Shape):
    service: str
    project: str
    credential: str
    day: float
    hour: float
    failed: float


class LiveTokens(Shape):
    model: str
    day: float
    hour: float


class LiveLimit(Shape):
    model: str
    project: str
    limit_name: str
    used: float | None
    limit: float | None
    refused: float


class LiveUsage(Shape):
    requests: list[LiveRequests]
    output_tokens: list[LiveTokens]
    limits: list[LiveLimit]


class AgentQuota(Shape):
    group: str
    window: str
    remaining_pct: float | None
    resets_at: str | None
    read_at: str
    stale: bool


class GoogleUsage(Shape):
    """A source that was never read is null or an empty list, never a zero."""

    generated_at: str
    sources: list[UsageSource]
    billing: GoogleBill | None
    balances: list[BilledBalance]
    live: LiveUsage | None
    quotas: list[AgentQuota]


# ── plan windows: burn rate against the reset (auditor/usage_windows.py) ─────

class WindowReading(Shape):
    used_pct: float | None  # as read; null when the provider didn't say
    resets_at: str | None
    read_at: str
    age_minutes: float
    source: Literal["collector", "person"]
    note: str


class WindowSoFar(Shape):
    """Used % per hour since the window began (its reset time minus its length), up to the reading."""

    pct_per_hour: float | None
    started_at: str
    elapsed_hours: float
    reason: str | None


class WindowRecent(Shape):
    """The rate between the first and last reading of the period, and what it was worked out from. ``pct_per_hour``
    is null, with ``reason``, below ``min_readings`` readings or ``min_span_hours`` between them."""

    pct_per_hour: float | None
    readings: int
    span_hours: float
    since: str
    until: str
    used_from_pct: float
    used_to_pct: float
    period_hours: float
    min_readings: int
    min_span_hours: float
    reason: str | None


class WindowCheck(Shape):
    """The same reading carried on at the ``so_far`` rate: a second forecast to hold the first against."""

    projected_used_pct: float
    runs_out_at: str | None
    verdict: Literal["spare", "on_track", "running_out"]
    agrees: bool  # it gives the same verdict as the recent rate


class WindowProjection(Shape):
    """The recent rate carried from the last reading to the reset."""

    basis: Literal["recent"]
    hours_to_reset: float  # from the reading
    projected_used_pct: float  # over 100: it runs out first
    spare_pct: float
    use_all_pct_per_hour: float  # the rate that would use all of it by the reset
    runs_out_at: str | None
    runs_out_hours_before_reset: float | None
    at_so_far_rate: WindowCheck | None  # null when that rate is unknown


class NoProjection(Shape):
    code: Literal["no_reading", "not_reported", "reset_since_reading", "stale", "no_reset_time", "too_few_readings",
                  "span_too_short", "spent"]
    text: str


class PlanWindow(Shape):
    """A figure that was never read, or that a reset has made meaningless, is null, never 0."""

    provider: str
    group: str
    window: str
    window_hours: float | None
    used_pct: float | None
    left_pct: float | None
    resets_at: str | None
    resets_in_hours: float | None
    window_left_pct: float | None  # the share of the window's length still to come
    stale: bool
    reading: WindowReading | None
    so_far: WindowSoFar | None
    recent: WindowRecent | None
    projection: WindowProjection | None
    no_projection: NoProjection | None
    verdict: Literal["spare", "on_track", "running_out", "spent"] | None
    summary: str


class WindowRules(Shape):
    min_readings: int
    min_span_share: float
    min_span_hours: float
    recent_hours: float
    spare_below_pct: float
    stale_after_minutes: dict[str, float]


class PlanWindows(Shape):
    generated_at: str
    rules: WindowRules
    windows: list[PlanWindow]


# ── the forecast ─────────────────────────────────────────────────────────────

class ForecastStage(Shape):
    lane: str
    stage: str
    expected_usd: float | None
    basis: str
    runs: int


class ForecastHit(Shape):
    cap: str
    key: str
    label: str
    left: float
    need: float
    before: float
    spent: float
    cap_usd: float | None


class ForecastRun(Shape):
    unit: str
    job: str
    at: str
    when: str
    timer_at: str
    warn: bool
    stages: list[ForecastStage]
    no_history: list[str]
    hits: list[ForecastHit]


class ForecastCap(Shape):
    key: str
    label: str
    cap: float | None
    spent: float
    left: float
    reset: str | None


class Forecast(Shape):
    generated_at: str
    warn_hours_before: float
    margin_pct: float
    runs: list[ForecastRun]
    problems: list[str]
    unmapped_lanes: list[str]
    unscheduled_lanes: dict[str, str]
    # left out when the timers snapshot or the ledger is missing
    month_by_lane: dict[str, float] | None = None
    caps: dict[str, ForecastCap] | None = None


# ── cost efficiency ──────────────────────────────────────────────────────────

Interval = list[float | None]  # [low, high]; a high of None has no upper bound


class Efficiency(Shape):
    action_type: str
    model: str | None
    tier: str | None
    n: int
    resolved: int
    correct_verdict: int
    nothing: int
    success_share: float | None
    success_interval: Interval | None
    resolved_share: float | None
    priced: int
    priced_share: float | None
    usd: float | None
    mean_usd: float | None
    usd_per_success: float | None
    usd_per_success_interval: Interval | None
    tokens_in: float | None
    tokens_out: float | None
    tokens_per_success: int | None
    usd_estimate: float | None
    estimated: int
    estimate_per_success: float | None


class AgentEfficiency(Efficiency):
    agent: str | None


class SizeEfficiency(Efficiency):
    """Tiers pooled (``tier`` is None): one row per action type, model and the PR's size band."""

    size_band: str


class SizeTier(Shape):
    action_type: str
    tier: str | None
    n: int
    with_pr: int
    sized: int
    bands: dict[str, int]
    median_added: float | None
    p90_added: int | None


class WasteCause(Shape):
    cause: str
    sessions: int
    units: int
    usd: float | None
    priced: int
    usd_estimate: float | None
    estimated: int


class RepeatOffender(Shape):
    rule: str
    repo: str | None
    sessions: int
    units: int
    wontfix: int
    resolved: int
    nothing: int
    usd: float | None
    usd_estimate: float | None
    packs: int
    packs_wontfix: int
    excluded_now: bool


class RuleOutcome(Shape):
    rule: str
    closed: int
    wontfix: int
    resolved: int
    open: int
    wontfix_share: float
    wontfix_interval: Interval | None


class PreflightSkip(Shape):
    reason: str
    skipped: int


class Waste(Shape):
    by_cause: list[WasteCause]
    session_usd: float
    wasted_usd: float
    wasted_share: float | None
    sessions: int
    wasted_sessions: int
    repeat_offenders: list[RepeatOffender]
    rule_outcomes: list[RuleOutcome]
    preflight_skips: list[PreflightSkip]


class CellSide(Shape):
    n: int
    successes: int
    success_share: float | None
    resolved: int
    resolved_share: float | None
    priced: int
    usd_per_success: float | None
    usd_per_success_interval: Interval | None


class CheaperModel(Shape):
    action_type: str
    tier: str
    cheaper: str
    dearer: str
    design: str
    cheaper_side: CellSide
    dearer_side: CellSide
    n_needed: int
    success_diff_interval: Interval | None
    resolved_diff_interval: Interval | None
    verdict_success: str
    verdict_resolved: str
    verdict: str
    price_ratio: float


class LaneWithoutOutcome(Shape):
    action_type: str
    lanes: list[str]
    calls: int
    usd: float
    by_model: dict[str, float]
    measure: str
    could_serve: str


class UnpricedModel(Shape):
    model: str
    agents: list[str]
    items: int
    kinds: list[str]


class AgentWeek(Shape):
    agent: str
    week: str
    usd: float
    plan_sessions: int
    plan_estimate_usd: float
    units: int
    units_estimated: int
    interactive_estimate_usd: float
    interactive_low: float
    interactive_high: float
    interactive_interval_partial: bool


class Comparable(Shape):
    model: str | None
    tier: str | None
    bucket: str | None
    n: int
    mean_usd: float
    interval: Interval | None
    usable: bool


class Estimates(Shape):
    by_agent_week: list[AgentWeek]
    comparables: list[Comparable]
    min_n: int
    units: int
    units_estimated: int


class CorrectedSession(Shape):
    session_id: str | None
    pack_id: str | None
    at: str
    ledger_usd: float
    run_log_usd: float


class CostBasis(Shape):
    corrected_sessions: int
    ledger_usd: float
    run_log_usd: float
    ledger_low_by: float | None
    sessions: list[CorrectedSession]
    rule: str


class CostMethod(Shape):
    intervals: str
    verdict: str
    estimate: str
    estimate_weakness: str


class CostReport(Shape):
    generated_at: str
    window_days: int
    since: str
    until: str
    definitions: dict[str, str]
    buckets: list[str]
    efficiency: list[Efficiency]
    efficiency_by_agent: list[AgentEfficiency]
    # a report stored before the size bands has none of these until its next refresh
    size_bands: list[str] = []
    efficiency_by_size: list[SizeEfficiency] = []
    size_by_tier: list[SizeTier] = []
    waste: Waste
    cheaper_model: list[CheaperModel]
    lanes_without_outcome: list[LaneWithoutOutcome]
    unpriced_models: list[UnpricedModel]
    estimates: Estimates
    cost_basis: CostBasis
    method: CostMethod
    ledger_readable: bool
    unmapped: dict[str, int]


# ── usage per PR (auditor/pr_usage.py) ───────────────────────────────────────

class PrTokens(Shape):
    input: int
    output: int
    cache_write: int
    cache_read: int


class PrSpend(Shape):
    """``usd`` was billed; ``est_usd`` is an estimate at list prices and no bill. Never add them."""
    tokens: PrTokens
    usd: float
    est_usd: float


class PrSpendSessions(PrSpend):
    sessions: int


class PrMatched(PrSpendSessions):
    shared_sessions: int


class PrSpendState(PrSpend):
    state: Literal["merged", "open", "closed", "unknown"]
    prs: int
    shared_usd: float
    shared_est_usd: float


class PrMean(PrSpend):
    prs: int


class PrUnmatchedReason(PrSpend):
    reason: Literal["no_pr", "only_linked", "made_elsewhere", "not_logged", "server_job"]
    source: Literal["interactive", "loop", "other"]
    why: str
    sessions: int | None


class PrUnmatched(PrSpendSessions):
    reasons: list[PrUnmatchedReason]


class PrUsage(PrSpend):
    url: str
    state: Literal["merged", "open", "closed", "unknown"]
    base: str | None
    created_at: str | None
    merged_at: str | None
    shared_usd: float
    shared_est_usd: float
    sessions: int
    shared_sessions: int
    sources: dict[Literal["interactive", "loop"], PrSpend]


class PrOutside(PrSpend):
    """The PRs of every repo the auditor doesn't cover, in one line and never named."""
    label: str
    prs: int
    shared_usd: float
    shared_est_usd: float


class PrFactsProblem(Shape):
    repo: str | None  # None: repos the auditor doesn't cover
    problem: str
    count: int


class PrUsageRecords(Shape):
    interactive: Literal["read", "missing", "unreadable"]
    ledger: Literal["read", "unreadable"]
    interactive_from: str | None
    in_both_records: int
    credits_refused: int
    unpriced_models: list[str]
    facts_at: str | None
    facts_problems: list[PrFactsProblem]


class PrUsageReport(Shape):
    generated_at: str
    since: str
    until: str
    rule: str
    records: PrUsageRecords
    total: PrSpendSessions
    matched: PrMatched
    by_state: list[PrSpendState]
    per_merged_pr: PrMean | None
    unmatched: PrUnmatched
    merged_in_window: int
    merged_without_usage: int
    outside: PrOutside
    prs_total: int
    prs: list[PrUsage]


# ── pack savings ─────────────────────────────────────────────────────────────

class SavingsTotals(Shape):
    repos: int
    bundle_tokens: int
    targeted_tokens: int
    source_tokens: int
    orientation_tokens: int
    median_saving_vs_targeted: float | None
    session_saving: float | None
    saving_vs_source: float | None


class SavingsSummary(SavingsTotals):
    repos_with_broken_imports: list[str]


class PackStats(Shape):
    """With no pack that cites a readable file, only ``packs`` (0) is there."""

    packs: int
    median_brief_tokens: int | None = None
    median_compact_tokens: int | None = None
    median_cited_file_tokens: int | None = None
    median_file_to_brief: float | None = None
    p25_file_to_brief: float | None = None
    p75_file_to_brief: float | None = None


class RepoSavings(Shape):
    repo: str
    bundle_tokens: int
    targeted_tokens: int
    source_tokens: int
    orientation_tokens: int
    broken_imports: list[str]
    specialists_in_bundle: int
    specialist_candidates: int
    saving_vs_targeted: float | None
    saving_vs_source: float | None


class SavingsReport(Shape):
    generated_at: str
    method: str
    token_budget: int
    packs_updated_at: str | None
    pack_count: int | None
    summary: SavingsSummary
    per_pack: PackStats
    repos: list[RepoSavings]


class SavingsPoint(SavingsTotals):
    generated_at: str
    packs_updated_at: str | None
    pack_count: int | None
    median_file_to_brief: float | None


class SavingsHistory(Shape):
    history: list[SavingsPoint]
