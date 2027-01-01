"""Agents: usage per agent (``auditor/agent_usage.py``) and agent tokens (``auditor/agent_tokens.py``). Only
``TokenIssued`` and ``TokenRotated`` hold a token; the list never does."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from auditor.api_models import Shape

Column = Literal["api_calls", "api_refused", "claims", "validate_runs", "validate_passed", "validate_failed", "resolved",
                 "unverified", "wontfix", "prs_opened", "prs_merged", "prs_merged_verified", "spend_usd"]
Scope = Literal["read", "work", "admin"]


class Span(Shape):
    since: str
    until: str


class Spans(Shape):
    month: Span
    week: Span = Field(alias="7d")


class UsageCells(Shape):
    api_calls: int | None
    api_refused: int | None
    claims: int | None
    validate_runs: int | None
    validate_passed: int | None
    validate_failed: int | None
    resolved: int | None
    unverified: int | None
    wontfix: int | None
    prs_opened: int | None
    prs_merged: int | None
    prs_merged_verified: int | None
    spend_usd: float | None


class UsageWindows(Shape):
    month: UsageCells
    week: UsageCells = Field(alias="7d")


class MachineUsage(Shape):
    label: str
    windows: UsageWindows


class CallerUsage(Shape):
    key: str
    kind: Literal["agent", "caller"]
    label: str
    windows: UsageWindows
    by_label: list[MachineUsage] | None = None  # agents only


class UnattributedSpend(Shape):
    month: float
    week: float = Field(alias="7d")


class AgentUsage(Shape):
    generated_at: str
    windows: Spans
    columns: list[Column]
    rows: list[CallerUsage]
    label_columns: list[Column]
    unattributed_pack_loop_usd: UnattributedSpend | None
    ledger_readable: bool
    sources: dict[str, str]
    caveats: list[str]


class AgentToken(Shape):
    """One token without anything that could be used: ``sha256`` is a prefix. An absent field has no value."""
    sha256: str
    tool: str
    model: str
    state: Literal["live", "rotating", "revoked", "expired"]
    last_used: str | None
    agent: str | None = None
    scope: str | None = None
    label: str | None = None
    note: str | None = None
    created: str | None = None
    expires: str | None = None
    revoked: str | None = None
    revoke_at: str | None = None
    revoke_pending: bool | None = None
    rotated_from: str | None = None
    rotated_to: str | None = None


class TokenFacets(Shape):
    model: list[str]
    scope: list[str]
    label: list[str]
    agent: list[str]


class IssueChoices(Shape):
    tools: list[str]
    models: list[str]
    scopes: list[Scope]
    max_scope_by_model: dict[str, str]
    rotate_grace_hours: float


class TokenReport(Shape):
    generated_at: str
    tokens: list[AgentToken]
    total: int
    facets: TokenFacets
    issue: IssueChoices
    store: str


class _Shown(Shape):
    """A new token, answered once: only issuing and rotating answer with this, never a list."""
    token: str = Field(description="the token itself, in this answer only: the store keeps its sha256")
    sha256: str
    agent: str
    scope: str
    label: str
    suite_var: str
    suite_line: str = Field(description="holds the token: in this answer only")
    suite_file: str
    shown_once: str


class TokenIssued(_Shown):
    """A new token, answered once, when it is issued. No list answers with this."""


class TokenRotated(_Shown):
    """A replacement token, answered once, when it is rotated. No list answers with this."""
    expires: str | None
    old_sha256: str
    old_revoked_at: str


class TokensRevoked(Shape):
    revoked: list[str]
    count: int
