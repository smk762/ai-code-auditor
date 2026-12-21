"""The search box: quick jump (``auditor/ui_jump.py``) and the meaning-based hits rag-chat returns."""
from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict

from auditor.api_models import Shape


class JumpItem(Shape):
    kind: Literal["pack", "repo", "run", "wiki"]
    id: str
    title: str
    note: str
    url: str
    severity: str
    status: str


class Jump(Shape):
    q: str
    items: list[JumpItem]
    complete: list[str]
    did_you_mean: str
    errors: list[str]


class SearchHit(Shape):
    """rag-chat's hit, passed on: it may carry more than the app reads, or less. ``title`` and ``text`` each come in an
    untrusted-data block."""

    model_config = ConfigDict(extra="allow")
    title: str = ""
    url: str | None = None  # a page of the web app, for a person
    markdown_url: str | None = None  # a wiki hit's page as markdown in JSON, for an agent
    tags: list[str] = []
    text: str = ""


class SearchAnswer(Shape):
    model_config = ConfigDict(extra="allow")
    hits: list[SearchHit]
    note: str
