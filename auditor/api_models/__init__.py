"""The shapes of the JSON the web app reads, one module per area.

The app (``web/``) may call only routes tagged ``ui`` (``auditor/routes``), and each names its response model here.
``scripts/ui_contract.py`` writes those routes to ``web/openapi.json``, the app's TypeScript types are generated from
that file, and the tests check every JSON answer a tagged route gives against its model (``tests/conftest.py``).

A model documents what a route returns; it doesn't filter it. The routes answer with a ``JSONResponse``, so a field
missing here still reaches an agent that reads the route, and the mismatch fails a test instead.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class Shape(BaseModel):
    """A response model. Extra keys are refused, so a route that grows a field fails its test until the model (and
    the app's types) name it."""

    model_config = ConfigDict(extra="forbid")


class ForgeRef(Shape):
    """A pull request or an issue on GitHub. ``kind`` is "" when the reference didn't say which."""

    url: str
    label: str
    kind: Literal["PR", "issue", ""]


class Blocked(Shape):
    """Why a pack is left out of hand-offs: an agent reported that its fix waits on something elsewhere. ``recheck_at``
    is when a block that names no PR or issue ends, "" for one that ends when that closes."""

    agent: str
    at: str
    message: str
    owner_repo: str
    recheck_at: str
    unblocked_by: ForgeRef | None
    mentioned: list[ForgeRef]


def answers(model: Any) -> dict[int | str, dict[str, Any]]:
    """``responses=`` for a route whose 200 is ``model`` (a Shape, or a union of them)."""
    return {200: {"model": model}}
