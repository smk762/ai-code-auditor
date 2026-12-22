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
