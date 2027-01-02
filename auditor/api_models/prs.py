"""PRs an agent registered opening (#1022). The list is what the pull requests page shows; the hand-off is the line it copies.
Who reviewed or corrected a PR (#713, ``auditor/review_records.py``).
And the sessions that tried to unblock agent PRs (``auditor/pr_fixes.py``)."""
from __future__ import annotations

from typing import Literal

from auditor.api_models import Shape


class OpenedPr(Shape):
    at: str
    agent: str
    repo: str
    pr: int
    head: str
    pack_backed: bool


class OpenedPrs(Shape):
    records: list[OpenedPr]
    total: int
    attempts: int


class OpenedHandoff(Shape):
    repo: str
    pr: int
    prompt: str
    url: str
    instruction: str


class PrAuditFinding(Shape):
    id: str
    severity: str
    file: str
    line: int
    source: str
    title: str
    description: str
    recommendation: str
    answer: str
    reason: str


class PrAuditHandoff(OpenedHandoff):
    """One PR's pre-merge audit (#617, ``auditor/pr_audit.py``), as its author's session reads it."""
    state: Literal["control", "small", "running", "done", "failed", "unknown"]
    head: str
    findings: list[PrAuditFinding]


class PrAuditArm(Shape):
    arm: Literal["audited", "control"]
    dealt: int
    merged: int
    lines: int
    findings: int
    per_1000_lines: float | None


class PrAuditTotals(Shape):
    done: int
    failed: int
    findings: int
    fixed: int
    dismissed: int
    unanswered: int
    usd: float


class PrAuditTrial(Shape):
    enabled: bool
    share_pct: float
    min_added_lines: int
    since: str | None
    arms: list[PrAuditArm]
    change: float | None
    change_low: float | None
    change_high: float | None
    audits: PrAuditTotals


class ReviewRecord(Shape):
    at: str
    repo: str
    pr: int
    head: str
    fix_head: str
    reviewer: str
    author: str
    same_agent: bool
    level: str
    source: str
    outcome: Literal["corrected", "marked", "reviewed"]
    marked: bool | None
    findings: int | None
    fixed: int | None


class ReviewRecords(Shape):
    records: list[ReviewRecord]
    total: int


FixOutcome = Literal["cleared", "still_blocked", "handed_over", "failed", "closed", "waiting", "unknown"]


class FixTally(Shape):
    sessions: int
    prs: int
    cleared: int
    still_blocked: int
    handed_over: int
    failed: int
    closed: int
    waiting: int
    unknown: int
    judged: int
    cleared_rate: float | None
    usd: float
    usd_per_cleared: float | None


class AgentFixes(FixTally):
    agent: str
    blocked_hours_median: float | None


class BlockedStretches(Shape):
    cleared: int
    open: int
    cleared_without_session: int
    hours_median: float | None


class PrFix(Shape):
    url: str
    repo: str
    number: int
    was: str
    kind: Literal["fix", "review"]
    agent: str
    author: str
    started_at: str
    minutes: float
    usd: float
    billing: str
    outcome: FixOutcome
    cleared_at: str | None
    blocked_hours: float | None
    pr_state: str
    result: str
    session_id: str
    bot: str


class WaitingPr(Shape):
    url: str
    why: str


class BotPass(Shape):
    started_at: str
    looked_at: int
    stopped: str
    held: int
    merged: list[str]
    closable: list[str]
    waiting: list[WaitingPr]


class CleanupBot(Shape):
    bot: str
    works: Literal["conflict", "red", "review", "green", "issues"]
    enabled: bool
    status: str
    why: str
    requested_by: str
    last_pass: BotPass | None


class CleanupStatus(Shape):
    bots: list[CleanupBot]


class PrFixes(Shape):
    generated_at: str
    days: int
    totals: FixTally
    blocked: BlockedStretches
    agents: list[AgentFixes]
    bots: list[CleanupBot]
    fixes: list[PrFix]
    total: int
    limit: int
    offset: int


MissingKey = Literal["conflict", "ci", "review", "evidence", "changes", "waits", "draft", "working", "unknown"]
CiNow = Literal["green", "red", "pending", "none"]


class HeldFor(Shape):
    label: str
    what: str


class ApprovalReview(Shape):
    state: Literal["passed", "not_needed", "missing", "not_recorded"]
    note: str
    reviewer: str
    outcome: Literal["", "corrected", "marked", "reviewed"]
    findings: int | None
    fixed: int | None
    same_agent: bool


class ReadyPr(Shape):
    repo: str
    number: int
    title: str
    url: str
    head: str
    days: int
    additions: int
    deletions: int
    files: int
    author: str
    draft: bool
    ci: CiNow
    held_for: list[HeldFor]
    review: ApprovalReview
    how: Literal["label", "github"]
    why: str
    steps: list[str]


class UnfinishedPr(Shape):
    repo: str
    number: int
    title: str
    url: str
    days: int
    author: str
    ci: CiNow
    missing: list[MissingKey]
    why: str


class MissingCount(Shape):
    key: MissingKey
    what: str
    count: int
    only: int


class UnreadRepo(Shape):
    repo: str
    why: str


class SortCounts(Shape):
    agent: int
    ready: int
    person: int
    moving: int
    other: int


class Approvals(Shape):
    """``auditor/approval_list.py``: what only the owner's word holds up, and what the other held PRs miss."""
    ready: list[ReadyPr]
    held: list[UnfinishedPr]
    unheld: list[UnfinishedPr]
    unread: list[UnreadRepo]
    missing: list[MissingCount]
    groups: SortCounts
    notes: list[str]
