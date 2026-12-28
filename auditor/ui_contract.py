"""The contract between the API and the web app: which routes the app may call, and the shape of each answer.

A route is in the contract when it is tagged ``ui`` (``auditor/routes``). ``document()`` is the OpenAPI document of
those routes alone, so a change to any other route never touches it; ``scripts/ui_contract.py`` writes it to
``web/openapi.json``, and the app's types are generated from that. ``mismatch()`` holds one real answer to the model
its route names: the tests run it on every answer a tagged route gives (``tests/conftest.py``).
"""
from __future__ import annotations

import json
from types import UnionType
from typing import Any, Union, get_args, get_origin

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute
from pydantic import TypeAdapter, ValidationError
from starlette.routing import Match

from auditor.api_models import Shape
from auditor.routes import UI_TAG


def ui_routes(app: FastAPI) -> list[APIRoute]:
    return [r for r in app.routes if isinstance(r, APIRoute) and UI_TAG in (r.tags or [])]


def document(app: FastAPI) -> dict[str, Any]:
    """The OpenAPI document of the app's routes, without the release version (a release would change it)."""
    return get_openapi(title="ai-code-auditor UI contract", version="1", routes=ui_routes(app))


def model_of(route: APIRoute) -> Any:
    """What a route documents for its 200: a model, a union of them, or None."""
    return (route.responses.get(200) or {}).get("model") or route.response_model


def refusal_problems(routes: list[APIRoute], passthrough: frozenset[type] = frozenset()) -> list[str]:
    """Why each route's 200 may let an extra key through, or [] when none does. The outer type must be a Shape or a
    union of Shapes (a container is not judged by its element), and each Shape must forbid extra keys unless it is
    in ``passthrough``."""
    problems: list[str] = []
    for r in routes:
        model = model_of(r)
        members = get_args(model) if get_origin(model) in (Union, UnionType) else (model,)
        for m in members:
            if get_origin(m) is not None or not (isinstance(m, type) and issubclass(m, Shape)):
                problems.append(f"{r.path}: {m!r} is not a Shape")
            elif m.model_config.get("extra") != "forbid" and m not in passthrough:
                problems.append(f"{r.path}: {m.__name__} accepts extra keys")
    return problems


def route_for(app: FastAPI, method: str, path: str) -> APIRoute | None:
    """The route that answers ``method path``: the first match, as Starlette picks it."""
    scope = {"type": "http", "method": method.upper(), "path": path, "headers": []}
    for r in app.routes:
        if r.matches(scope)[0] == Match.FULL:
            return r if isinstance(r, APIRoute) else None
    return None


def mismatch(route: APIRoute, body: Any) -> str:
    """What is wrong with ``body`` (parsed JSON) as ``route``'s 200, or "". Types are strict: "3" is not an int."""
    model = model_of(route)
    if model is None:
        return f"{route.path} names no response model"
    try:
        # JSON mode: an ISO string is a datetime, and "3" is still not an int. Strict Python mode
        # would require real datetime/UUID/Enum objects that parsed JSON never has.
        TypeAdapter(model).validate_json(json.dumps(body), strict=True)
    except ValidationError as exc:
        lines = [f"  {'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors(include_input=False)[:12]]
        return f"{route.path} doesn't match {getattr(model, '__name__', model)} ({exc.error_count()} differences):\n" + "\n".join(lines)
    return ""
