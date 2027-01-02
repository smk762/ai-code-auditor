"""Work: the pack queue, its history (``auditor/work.py``), the clear-packs loop and the nightly pack loop."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from auditor.agent_pack import PackStatus
from auditor.api_models import Blocked, Shape
from auditor.api_models.runs import Severity

Group = Literal["todo", "in_flight", "unverified", "resolved", "wontfix", "duplicate", "obsolete"]


class RepoWork(Shape):
    repo: str
    todo: int
    in_flight: int
    unverified: int


class WorkRow(Shape):
    id: str
    title: str
    kind: str
    kind_label: str
    severity: Severity
    score: float | None
    status: PackStatus
    group: Group
    status_updated_at: str | None
    path: str
    line: int
    draft_pr_url: str
    finding_class: str
    class_parent: str
    class_exception: bool
    repo: str
    detected_at: str | None
    blocked: Blocked | None


class WorkQueue(Shape):
    repos: list[RepoWork]
    repo: str
    rows: list[WorkRow]
    total: int
    limit: int
    offset: int
    counts: dict[Group, int]
    kinds: dict[str, int]
    classes: list[str]
    open: int
    blocked: int
    next_up: list[str]
    next_up_repos: dict[str, str]
    handoff_max: int


class WorkPack(Shape):
    pack: WorkRow
    brief_html: str


class WeekClosed(Shape):
    week: str
    resolved: int
    wontfix: int
    obsolete: int


class NightOpen(Shape):
    date: str
    todo: int
    in_flight: int
    unverified: int


class WorkHistory(Shape):
    repos: list[RepoWork]
    repo: str
    trend_at: str | None
    closed: list[WeekClosed]
    backlog: list[NightOpen]


class ClearPacks(Shape):
    repo: str
    severity: str
    count: int | None
    prompt: str
    url: str
    slash: str
    instruction: str


TaskKind = Literal["urgent", "file", "person", "decide"]


class TriageRepo(Shape):
    repo: str
    urgent: int
    file: int
    person: int
    decide: int


class TriageTask(Shape):
    """path, title and asked come in untrusted-data blocks (``untrusted.fields``): agents read this route too."""
    kind: TaskKind
    repo: str
    path: str
    title: str
    why: str
    severity: str
    by_severity: dict[str, int]
    packs: int
    ids: list[str]
    reported: list[str]  # a decide task: the feedback categories agents refused its pack with
    asked: str  # a decide task: the latest refusal's message ("" for the others)
    seen_at: str  # when its packs were last reported, the longest ago of them ("" when unknown)
    expires_at: str  # when pack GC may close the first of them for age ("" when none can expire now)
    decide_url: str  # a decide task: the page a person answers it on ("" for the others)
    url: str


class Triage(Shape):
    repo: str
    kind: str
    tasks: list[TriageTask]
    total: int
    limit: int
    offset: int
    counts: dict[TaskKind, int]
    min_file_packs: int
    repos: list[TriageRepo]


class PrLease(Shape):
    agent: str
    at: str
    until: str


class UnblockItem(Shape):
    url: str
    repo: str
    number: int
    state: Literal["red", "conflict", "test_missing", "review"]
    branch: str
    author: str
    source: Literal["pack_loop", "registered"]
    model: str
    take: str
    why: str
    lease: PrLease | None
    steps: list[str]
    blocks_count: int = 0
    blocks_prs: list[str] = Field(default_factory=list)


class Unblock(Shape):
    agent: str
    mine: bool
    items: list[UnblockItem]
    others: int
    prompt: str
    url: str
    instruction: str


class ClearFirstPr(Shape):
    number: int
    url: str
    days: int
    need: Literal["red", "conflict", "test_missing", "review", "merge"]
    what: str
    author: str
    yours: bool


class ClearFirst(Shape):
    """A repo's open PRs agents can finish, against the cap on them (``auditor/pr_cap.py``)."""
    repo: str
    capped: bool
    over: bool
    code: Literal["under", "over", "unknown", "none_workable", "person"]
    count: int | None
    limit: int
    why: str
    prs: list[ClearFirstPr]
    more: int
    prompt: str
    instruction: str


class LoopSkip(Shape):
    id: str | None
    repo: str | None
    why: str


class LoopOutcome(Shape):
    id: str | None
    repo: str | None
    severity: str | None
    title: str | None
    model: str
    tier: str
    billing: str
    status_after: str
    cost_usd: float
    minutes: float
    pr_url: str
    result: str
    breaches: list[str]


class LoopCi(Shape):
    url: str | None
    state: str | None
    action: str | None
    cost_usd: float


class LoopHeldBack(Shape):
    repo: str
    why: str
    packs: int


class LoopUncounted(Shape):
    repo: str
    why: str


class LoopRun(Shape):
    started_at: str | None
    stopped: str
    spent: float
    eligible: int
    preflight: list[LoopSkip]
    outcomes: list[LoopOutcome]
    ci: list[LoopCi]
    held_back: list[LoopHeldBack]
    cap_unknown: list[LoopUncounted]


class LoopTally(Shape):
    sessions: int
    spent: float
    resolved: int
    prs: int


class LoopBilling(LoopTally):
    attempts: int
    limited: int
    errors: int
    mean_min: float | None


class LoopDay(LoopTally):
    date: str
    preflight_skipped: int
    by_model: dict[str, LoopTally]
    by_billing: dict[str, LoopBilling]


class PackLoop(Shape):
    last: LoopRun | None
    days: list[LoopDay]
