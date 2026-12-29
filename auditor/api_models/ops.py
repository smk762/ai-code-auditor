"""Operations: the night summary (``auditor/ui_night.py``), the pack loop's session errors
(``auditor/provider_errors.py``), the host's timers (``auditor/timers.py``) and the standing agents
(``auditor/standing_agents.py``)."""
from __future__ import annotations

from typing import Any, Literal

from auditor.api_models import Shape

# ── night ────────────────────────────────────────────────────────────────────


class CodeReview(Shape):
    intensity: str
    status: str
    findings_count: int
    fix_rounds: int | None = None


class DraftPr(Shape):
    url: str
    title: str
    severity: str
    repo: str
    action: str
    autonomy: str | None = None
    code_review: CodeReview | None = None


class AutonomyHeld(Shape):
    repo: str
    title: str
    scope: str
    reason: str


class UnverifiedHeld(Shape):
    repo: str
    title: str
    reason: str


class SessionSpend(Shape):
    usd: float
    calls: int
    input_tokens: int
    output_tokens: int


class NightRow(Shape):
    run_id: str
    started_at: str | None
    missions_total: int
    mission_counts: dict[str, int]
    findings_reported: int
    confirmed: int | None
    dismissed: int | None
    manual_review: int | None
    draft_prs: list[DraftPr]
    autonomy_held: list[AutonomyHeld]
    unverified_held: list[UnverifiedHeld]
    decisions_needed: int
    scanner_errors: list[str]
    scanner_repeated: list[str]
    ended_reason: str | None
    headline: str | None
    spend: SessionSpend | None


class MissionFinding(Shape):
    """What the worker wrote. The fields the page doesn't show keep whatever JSON the model gave them."""

    id: Any
    title: str | None
    severity: str | None
    category: Any
    missing_evidence: Any
    evidence: Any
    recommendation: str | None


class Mission(Shape):
    id: str
    repo: str
    mission: str
    title: str
    status: str
    summary: str
    escalate_reason: str
    findings: list[MissionFinding]


class Problem(Shape):
    """One thing to look at. Which of the optional fields are there depends on ``kind``."""

    kind: Literal["mission", "scanner", "decision", "mirror_sync"]
    text: str
    missions: list[str] | None = None  # mission
    repeated: list[str] | None = None  # scanner
    repo: str | None = None  # decision, mirror_sync
    id: str | None = None  # decision
    severity: str | None = None  # mirror_sync, as are the rest
    cause: str | None = None
    packs_skipped: int | None = None
    action: str | None = None


class MirrorSkip(Shape):
    repo: str
    cause: str
    packs_skipped: int
    action: str


class NightPackLoop(Shape):
    started_at: str
    runs: int
    rows: list[MirrorSkip]


class RestWindow(Shape):
    start: str
    end: str
    timezone: str


class TopFinding(Shape):
    severity: str
    title: str
    repo: str
    pr_url: str | None = None


class NightSession(NightRow):
    missions: list[Mission]
    problems: list[Problem]
    pack_loop: NightPackLoop | None
    window: RestWindow | None
    repos: list[str]
    scanner_counts: dict[str, int]
    top_findings: list[TopFinding]
    briefing_md: str
    mithrandir_generated_at: str | None


class Night(Shape):
    session: NightSession | None
    history: list[NightRow]


class ProviderSessions(Shape):
    id: str
    label: str
    sessions: int
    errors: int
    at_limit: int


class ErrorSignature(Shape):
    provider: str
    label: str
    models: list[str]
    text: str
    started: bool
    sessions: int
    nights: int
    first_seen: str
    last_seen: str
    new: bool


class ProviderErrors(Shape):
    days: int
    latest: str | None
    providers: list[ProviderSessions]
    signatures: list[ErrorSignature]
    total: int


class NightClassRow(Shape):
    class_id: str
    pack_id: str
    status: str
    guard_type: str
    reference_helper: str | None
    repos_covered: int
    repos_affected: int
    remaining: list[str]
    done: bool
    open_baseline: int
    new_last_week: int


class NightSharedHelperRow(Shape):
    rule: str
    since: str
    done: int
    repos: int
    copies: int
    exempt: int
    not_reached: list[str]


class NightClassCoverage(Shape):
    days: int
    classes: list[NightClassRow]
    shared_helpers: list[NightSharedHelperRow]


# ── timers ───────────────────────────────────────────────────────────────────

class TimerRun(Shape):
    started_at: str
    ended_at: str
    result: str
    cpu: str
    detail: str | None = None  # a failed run's
    duration_s: int | None = None  # a finished run's


class TimerStats(Shape):
    """A job's own line of results; empty for a job that writes none."""

    summary: str | None = None
    link: str | None = None
    at: str | None = None


class TimerUnit(Shape):
    unit: str
    description: str
    health: Literal["ok", "running", "warn", "fail", "paused"]
    paused: str
    state: str
    result: str
    exit_status: str
    last_start: str
    last_exit: str
    schedule: str
    started_by: str
    started_when: str
    enabled: bool
    last_trigger: str
    next_run: str
    runs: list[TimerRun]
    counts: dict[str, int]
    median_s: int | None
    stats: TimerStats


class Timers(Shape):
    generated_at: str
    run_days: int
    units: list[TimerUnit]


# ── alerts ───────────────────────────────────────────────────────────────────


class Alert(Shape):
    name: str  # the watchdog check's
    kind: Literal["watchdog", "service", "job", "check"]
    level: Literal["critical", "warn"]
    text: str
    next_step: str
    commands: list[str]  # what next_step has you run on the host, each one pasteable
    affects: list[str]
    since: str


class Alerts(Shape):
    """What the hourly watchdog last found down or failing. ``ran_at`` is null before its first run."""

    ran_at: str | None
    alerts: list[Alert]


# ── standing agents ──────────────────────────────────────────────────────────

StandingStatus = Literal["waiting", "ok", "overdue", "failing", "expired", "stopped", "ended"]


class StandingRun(Shape):
    at: str
    outcome: Literal["quiet", "messaged", "failed", "done"]
    note: str
    cost_usd: float


class StandingAgent(Shape):
    id: str
    responsibility: str
    when: str
    until: str
    status: StandingStatus
    why: str
    last_run: str
    spent_usd: float
    spend_cap_usd: float
    runs: list[StandingRun]  # oldest first


class StandingAgents(Shape):
    agents: list[StandingAgent]


class StandingHandoff(Shape):
    id: str
    status: StandingStatus
    why: str
    url: str
    prompt: str
    instruction: str
