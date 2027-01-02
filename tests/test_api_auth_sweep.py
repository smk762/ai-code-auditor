"""Every route that changes state or starts work requires the API token (INVARIANTS.md).

Sweeps the app's routes, so a new endpoint without ``_require_mutating_auth`` fails here instead of
relying on someone writing a per-endpoint test."""

from __future__ import annotations

import pytest
from fastapi.routing import APIRoute
from starlette.routing import Mount, Route
from fastapi.testclient import TestClient

from auditor import api_app, api_core
from auditor.diff_auditor import git_ref_arg

# Routes that authenticate another way. Each needs its reason.
OWN_AUTH = {
    ("POST", "/audit/hooks/github"): "GitHub HMAC signature; refused outright when no webhook secret is set",
    ("POST", "/mcp"): "each write tool forwards the caller's token to its route's _require_mutating_auth "
                      "(test_mcp_server::test_a_write_tool_is_refused_without_the_token_and_works_with_it)",
    ("DELETE", "/mcp"): "a stateless MCP server holds no session to delete; tool calls arrive by POST",
}


def _calls(dependant) -> set:
    found = {dependant.call}
    for d in dependant.dependencies:
        found |= _calls(d)
    return found


_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


def _non_get_routes(routes=None):
    """Every route that takes more than GET, FastAPI's and plain Starlette ones (the /mcp endpoint) alike.

    ``methods is None`` is every method (a raw ASGI endpoint), not none. Mounted sub-apps are walked too."""
    if routes is None:
        routes = api_app.app.routes
    for r in routes:
        if isinstance(r, Mount):
            yield from _non_get_routes(r.routes)
            continue
        if isinstance(r, Route):  # APIRoute is one too
            methods = _MUTATING if r.methods is None else set(r.methods) - {"GET", "HEAD", "OPTIONS"}
            for m in sorted(methods):
                yield m, r


def _guarded(r: Route) -> bool:
    return isinstance(r, APIRoute) and api_core._require_mutating_auth in _calls(r.dependant)


def test_every_non_get_route_requires_the_token() -> None:
    missing = [f"{m} {r.path}" for m, r in _non_get_routes() if (m, r.path) not in OWN_AUTH and not _guarded(r)]
    assert missing == []


def test_a_route_that_lists_no_methods_is_still_swept() -> None:
    class _App:
        async def __call__(self, scope, receive, send):
            pass

    raw = Route("/raw", _App())
    mounted = Route("/inside", _App(), methods=["POST"])
    got = {(m, r.path) for m, r in _non_get_routes([raw, Mount("/sub", routes=[mounted])])}
    assert got == {("POST", "/raw"), ("PUT", "/raw"), ("PATCH", "/raw"), ("DELETE", "/raw"), ("POST", "/inside")}


def test_own_auth_exemptions_still_exist() -> None:
    present = {(m, r.path) for m, r in _non_get_routes()}
    assert set(OWN_AUTH) <= present


@pytest.mark.parametrize("path", ["/audit/validate", "/audit/diff", "/audit/git/diff"])
def test_previously_open_routes_refuse_without_the_token(path: str, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "tok")
    assert TestClient(api_app.app).post(path, json={"repo": "x", "compare_branch": "dev"}).status_code == 401


@pytest.mark.parametrize("ref", ["--output=/tmp/x", "-p", "dev main", "a..b", "", "x\n"])
def test_refs_that_could_become_git_options_are_refused(ref: str) -> None:
    with pytest.raises(RuntimeError):
        git_ref_arg(ref)


@pytest.mark.parametrize("ref", ["dev", "origin/dev", "feature/x-1", "HEAD~2", "a1b2c3d", "v1.2.0"])
def test_ordinary_refs_pass(ref: str) -> None:
    assert git_ref_arg(ref) == ref
