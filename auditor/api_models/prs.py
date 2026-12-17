"""PRs an agent registered opening (#1022). The list is what the pull requests page shows; the hand-off is the line it copies."""
from __future__ import annotations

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
