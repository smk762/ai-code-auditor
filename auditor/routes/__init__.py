"""The read routes behind the web app, one router per area, included by ``auditor/audit_api.py``.

Every route here is tagged ``ui`` and names a response model (``auditor/api_models``): together they are the contract
``web/openapi.json`` records. The agent API, the write routes and their auth, and the MCP mount stay in ``audit_api``;
one of those the app also calls is tagged there, with its model.
"""
from __future__ import annotations

from fastapi import Request

UI_TAG = "ui"


def output_dir(request: Request) -> str:
    """The reports directory, for ``Depends``. The app resolves it (``audit_api._output_dir``), so every route reads
    one place and the routers don't import the module that includes them."""
    return request.app.state.output_dir()


def person(request: Request) -> bool:
    """Whether the request carries a person's credential, for ``Depends`` on a route that answers everyone but tells a
    person more. It never refuses: no credential, an agent's or a bad one is False (``audit_api._is_person``)."""
    return request.app.state.is_person(request)
