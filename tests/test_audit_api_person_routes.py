"""A person's decisions on the API (``audit_api.PERSON_ROUTES``): grants, harm labels, issuing, revoking and
rotating agent tokens, a timeout circuit clear, a credit reading, an extraction decision and the answer to a refused
pack refuse every agent token, admin scope included, and still take a person's credential (the shared token the UI pages send)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from auditor import agent_tokens, audit_api

SHARED = "shared-" + "p" * 25
BAD_BODY = {"not": "a valid body"}  # past auth, the body is checked: a person gets 422 here, never 401 or 403


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def _url(route: str) -> str:
    return (route.replace("{sha_prefix}", "abcdef123456").replace("{candidate_id}", "ext-none")
            .replace("{grant_id}", "mg-none").replace("{pack_id}", "pack-none"))


def _person_gated(route: APIRoute) -> bool:
    calls, todo = set(), list(route.dependant.dependencies)
    while todo:
        d = todo.pop()
        calls.add(d.call)
        todo += d.dependencies
    return bool(calls & {audit_api._require_person_auth, audit_api._require_person})


def test_every_person_route_is_gated_and_every_gated_route_is_listed() -> None:
    gated = {(m, r.path) for r in audit_api.app.routes if isinstance(r, APIRoute) and _person_gated(r)
             for m in r.methods}
    assert audit_api.PERSON_ROUTES
    assert gated
    assert gated == set(audit_api.PERSON_ROUTES)


def test_the_gating_guard_fails_when_both_sets_are_empty(monkeypatch) -> None:
    # Nothing gated and nothing listed: the equality alone would pass, so the guard must refuse it.
    monkeypatch.setattr(audit_api, "PERSON_ROUTES", frozenset())
    monkeypatch.setattr(sys.modules[__name__], "_person_gated", lambda route: False)
    with pytest.raises(AssertionError):
        test_every_person_route_is_gated_and_every_gated_route_is_listed()


@pytest.mark.parametrize("method, route", sorted(audit_api.PERSON_ROUTES))
def test_an_admin_agent_token_is_refused_and_a_person_is_not(api: TestClient, set_limits, method: str,
                                                              route: str) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})  # an unlisted model gets no admin token
    admin = agent_tokens.add("claude-code:claude-opus-5.5", "admin")
    body = None if method == "DELETE" else BAD_BODY
    r = api.request(method, _url(route), json=body, headers={"X-API-Token": admin})
    assert r.status_code == 403, (route, r.text)
    assert "only a person" in r.text or "a person's" in r.text
    assert r.headers.get("x-person-only") == "1", route  # the web app asks for a person's token on it
    r = api.request(method, _url(route), json=body, headers={"X-API-Token": SHARED})
    assert r.status_code not in (401, 403) and r.status_code < 500, (route, r.text)


@pytest.mark.parametrize("scope", ["work", "read"])
@pytest.mark.parametrize("method, route", sorted(audit_api.PERSON_ROUTES))
def test_a_lesser_agent_token_is_told_to_ask_for_a_person_too(api: TestClient, method: str, route: str,
                                                              scope: str) -> None:
    token = agent_tokens.add("claude-code:claude-opus-5.5", scope)  # refused by scope, before the person gate
    body = None if method == "DELETE" else BAD_BODY
    r = api.request(method, _url(route), json=body, headers={"X-API-Token": token})
    assert r.status_code == 403, (route, r.text)
    assert r.headers.get("x-person-only") == "1", route


def test_a_work_tokens_refused_override_asks_for_a_person(api: TestClient) -> None:
    work = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    r = api.post("/audit/packs/p-none/status", json={"status": "resolved", "override_reason": "x" * 30},
                 headers={"X-API-Token": work})
    assert r.status_code == 403, r.text
    assert r.headers.get("x-person-only") == "1"


def test_an_admin_agent_token_can_still_read_the_token_list(api: TestClient, set_limits) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})  # an unlisted model gets no admin token
    admin = agent_tokens.add("claude-code:claude-opus-5.5", "admin")
    assert api.get("/audit/agents/tokens.json", headers={"X-API-Token": admin}).status_code == 200


ADMIN_FORBIDDEN = ("a grant", "a harm label", "issuing, revoking or rotating a token", "a credit reading",
                   "a timeout circuit clear", "an extraction decision", "the answer to a refused pack")


def _admin_scope_says_never(text: str) -> None:
    # The forbidden actions must sit in the clause after "never", which ends the text; none may appear before it,
    # where a permit would read. Keyword presence alone is not enough: a permit with the same words would pass.
    head, sep, forbidden = text.partition("never ")
    assert sep, text
    assert forbidden.rstrip().endswith("."), text
    assert forbidden.rstrip().count(".") == 1, text
    for what in ADMIN_FORBIDDEN:
        assert what in forbidden, what
        assert what not in head, what


def test_the_scope_text_says_admin_never_takes_a_persons_action() -> None:
    _admin_scope_says_never(agent_tokens.SCOPE_PERMITS["admin"])


def test_admin_scope_check_rejects_a_permit_after_the_never_clause() -> None:
    text = agent_tokens.SCOPE_PERMITS["admin"] + " Admins may purge runs."
    with pytest.raises(AssertionError):
        _admin_scope_says_never(text)


def test_the_admin_scope_check_fails_when_the_text_permits_those_actions(monkeypatch) -> None:
    # Every forbidden phrase is present, but the text permits them rather than saying "never": the check must refuse.
    monkeypatch.setitem(agent_tokens.SCOPE_PERMITS, "admin",
                        "Every route but a person's: admin may grant a token, a harm label, issuing, revoking or "
                        "rotating a token, a credit reading, a timeout circuit clear or an extraction decision.")
    with pytest.raises(AssertionError):
        test_the_scope_text_says_admin_never_takes_a_persons_action()
