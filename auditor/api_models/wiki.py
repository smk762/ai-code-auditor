"""The wiki: home, one rendered page, search, and the actions on a repo's wiki (``auditor/ui_wiki.py``)."""
from __future__ import annotations

from typing import Any, Literal

from auditor.api_models import Shape


class WikiPageRef(Shape):
    slug: str
    title: str
    stale: bool


class WikiRepo(Shape):
    repo: str
    built_at: str | None
    source_sha: str | None
    branch: str | None
    pages: list[WikiPageRef]
    citations: int
    dropped_claims: int
    github_url: str | None
    behind: bool | None
    commits: int | None
    tip_sha: str | None


class WikiMissing(Shape):
    repo: str
    reason: str


class WikiHome(Shape):
    repos: list[WikiRepo]
    missing: list[WikiMissing]
    updated_at: str | None


class DroppedClaim(Shape):
    claim: str
    reason: str


class WikiPageView(Shape):
    repo: str
    slug: str
    title: str
    html: str
    pages: list[WikiPageRef]
    source_sha: str | None
    github_url: str | None
    generated_at: str | None
    from_data: bool
    model: str | None
    citations: int
    named: int
    dropped: list[DroppedClaim]
    behind: bool | None
    commits: int | None
    tip_sha: str | None


class WikiHit(Shape):
    title: str
    text: str
    url: str
    repo: str
    score: float | None


class WikiSearch(Shape):
    query: str
    hits: list[WikiHit]


class LastRegenerate(Shape):
    finished_at: str
    pages_written: list[str]
    not_rebuilt: list[str]  # why pages were left as they are, a phrase each; empty: nothing was stale
    cost_usd: float


class WikiRefresh(Shape):
    running: bool
    paused: str | None
    last: LastRegenerate | None


class RegenerateStarted(Shape):
    repo: str
    force: bool
    status: str


class AskRefused(Shape):
    """No answer: ``error`` says why."""

    status: Literal["refused"]
    repo: str
    question: str
    answer_md: str
    model: str
    cost_usd: float
    error: str
    source_sha: str | None
    answer_html: str


class AskAnswer(Shape):
    status: Literal["answered"]
    repo: str
    question: str
    answer_md: str
    dropped_claims: list[dict[str, Any]]
    citations: dict[str, Any]
    model: str
    cost_usd: float
    truncated: bool
    source_sha: str | None
    answer_html: str


class ReportedBug(Shape):
    id: str
    status: str
    created: bool
    url: str
