"""An agent hand-off (``auditor/work.py: handoff, handoff_many``): the text a page copies and an agent fetches."""
from __future__ import annotations

from auditor.api_models import Shape


class Skipped(Shape):
    id: str
    why: str


class HandoffPart(Shape):
    repo: str
    ids: list[str]
    skipped: list[Skipped]
    prompt: str
    url: str
    instruction: str


class HandoffMany(HandoffPart):
    repos: list[str]
    parts: list[HandoffPart]
