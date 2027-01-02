"""The contract between the API and the web app (web/): every route the app may call names the shape of its answer,
and that shape, the app's generated client and the app's fixture data can't drift apart."""
from __future__ import annotations

import ast
import json
import re
from collections import Counter

import pytest
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ConfigDict

from auditor import ui_contract
from auditor.agent_pack import PACK_STATUSES
from auditor.agent_tokens import WORK_ROUTES
from auditor.api_models import Shape, answers
from auditor.api_models.search import SearchAnswer, SearchHit
from auditor.api_core import PERSON_ROUTES
from auditor.api_app import app
from auditor.merge_grants import MAX_DAYS
from auditor.providers import BY_ID
from scripts import ui_contract as script

FIXTURES = script.ROOT / "web" / "fixtures"
# The API's tests pass in a checkout without the web app; the ones that hold its files to the API have nothing to check.
needs_web = pytest.mark.skipif(not (script.ROOT / "web").is_dir(), reason="no web app in this checkout")


def _fixtures() -> dict[str, str]:
    """``<area>/<file>`` → the request path it answers (each area's index.json, which the browser tests read too)."""
    return {f"{index.parent.name}/{name}": path for index in sorted(FIXTURES.glob("*/index.json"))
            for name, path in json.loads(index.read_text(encoding="utf-8")).items()}


@needs_web
def test_the_contract_file_matches_the_routes() -> None:
    assert script.TARGET.read_text(encoding="utf-8") == script.text(), (
        "a route the web app reads changed: run python scripts/ui_contract.py, then npm run api:types in web/")


# Passthrough by design: rag-chat's hits may carry more keys than the app reads (api_models/search.py).
PASSTHROUGH = frozenset({SearchAnswer, SearchHit})


def test_every_ui_route_names_a_model_that_refuses_extra_keys_except_passthrough() -> None:
    routes = ui_contract.ui_routes(app)
    assert routes, "no route is tagged ui"
    assert ui_contract.refusal_problems(routes, PASSTHROUGH) == []


def _route_answering(model: object) -> APIRoute:
    probe = FastAPI()

    @probe.get("/probe", tags=["ui"], responses=answers(model))
    def probe_route() -> dict:
        return {}

    return probe.routes[-1]


def test_the_refusal_check_flags_a_model_that_accepts_extra_keys_or_a_container() -> None:
    class Loose(Shape):
        model_config = ConfigDict(extra="allow")

    class Strict(Shape):
        n: int

    assert ui_contract.refusal_problems([_route_answering(Strict)]) == []
    assert ui_contract.refusal_problems([_route_answering(Loose)]) != []
    assert ui_contract.refusal_problems([_route_answering(Loose)], frozenset({Loose})) == []
    # A list is not judged by its element: the outer type must be a Shape or a union of them.
    assert ui_contract.refusal_problems([_route_answering(list[Strict])]) != []


def test_every_json_route_is_reached_by_its_own_path() -> None:
    """A router's routes sit before audit_api's, so ``/audit/packs/{pack_id}`` there would swallow
    ``/audit/packs/bundle`` here: each route's own path must lead to it."""
    routes = [r for r in app.routes if isinstance(r, APIRoute)]
    for r in routes:
        for method in r.methods:
            found = ui_contract.route_for(app, method, r.path)
            assert found is not None and found.path == r.path, f"{method} {r.path} is answered by {found and found.path}"
    twice = [k for k, n in Counter((m, r.path) for r in routes for m in r.methods).items() if n > 1]
    assert twice == []


@pytest.mark.parametrize("name", sorted(_fixtures()))
def test_every_fixture_has_the_shape_of_the_route_it_stands_for(name: str) -> None:
    path = _fixtures()[name].split("?", 1)[0]
    route = ui_contract.route_for(app, "GET", path)
    assert route is not None, f"{name}: no route answers {path}"
    assert ui_contract.mismatch(route, json.loads((FIXTURES / name).read_text(encoding="utf-8"))) == ""


@needs_web
def test_every_fixture_file_is_listed() -> None:
    files = {str(p.relative_to(FIXTURES)) for p in FIXTURES.rglob("*.json") if p.name != "index.json"}
    assert files == set(_fixtures()) and files


def _operations() -> list[tuple[str, str, dict]]:
    return [(method.upper(), path, op) for path, ops in ui_contract.document(app)["paths"].items()
            for method, op in ops.items()]


def test_the_contract_says_which_credentials_each_route_takes() -> None:
    """pack-ai-code-auditor-072d5728f3, pack-ai-code-auditor-c6e2684eef: every auth header was optional and nothing
    said which routes need one."""
    schemes = ui_contract.document(app)["components"]["securitySchemes"]
    person = {"SharedToken", "AuthCode", "AdminJwt"}
    seen = set()
    for method, path, op in _operations():
        takes = {name: scopes for alternative in op["security"] for name, scopes in alternative.items()}
        assert set(takes) <= set(schemes), path
        if method == "GET" and path != "/audit/agents/tokens.json":
            assert takes == {}, path
        elif (method, path) in PERSON_ROUTES:
            assert set(takes) == person, path
        else:
            assert set(takes) == person | {"AgentToken"}, path
            assert takes["AgentToken"] == ["work" if (method, path) in WORK_ROUTES else "admin"], path
        seen.add((method == "GET", tuple(sorted(takes))))
    assert len(seen) == 4  # an open read, the admin's read, a person's write, a write an agent may make


@pytest.mark.parametrize("name", ["write_auth", "person_auth"])
def test_no_contract_is_written_when_the_app_does_not_name_its_auth_checks(
        monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """pack-ai-code-auditor-40b5d1e402: without write_auth every write was documented as an open read, and without
    person_auth a person's route was documented as taking an agent token."""
    monkeypatch.delattr(app.state, name)
    with pytest.raises(AttributeError, match=name):
        ui_contract.document(app)


def test_a_write_that_runs_no_known_auth_check_is_refused_not_called_open() -> None:
    """pack-ai-code-auditor-40b5d1e402"""
    def named_check() -> None: ...

    def other_check() -> None: ...

    probe = FastAPI()
    probe.state.write_auth = named_check
    probe.state.person_auth = frozenset()

    @probe.get("/read", tags=["ui"])
    def read() -> dict:
        return {}

    assert ui_contract.document(probe)["paths"]["/read"]["get"]["security"] == []

    @probe.post("/write", tags=["ui"], dependencies=[Depends(other_check)])
    def write() -> dict:
        return {}

    with pytest.raises(ValueError, match="POST /write"):
        ui_contract.document(probe)


def test_a_new_token_is_in_the_answer_to_issuing_or_rotating_it_and_no_other() -> None:
    """pack-ai-code-auditor-460cc600c4"""
    schemas = ui_contract.document(app)["components"]["schemas"]

    def reached(node: object, seen: set[str]) -> set[str]:
        for name in re.findall(r'"#/components/schemas/([^"]+)"', json.dumps(node)):
            if name not in seen:
                seen.add(name)
                reached(schemas[name], seen)
        return seen

    shown = {"TokenIssued", "TokenRotated"}
    for name in shown:
        assert all("in this answer only" in schemas[name]["properties"][f].get("description", "")
                   for f in ("token", "suite_line"))
    assert {path for _, path, op in _operations() if reached(op["responses"], set()) & shown} == {
        "/audit/agents/tokens", "/audit/agents/tokens/{sha_prefix}/rotate"}


def test_a_grant_names_its_tiers_and_its_expiry_and_a_revoke_its_shortest_prefix() -> None:
    """pack-ai-code-auditor-1143345cd1, pack-ai-code-auditor-2a128a3c52, pack-ai-code-auditor-ae41cdb102,
    pack-ai-code-auditor-c26ed0e218"""
    schemas = {k: v["properties"] for k, v in ui_contract.document(app)["components"]["schemas"].items()
               if "properties" in v}
    assert schemas["_GrantAdd"]["tier_ceiling"].get("enum") == ["LOW", "MEDIUM", "HIGH", ""]
    for request in ("_GrantAdd", "_TagGrantAdd"):
        expires = schemas[request]["expires"]
        assert expires.get("format") == "date-time" and f"at most {MAX_DAYS} days" in expires["description"]
    allowed = re.compile(schemas["_TokenRevoke"]["sha_prefix"].get("pattern", ""))
    assert [bool(allowed.search(p)) for p in ("", "a" * 7, "a" * 8, "a" * 64)] == [True, False, True, True]


def _field(schema: str, field: str) -> dict:
    return ui_contract.document(app)["components"]["schemas"][schema]["properties"][field]


@pytest.mark.parametrize("schema, field", [
    ("PackDetail", "status"), ("WorkRow", "status"), ("FindingRow", "severity"), ("PackDetail", "severity"),
    ("WorkRow", "severity")])
def test_a_pack_status_and_a_severity_name_their_values_wherever_they_are_served(schema: str, field: str) -> None:
    """pack-ai-code-auditor-c59fe3c8e4: free strings here, while the status request named every value."""
    want = list(PACK_STATUSES) if field == "status" else ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]
    assert _field(schema, field).get("enum") == want


def test_a_decision_request_names_the_statuses_its_answer_can_hold() -> None:
    """pack-ai-code-auditor-f897f218b9"""
    for asked, answered in (("_CycleDecision", "CycleDecided"), ("_ExtractionDecision", "ExtractionDecided")):
        assert _field(asked, "status").get("enum") == _field(answered, "decision")["enum"] == ["approved", "dismissed"]


def test_the_credit_request_names_the_provider_accounts() -> None:
    """pack-ai-code-auditor-5e451e7cbe, pack-ai-code-auditor-e9ac67f640: any string passed the contract, and the
    server refuses all but these."""
    assert _field("_CreditReading", "provider").get("enum") == list(BY_ID)


def test_an_answer_and_a_refusal_say_which_they_are() -> None:
    """pack-ai-code-auditor-d2060747d5"""
    assert (_field("AskAnswer", "status")["const"], _field("AskRefused", "status")["const"]) == ("answered", "refused")


class _Seeded(Shape):
    n: int


def _seeded(body: object) -> str:
    other = FastAPI()

    @other.get("/x.json", tags=["ui"], responses=answers(_Seeded))
    def x() -> JSONResponse:
        return JSONResponse(body)

    route, = ui_contract.ui_routes(other)
    return ui_contract.mismatch(route, TestClient(other).get("/x.json").json())


def test_a_changed_shape_is_caught() -> None:
    assert _seeded({"n": 1}) == ""
    assert "Field required" in _seeded({})
    assert "Extra inputs" in _seeded({"n": 1, "more": 2})
    assert "valid integer" in _seeded({"n": "1"})


def test_json_encodings_of_datetime_uuid_enum_and_tuple_match() -> None:
    """Parsed JSON has strings and lists. Strict JSON mode accepts those encodings; "3" is still not an int."""
    from datetime import datetime
    from enum import Enum
    from uuid import UUID

    class _Kind(Enum):
        a = "a"

    class _Rich(Shape):
        when: datetime
        uid: UUID
        kind: _Kind
        pair: tuple[int, int]
        n: int

    other = FastAPI()

    @other.get("/rich.json", tags=["ui"], responses=answers(_Rich))
    def rich() -> JSONResponse:
        return JSONResponse({"when": "2026-12-17T00:00:00Z", "uid": "6ba7b810-9dad-11d1-80b4-00c04fd430c8",
                             "kind": "a", "pair": [1, 2], "n": 3})

    route, = ui_contract.ui_routes(other)
    body = TestClient(other).get("/rich.json").json()
    assert ui_contract.mismatch(route, body) == ""
    body["n"] = "3"
    assert "valid integer" in ui_contract.mismatch(route, body)


def test_every_answer_in_the_suite_is_checked(client: TestClient, memdb, monkeypatch) -> None:
    """The conftest hook: a route whose answer stops matching its model fails the test that read it."""
    from auditor import ui_runs

    assert client.get("/audit/runs.json").status_code == 200
    monkeypatch.setattr(ui_runs, "runs_data", lambda **_: {"runs": []})
    with pytest.raises(AssertionError, match="RunsList"):
        client.get("/audit/runs.json")


@needs_web
def test_every_page_address_the_api_writes_is_a_page_of_the_web_app() -> None:
    """Search rows, jobs, reports and messages link to pages the API doesn't serve, so nothing here would miss one."""
    routes = (script.ROOT / "web" / "routes.mjs").read_text(encoding="utf-8")
    fixed = set(re.findall(r'"(/[^"]*)"', routes.split("export const STATIC = [")[1].split("]")[0]))
    with_id = {(base, int(depth)) for base, depth in re.findall(r'base: "([^"]+)", depth: (\d)', routes)}
    assert len(fixed) > 20 and len(with_id) > 3

    def is_page(path: str) -> bool:
        return path in fixed or any(path.startswith(f"{base}/") and path[len(base):].count("/") == depth and not path.endswith("/")
                                    for base, depth in with_id)

    written = []
    for f in sorted((script.ROOT / "auditor").rglob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "x" for v in node.values)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value
            else:
                continue
            if re.match(r"/ui/[^\s{]+$", text) and not text.endswith("/"):  # a whole address, not a prefix or a route pattern
                written.append((f"{f.name}:{node.lineno}", re.split(r"[?#]", text)[0]))
    assert len(written) > 12
    assert [w for w in written if not is_page(w[1])] == []


def test_an_answer_that_does_not_fit_its_model_fails_the_test_that_reads_it(client, monkeypatch) -> None:
    """The conftest wraps every test's client but never imports the API itself (that cost each pytest run over a
    second), so the check must hold for an API imported at any point."""
    path = next(r.path for r in ui_contract.ui_routes(client.app) if r.path == "/audit/runs" or "{" not in r.path
                and "GET" in r.methods and client.get(r.path).status_code == 200)
    monkeypatch.setattr(ui_contract, "mismatch", lambda _route, _body: "the shape changed")
    with pytest.raises(AssertionError, match="the shape changed"):
        client.get(path)


def test_the_regenerate_route_declares_its_409_in_the_contract() -> None:
    """The route raises 409 while a refresh runs or wiki.refresh_paused is set: the spec the app and the committed
    web/openapi.json give clients must list it."""
    path = "/audit/wiki/{repo}/regenerate"
    assert "409" in app.openapi()["paths"][path]["post"]["responses"]
    committed = json.loads((script.ROOT / "web" / "openapi.json").read_text(encoding="utf-8"))
    assert "409" in committed["paths"][path]["post"]["responses"]
