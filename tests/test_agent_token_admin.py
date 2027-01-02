"""Agent token management (#512): admin-only routes and page, the token shown once, an admin token only on
confirmation, the scope policy, revoke and rotate with a grace period, the machine label, two writers sharing the
store, usage split by machine, and the watchdog's expiry and idle notices."""
from __future__ import annotations

import json
import multiprocessing
import re
import subprocess
import sys
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, agent_usage, audit_api, watchdog

SHARED = "shared-" + "t" * 25
ROOT = Path(__file__).resolve().parents[1]
OPUS, HAIKU = "claude-code:claude-opus-5.5", "claude-code:claude-haiku-5.5"


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def _h(token: str) -> dict[str, str]:
    return {"X-API-Token": token}


def _issue(api: TestClient, **body) -> dict:
    r = api.post("/audit/agents/tokens", headers=_h(SHARED), json={"tool": "claude-code", "model": "claude-opus-5.5",
                                                                    **body})
    assert r.status_code == 200, r.text
    return r.json()


# ── admin only ───────────────────────────────────────────────────────────────

def test_token_routes_are_admin_only(api: TestClient) -> None:
    work, read = agent_tokens.add(OPUS, "work"), agent_tokens.add(OPUS, "read")
    admin = agent_tokens.add("person", "admin")
    sha = agent_tokens.digest(work)[:12]
    calls = [("GET", "/audit/agents/tokens.json", None),
             ("POST", "/audit/agents/tokens", {"tool": "cursor"}),
             ("POST", "/audit/agents/tokens/revoke", {"sha_prefix": sha}),
             ("POST", f"/audit/agents/tokens/{sha}/rotate", {})]
    for method, url, body in calls:
        assert api.request(method, url, json=body).status_code == 401, url
        for tok in (work, read):
            r = api.request(method, url, json=body, headers=_h(tok))
            assert r.status_code == 403, (url, r.text)
    # no token route is one a work token may call
    assert not [r for r in agent_tokens.WORK_ROUTES if "/agents/tokens" in r[1]]
    assert api.get("/audit/agents/tokens.json", headers=_h(admin)).status_code == 200
    assert api.get("/audit/agents/tokens.json", headers=_h(SHARED)).status_code == 200
    # nothing above changed the store: the work token still works and nothing was issued
    assert agent_tokens.resolve(work).scope == "work" and len(agent_tokens.listing()) == 3


# ── shown once ───────────────────────────────────────────────────────────────

# every way the store can be broken; each but the misspelt key holds a line no answer, log or message may quote
BROKEN = {"an entry": b"tokens:\n- oops-secret\n", "not YAML": b"tokens: [oops-secret", "not UTF-8": b"oops-secret\xff",
          "a bad date": b"tokens:\n- {agent: oops-secret, created: 2026-13-45}\n", "a list": b"- oops-secret\n",
          "a misspelt key": b"token:\n- {agent: cursor}\n"}


def _break_store(content: bytes) -> None:
    agent_tokens.path().parent.mkdir(parents=True, exist_ok=True)
    agent_tokens.path().write_bytes(content)


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_a_broken_store_refuses_agents_and_tells_a_person_which_file_to_fix(content: bytes, api: TestClient, caplog) -> None:
    admin = agent_tokens.add("person", "admin")
    _break_store(content)
    calls = [("GET", "/audit/agents/tokens.json", None, 503),
             ("POST", "/audit/agents/tokens", {"tool": "claude-code", "model": "claude-opus-5.5"}, 422),
             ("POST", "/audit/agents/tokens/revoke", {"sha_prefix": "a" * 12}, 422),
             ("POST", f"/audit/agents/tokens/{'a' * 12}/rotate", {}, 422),
             ("GET", "/audit/work/unblock", None, 200),
             ("POST", "/audit/usage/credit", {}, 422), ("POST", "/audit/autonomy/grants", {}, 422)]  # past auth, no body
    for method, url, body, want in calls:
        assert api.request(method, url, json=body, headers=_h(admin)).status_code == 401, url
        got = api.request(method, url, json=body, headers=_h(SHARED))
        assert got.status_code == want and "oops-secret" not in got.text, (url, got.text)
        if want == 422 and "/agents/tokens" in url:
            assert str(agent_tokens.path()) in got.json()["detail"], url
    assert agent_tokens.path().read_bytes() == content and "oops-secret" not in caplog.text


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_the_cli_list_names_the_file_to_fix_and_quotes_none_of_it(content: bytes, monkeypatch) -> None:
    import cli

    _break_store(content)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "agent-token", "list"])
    with pytest.raises(SystemExit) as refused:
        cli.main()
    assert str(agent_tokens.path()) in str(refused.value) and "oops-secret" not in str(refused.value)


def test_a_broken_store_takes_an_auth_code_sent_in_both_headers(api: TestClient, monkeypatch) -> None:
    """The web app sends what a person typed as X-API-Token and as X-Auth-Code: an auth code is no agent's token."""
    monkeypatch.setenv("AI_AUDIT_AUTH_MODE", "true")
    monkeypatch.setenv("AI_AUDIT_AUTH_CODE", "the-code")
    _break_store(BROKEN["an entry"])
    both = {"X-API-Token": "the-code", "X-Auth-Code": "the-code"}
    assert api.post("/audit/usage/credit", json={}, headers=both).status_code == 422  # past auth, no body
    assert api.get("/audit/work/unblock", headers=both).status_code == 200
    # the code opens nothing from the token's header alone, and with auth mode off it is no credential
    assert api.post("/audit/usage/credit", json={}, headers=_h("the-code")).status_code == 401
    monkeypatch.setenv("AI_AUDIT_AUTH_MODE", "false")
    assert api.post("/audit/usage/credit", json={}, headers=both).status_code == 401


def test_a_shared_token_the_store_also_holds_is_still_an_agents(api: TestClient, monkeypatch) -> None:
    both = agent_tokens.add(OPUS, "work")
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", both)
    assert api.post("/audit/autonomy/grants", json={}, headers=_h(both)).status_code == 403


def test_the_token_is_shown_once_and_never_in_the_list_log_or_store(api: TestClient) -> None:
    res = _issue(api, label="box-1", note="first opus on box-1")
    tok = res["token"]
    assert tok.startswith("aat_") and res["suite_line"] == f"AUDIT_WORK_OPUS={tok}"
    assert res["sha256"] == agent_tokens.digest(tok)[:12] and res["agent"] == OPUS
    lst = api.get("/audit/agents/tokens.json", headers=_h(SHARED))
    rot = api.post(f"/audit/agents/tokens/{res['sha256']}/rotate", headers=_h(SHARED), json={})
    new = rot.json()["token"]
    assert rot.status_code == 200 and rot.headers["cache-control"] == "no-store"
    used = api.post("/audit/packs/x/status", headers=_h(new), json={"status": "claimed"})  # a use, logged
    assert used.status_code == 404, used.text
    lst = api.get("/audit/agents/tokens.json", headers=_h(SHARED))
    proc = subprocess.run([sys.executable, str(ROOT / "cli.py"), "agent-token", "list"], check=False,
                          capture_output=True, text=True, cwd=ROOT)
    assert proc.returncode == 0, proc.stderr
    assert res["sha256"] in proc.stdout and "box-1" in proc.stdout, proc.stdout
    texts = {"list": lst.text, "log": action_log.log_path().read_text(), "store": agent_tokens.path().read_text(),
             "cli": proc.stdout}
    for where, text in texts.items():
        assert tok not in text and new not in text, where
        assert tok[4:20] not in text and new[4:20] not in text, where
    row = next(t for t in lst.json()["tokens"] if t["sha256"] == res["sha256"])
    assert row["label"] == "box-1" and row["model"] == "claude-opus-5.5" and row["tool"] == "claude-code"
    assert set(row) <= {"sha256", "agent", "tool", "model", "scope", "label", "created", "expires", "revoked",
                        "revoke_at", "revoke_pending", "note", "rotated_from", "rotated_to", "last_used", "state"}


def test_other_tools_get_a_suggested_suite_variable() -> None:
    assert agent_tokens.suite_var("claude-code:claude-sonnet-5.5", "work") == "AUDIT_WORK_SONNET"
    assert agent_tokens.suite_var("claude-code:claude-haiku-5.5", "work") == "AUDIT_WORK_HAIKU"
    assert agent_tokens.suite_var("claude-code:claude-fable-5.2", "work") == "AUDIT_WORK_FABLE"
    assert agent_tokens.suite_var("cursor:gpt-5", "work") == "AUDIT_WORK_CURSOR_GPT_5"
    assert agent_tokens.suite_var("cursor:grok-4.7", "work") == agent_tokens.SUITE_OTHER_EXAMPLE
    assert agent_tokens.SUITE_OTHER_EXAMPLE in agent_tokens.SUITE_TOKEN_STEP
    assert agent_tokens.suite_var(OPUS, "admin") == "AUDIT_ADMIN_CLAUDE_CODE_CLAUDE_OPUS_5_5"
    assert "claude-opus-5.5" in agent_tokens.model_choices() and "claude-haiku-5.5" in agent_tokens.model_choices()


# ── admin needs confirmation; scope policy ──────────────────────────────────

def test_an_admin_token_needs_confirmation(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    r = api.post("/audit/agents/tokens", headers=_h(SHARED), json={"tool": "person", "scope": "admin"})
    assert r.status_code == 422 and "confirm_admin" in r.json()["detail"] and agent_tokens.listing() == []
    assert _issue(api, tool="person", model="", scope="admin", confirm_admin=True)["scope"] == "admin"
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)  # a person's shell: an agent session is refused first
    cli = subprocess.run([sys.executable, str(ROOT / "cli.py"), "agent-token", "add", "--agent", "person2",
                          "--scope", "admin"], check=False, capture_output=True, text=True, cwd=ROOT)
    assert cli.returncode != 0 and "--confirm-admin" in cli.stderr
    assert [r["agent"] for r in agent_tokens.listing()] == ["person"]


def test_the_scope_policy_refuses_a_model_above_its_cap_in_the_api_and_the_cli(api: TestClient, set_limits,
                                                                                monkeypatch) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-haiku-5.5": "work", "claude-sonnet-5-5": "read",
                                               "claude-opus-5.5": "admin"}})
    r = api.post("/audit/agents/tokens", headers=_h(SHARED),
                 json={"model": "claude-haiku-5.5", "scope": "admin", "confirm_admin": True})
    assert r.status_code == 422 and "at most 'work'" in r.json()["detail"]
    import cli

    monkeypatch.setattr(sys, "argv", ["cli.py", "agent-token", "add", "--agent",
                                       "claude-code:claude-sonnet-5.5", "--scope", "work"])
    with pytest.raises(SystemExit, match=r"agent-token: .*at most 'read'"):
        cli.main()
    assert agent_tokens.listing() == []
    assert _issue(api, model="claude-haiku-5.5", scope="work")["scope"] == "work"
    assert _issue(api, model="claude-opus-5.5", scope="admin", confirm_admin=True)["scope"] == "admin"
    assert sorted(r["scope"] for r in agent_tokens.listing()) == ["admin", "work"]


def test_a_model_the_scope_policy_does_not_list_never_gets_admin(api: TestClient, set_limits) -> None:
    """A renamed or new model id matched no line and so could hold any scope, admin included."""
    set_limits({"tokens.max_scope_by_model": {"claude-haiku-5.5": "work"}})
    for model in ("claude-haiku-5.5-20261001", "claude-opus-5.5"):
        r = api.post("/audit/agents/tokens", headers=_h(SHARED),
                     json={"model": model, "scope": "admin", "confirm_admin": True})
        assert r.status_code == 422 and "at most 'work'" in r.json()["detail"], model
    assert agent_tokens.listing() == []
    assert _issue(api, model="claude-opus-5.5", scope="work")["scope"] == "work"
    assert _issue(api, tool="person", model="", scope="admin", confirm_admin=True)["scope"] == "admin"  # no model


@pytest.mark.parametrize("agent", ["claude-opus-5.5", "claude-haiku-5-5", "gpt-9", "Claude-Opus-5.5:", "glm-5.3",
                                   "us.anthropic.claude-haiku-5-5"])
def test_a_model_id_given_as_the_tool_is_under_the_scope_policy(set_limits, agent: str) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-haiku-5.5": "read"}})
    cap = "read" if "haiku" in agent else "work"
    with pytest.raises(ValueError, match=f"at most '{cap}'"):
        agent_tokens.add(agent, "admin")
    assert agent_tokens.listing() == []


def test_an_agents_tool_without_a_model_never_gets_admin(api: TestClient, set_limits) -> None:
    """Agents run as these tools, so the id alone was a way round the model caps, as was a policy line naming the
    tool. A person's own id is not one."""
    set_limits({"tokens.max_scope_by_model": {"claude-code": "admin", "cursor": "admin"}})
    for tool in ("claude-code", "cursor", "codex", "antigravity", "fix-loop", " Claude-Code "):
        r = api.post("/audit/agents/tokens", headers=_h(SHARED),
                     json={"tool": tool, "model": "", "scope": "admin", "confirm_admin": True})
        assert r.status_code == 422 and "at most 'work'" in r.json()["detail"], tool
        assert "name the model too" in r.json()["detail"], tool  # not the policy file: a line there can't lift it
    assert agent_tokens.listing() == []
    set_limits({"tokens.max_scope_by_model": {"cursor": "read"}})
    assert agent_tokens.max_scope("cursor") == "read"  # a line may still lower it
    assert {aid.partition(":")[0] for _, aid, _ in agent_tokens.LISTED_MODELS} <= agent_tokens.agent_tools()
    assert _issue(api, tool="person", model="", scope="admin", confirm_admin=True)["scope"] == "admin"


def test_a_work_token_is_issued_only_to_a_listed_model(api: TestClient, monkeypatch) -> None:
    """#933: agents were told only LISTED_MODELS may work packs, while any id could still be given a token."""
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(ROOT / "cli.py"), "agent-token", *args], check=False,
                              capture_output=True, text=True, cwd=ROOT)

    r = api.post("/audit/agents/tokens", headers=_h(SHARED), json={"tool": "cursor", "model": "composer"})
    assert r.status_code == 422 and "LISTED_MODELS" in r.json()["detail"]
    got = cli("add", "--agent", "cursor:composer", "--scope", "work")
    assert got.returncode != 0 and "LISTED_MODELS" in got.stderr and agent_tokens.listing() == []
    for _, aid, _ in agent_tokens.LISTED_MODELS:
        tool, _, model = aid.partition(":")
        assert _issue(api, tool=tool, model=model)["agent"] == aid
    read = _issue(api, tool="cursor", model="composer", scope="read")  # works no packs
    assert read["scope"] == "read"
    bad = cli("add", "--agent", "claude-code:anthropic/claude-opus-5.5", "--scope", "work")
    assert bad.returncode != 0 and "not an agent id" in bad.stderr and "LISTED_MODELS" not in bad.stderr
    offered = agent_tokens.report()["issue"]  # the issue form offers every listed tool and model
    for _, aid, _ in agent_tokens.LISTED_MODELS:
        tool, _, model = aid.partition(":")
        assert tool in offered["tools"] and model in offered["models"], aid
    # the host's own sessions aren't on the list: minted, and no warning about them
    session = agent_tokens.session_token("fix-loop:grok-4.7")
    assert "warning" not in cli("list").stderr
    old = agent_tokens.add("cursor:composer", "work")  # as one issued before the rule: it works, and is named
    assert agent_tokens.resolve(old).agent == "cursor:composer"
    sha = agent_tokens.digest(old)[:agent_tokens.SHA_SHOWN]
    warned = cli("list").stderr  # by sha256, so what it says to run leaves the agent's read token alone
    assert f"cursor:composer ({sha})" in warned and "--sha" in warned and read["sha256"] not in warned
    agent_tokens.revoke(sha_prefix=sha)
    assert "warning" not in cli("list").stderr
    assert agent_tokens.resolve(read["token"]).scope == "read"
    # a session token a person rotated is in that person's hands: named, though it keeps the session's note
    _, new = agent_tokens.rotate(agent_tokens.digest(session)[:12], grace_hours=0)
    assert agent_tokens.unlisted_holders() == [("fix-loop:grok-4.7", new["sha256"])]


def test_a_bad_scope_policy_value_is_a_config_error(set_limits) -> None:
    from auditor import limits

    set_limits({"tokens.max_scope_by_model": {"claude-haiku-5.5": "root"}})
    with pytest.raises(limits.LimitsError, match="must be one of read, work, admin"):
        limits.load()


# ── revoke and rotate ────────────────────────────────────────────────────────

def test_revoke_one_by_sha_all_of_an_agent_or_all_on_a_machine(api: TestClient) -> None:
    a1 = agent_tokens.add(OPUS, "work", label="box-1")
    a2 = agent_tokens.add(OPUS, "work", label="box-2")
    h1 = agent_tokens.add(HAIKU, "work", label="box-1")
    h2 = agent_tokens.add(HAIKU, "work", label="box-2")
    r = api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"sha_prefix": agent_tokens.digest(a1)[:10]})
    assert r.json()["revoked"] == [agent_tokens.digest(a1)[:12]]
    assert api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"label": "box-2"}).json()["count"] == 2
    assert api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"agent": HAIKU}).json()["count"] == 1
    for t in (a1, a2, h1, h2):
        with pytest.raises(agent_tokens.TokenRefused, match="revoked"):
            agent_tokens.resolve(t)
    assert api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={}).status_code == 422
    assert api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"sha_prefix": "abc"}).status_code == 422


def test_a_blank_label_is_refused_by_the_revoke_route_and_a_padded_one_matches(api: TestClient) -> None:
    # The route must hand the label on as sent: stripped there, a blank one reads as "no label" and the agent filter
    # alone cuts off that agent on every machine
    a1 = agent_tokens.add(OPUS, "work", label="box-1")
    a2 = agent_tokens.add(OPUS, "work", label="box-2")
    r = api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"agent": OPUS, "label": "  "})
    assert r.status_code == 422 and "blank label" in r.json()["detail"]
    for t in (a1, a2):
        grant = agent_tokens.resolve(t)
        assert grant is not None and grant.agent == OPUS
    r = api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"agent": OPUS, "label": " box-1 "})
    assert r.json()["revoked"] == [agent_tokens.digest(a1)[:12]]


@pytest.mark.parametrize("grace", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_grace_is_refused_before_the_store_is_touched(grace: float) -> None:
    old = agent_tokens.add(OPUS, "work", label="box-1")
    before = agent_tokens.listing()
    with pytest.raises(ValueError):
        agent_tokens.rotate(agent_tokens.digest(old)[:12], grace_hours=grace)
    assert agent_tokens.listing() == before
    agent_tokens.resolve(old)  # the old token is still live: nothing was revoked


def test_rotate_keeps_agent_scope_label_and_expiry_and_the_old_token_works_until_the_grace_ends(
        api: TestClient, set_limits) -> None:
    set_limits({"tokens.rotate_grace_hours": 6})
    now = datetime.now(UTC)
    old = agent_tokens.add(OPUS, "work", label="box-1", expires_days=30, note="opus on box-1")
    r = api.post(f"/audit/agents/tokens/{agent_tokens.digest(old)[:8]}/rotate", headers=_h(SHARED))
    assert r.status_code == 200, r.text
    res = r.json()
    new = res["token"]
    assert res["suite_line"] == f"AUDIT_WORK_OPUS={new}" and res["old_sha256"] == agent_tokens.digest(old)[:12]
    assert agent_tokens.resolve(new) == agent_tokens.Grant(OPUS, "work")
    rows = {r["sha256"]: r for r in agent_tokens.listing()}
    n, o = rows[res["sha256"]], rows[res["old_sha256"]]
    assert n["label"] == "box-1" and n["note"] == "opus on box-1" and n["rotated_from"] == o["sha256"]
    assert abs(datetime.fromisoformat(n["expires"]) - (now + timedelta(days=30))) < timedelta(minutes=5)
    assert o["revoke_pending"] and o["rotated_to"] == n["sha256"]
    # rotating the old one again would push its cut-off out and leave a third token live
    assert api.post(f"/audit/agents/tokens/{o['sha256']}/rotate", headers=_h(SHARED), json={}).status_code == 422
    # the old token works through the grace period and not after it
    assert agent_tokens.resolve(old, now=now + timedelta(hours=5)).agent == OPUS
    with pytest.raises(agent_tokens.TokenRefused, match="rotated out"):
        agent_tokens.resolve(old, now=now + timedelta(hours=7))
    # a revoke during the grace period cuts it off at once
    assert agent_tokens.revoke(sha_prefix=o["sha256"]) == 1
    with pytest.raises(agent_tokens.TokenRefused, match="revoked"):
        agent_tokens.resolve(old)
    # a revoked token can't be rotated, and the new one can, with no grace
    assert api.post(f"/audit/agents/tokens/{o['sha256']}/rotate", headers=_h(SHARED), json={}).status_code == 422
    r = api.post(f"/audit/agents/tokens/{n['sha256']}/rotate", headers=_h(SHARED), json={"grace_hours": 0})
    assert r.status_code == 200, r.text
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve(new)
    assert agent_tokens.resolve(r.json()["token"]).scope == "work"


# ── every change in the action log ──────────────────────────────────────────

def test_every_change_is_in_the_action_log_with_who_and_the_sha_never_the_token(api: TestClient) -> None:
    admin = agent_tokens.add("person", "admin", note="cli")  # outside a request: its own CLI line
    res = _issue(api, label="box-1")
    api.post(f"/audit/agents/tokens/{res['sha256']}/rotate", headers=_h(admin), json={})  # a person's only: refused
    api.post(f"/audit/agents/tokens/{res['sha256']}/rotate", headers=_h(SHARED), json={})
    api.post("/audit/agents/tokens/revoke", headers=_h(SHARED), json={"label": "box-1"})
    api.post("/audit/agents/tokens", headers=_h(SHARED), json={"tool": "x", "scope": "admin"})  # refused: logged
    rows = action_log.read()
    cli, issue, agent_rotate, rotate, revoke, refused = rows
    assert cli["method"] == "CLI" and cli["caller"] == "cli" and cli["changes"][0]["action"] == "issue"
    assert issue["caller"] == "token" and issue["changes"] == [
        {"action": "issue", "sha": res["sha256"], "agent": OPUS, "scope": "work", "label": "box-1"}]
    # an admin agent token's attempt names that agent and its own token's sha prefix, and changes nothing
    assert agent_rotate["caller"] == "agent:person" and agent_rotate["token_sha"] == agent_tokens.digest(admin)[:12]
    assert agent_rotate["status"] == 403 and "changes" not in agent_rotate
    assert rotate["caller"] == "token"
    assert rotate["changes"][0]["action"] == "rotate" and rotate["changes"][0]["from"] == res["sha256"]
    assert {c["action"] for c in revoke["changes"]} == {"revoke"} and len(revoke["changes"]) == 2
    assert refused["status"] == 422 and "changes" not in refused
    raw = action_log.log_path().read_text()
    assert res["token"] not in raw and admin not in raw and "aat_" not in raw


# ── the machine label ────────────────────────────────────────────────────────

def test_a_legacy_note_with_host_yields_the_label_without_rewriting_the_store(api: TestClient) -> None:
    agent_tokens.path().parent.mkdir(parents=True, exist_ok=True)
    agent_tokens.path().write_text(yaml.safe_dump({"tokens": [
        {"sha256": "a" * 64, "agent": OPUS, "scope": "work", "created": "2026-12-01T00:00:00+00:00",
         "note": "issued for the pack loop, host=build-2"},
        {"sha256": "b" * 64, "agent": OPUS, "scope": "work", "created": "2026-12-01T00:00:00+00:00",
         "note": "no machine named; localhost=x isn't one"},
        {"sha256": "c" * 64, "agent": OPUS, "scope": "work", "created": "2026-12-01T00:00:00+00:00",
         "label": "box-9", "note": "host=ignored"}]}))
    before = agent_tokens.path().read_text()
    labels = {r["sha256"][:1]: r.get("label") for r in agent_tokens.listing()}
    assert labels == {"a": "build-2", "b": None, "c": "box-9"}
    j = api.get("/audit/agents/tokens.json?label=build-2", headers=_h(SHARED)).json()
    assert [t["sha256"] for t in j["tokens"]] == ["a" * 12] and j["facets"]["label"] == ["box-9", "build-2"]
    assert agent_tokens.path().read_text() == before  # listing and the GET leave the store byte-identical
    assert agent_tokens.revoke(label="build-2") == 1
    assert agent_tokens.path().read_text() != before and "label: build-2" not in agent_tokens.path().read_text()
    with pytest.raises(ValueError, match="label"):
        agent_tokens.add(OPUS, "work", label="box 1; rm -rf")


def test_the_list_filters_by_model_scope_and_label_and_shows_last_use(api: TestClient) -> None:
    w = agent_tokens.add(OPUS, "work", label="box-1")
    agent_tokens.add(HAIKU, "read", label="box-2")
    api.post("/audit/packs/none/status", headers=_h(w), json={"status": "claimed"})  # a write request: a use
    j = api.get("/audit/agents/tokens.json?model=claude-opus-5.5", headers=_h(SHARED)).json()
    assert [t["agent"] for t in j["tokens"]] == [OPUS] and j["tokens"][0]["last_used"]
    assert [t["agent"] for t in api.get("/audit/agents/tokens.json?scope=read", headers=_h(SHARED))
            .json()["tokens"]] == [HAIKU]
    j = api.get("/audit/agents/tokens.json?label=box-2", headers=_h(SHARED)).json()
    assert [t["label"] for t in j["tokens"]] == ["box-2"] and j["tokens"][0]["last_used"] is None
    assert j["total"] == 2 and "claude-opus-5.5" in j["issue"]["models"]


def test_a_log_line_from_before_the_token_sha_counts_for_the_agents_tokens_issued_before_it() -> None:
    rows = [{"sha256": "a" * 12, "agent": OPUS, "created": "2026-12-01T00:00:00+00:00"},
            {"sha256": "b" * 12, "agent": OPUS, "created": "2026-12-06T00:00:00+00:00"}]
    acts = [{"caller": f"agent:{OPUS}", "at": "2026-12-05T00:00:00+00:00", "method": "POST"},
            {"caller": f"agent:{OPUS}", "at": "2026-12-07T00:00:00+00:00", "method": "POST", "token_sha": "b" * 12}]
    assert agent_tokens.last_used(rows, acts) == {"a" * 12: "2026-12-05T00:00:00+00:00",
                                                  "b" * 12: "2026-12-07T00:00:00+00:00"}


# ── two writers ──────────────────────────────────────────────────────────────

def _add_many(n: int, tag: str) -> None:
    for i in range(n):
        agent_tokens.add(f"writer-{tag}", "work", note=str(i))


def test_concurrent_writers_never_lose_a_row_and_the_store_stays_0600() -> None:
    ctx = multiprocessing.get_context("fork")
    procs = [ctx.Process(target=_add_many, args=(15, f"p{i}")) for i in range(3)]
    threads = [threading.Thread(target=_add_many, args=(15, f"t{i}")) for i in range(4)]
    for x in [*procs, *threads]:  # fork before any thread starts
        x.start()
    for x in [*threads, *procs]:
        x.join(60)
    assert all(p.exitcode == 0 for p in procs)
    rows = agent_tokens.listing()
    assert len(rows) == 7 * 15 and len({r["sha256"] for r in rows}) == 7 * 15
    assert oct(agent_tokens.path().stat().st_mode & 0o777) == "0o600"
    lock = agent_tokens.path().with_name("tokens.yaml.lock")
    assert oct(lock.stat().st_mode & 0o777) == "0o600"


# Short syntax is ``[SOURCE:]TARGET[:MODE]``. ``${VAR:-default}`` holds a colon, so a field is either
# one of those expansions or a run of non-colons. Long syntax is a mapping: ``in`` checks its keys, and
# ``str.split`` raises, so neither check below may run on the raw entry.
_VOLUME_FIELD = r"(?:\$\{[^}]*\}|[^:])*"
_SHORT_VOLUME = re.compile(
    rf"^(?P<source>{_VOLUME_FIELD}):(?P<target>{_VOLUME_FIELD})(?::(?P<mode>{_VOLUME_FIELD}))?$"
)


def _volume_mount(entry: object) -> tuple[str, str, bool]:
    """(source, target, read_only) for one compose volume, short string or long mapping."""
    if isinstance(entry, dict):
        return (str(entry.get("source") or ""), str(entry.get("target") or ""), bool(entry.get("read_only")))
    if not isinstance(entry, str):
        raise AssertionError(f"unrecognised volume entry: {entry!r}")
    match = _SHORT_VOLUME.fullmatch(entry)
    if match is None:
        if ":" in entry:
            raise AssertionError(f"could not parse volume entry: {entry!r}")
        return "", entry, False
    mode = match.group("mode") or ""
    read_only = "ro" in {part.strip() for part in mode.split(",") if part.strip()}
    return match.group("source"), match.group("target"), read_only


def _agents_and_session_mounts(vols: list) -> tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]:
    mounts = [_volume_mount(v) for v in vols]
    agents = [m for m in mounts if m[0].endswith("/.config/ai-code-auditor/agents")]
    sessions = [m for m in mounts if "agent-sessions" in m[0] or "agent-sessions" in m[1]]
    return agents, sessions


def test_the_api_mounts_only_the_agents_directory_read_write() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    agents, sessions = _agents_and_session_mounts(compose["services"]["audit-api"]["volumes"])
    assert len(agents) == 1 and agents[0][2] is False
    assert not sessions  # the session store (tokens in clear) is never mounted


def test_long_syntax_volume_entries_cannot_hide_the_session_store() -> None:
    """A mapping's ``in`` checks keys, so the old substring test missed a bind of the session store."""
    sessions = "${HOME}/.config/ai-code-auditor/agent-sessions"
    agents_path = "${HOME}/.config/ai-code-auditor/agents"
    hidden = {"type": "bind", "source": sessions, "target": "/run/sessions", "read_only": True}
    assert "agent-sessions" not in hidden  # the check this replaces looks at these keys and passes
    _, found = _agents_and_session_mounts([hidden])
    assert found == [(sessions, "/run/sessions", True)]
    _, via_target = _agents_and_session_mounts([{"type": "bind", "source": "/data", "target": sessions}])
    assert via_target == [("/data", sessions, False)]
    _, via_short = _agents_and_session_mounts([f"{sessions}:/run/sessions:ro"])
    assert via_short == [(sessions, "/run/sessions", True)]
    mounted, clean = _agents_and_session_mounts([
        {"type": "bind", "source": agents_path, "target": agents_path},
        f"{agents_path}:{agents_path}",
    ])
    assert mounted == [(agents_path, agents_path, False), (agents_path, agents_path, False)] and not clean
    read_only, _ = _agents_and_session_mounts([
        {"type": "bind", "source": agents_path, "target": agents_path, "read_only": True},
        f"{agents_path}:{agents_path}:ro",
    ])
    assert [m[2] for m in read_only] == [True, True]
    # the shipped mounts, rewritten as long syntax, still show one writable agents mount and no session store
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    long = [{"type": "bind", "source": source, "target": target, **({"read_only": True} if ro else {})}
            for source, target, ro in (_volume_mount(v) for v in compose["services"]["audit-api"]["volumes"])]
    agents, leaked = _agents_and_session_mounts(long)
    assert len(agents) == 1 and agents[0][2] is False and not leaked


# ── usage by machine ─────────────────────────────────────────────────────────

def test_usage_splits_each_agent_by_the_label_of_the_token_used() -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    wins = agent_usage.windows(now, month_start=date(2026, 12, 1))
    at = "2026-12-09T00:00:00+00:00"

    def act(rid: str, sha: str = "", route: str = "/audit/packs/{pack_id}/status", status: int = 200) -> dict:
        row = {"id": rid, "caller": f"agent:{OPUS}", "at": at, "route": route, "method": "POST", "status": status}
        return {**row, "token_sha": sha} if sha else row

    actions = [act("r1", "a" * 12), act("r2", "a" * 12, status=409), act("r3", "b" * 12),
               act("r4", "c" * 12, route="/audit/validate_patch"), act("r5"),
               {"id": "x", "caller": "cli", "method": "CLI", "at": at, "route": "ai-audit agent-token"}]
    packs = [{"id": "p", "history": [{"status": "claimed", "at": at, "agent": OPUS, "request": "r1"}], "attempts": []}]
    rep = agent_usage.compute(actions=actions, packs=packs, loop_runs=[], merged_prs=[], spend=None, spend_ever=None,
                              unattributed_spend=None, wins=wins, agents=[OPUS],
                              labels={"a" * 12: "box-1", "b" * 12: "box-2", "c" * 12: ""})
    row = next(r for r in rep["rows"] if r["key"] == f"agent:{OPUS}")
    assert row["windows"]["month"]["api_calls"] == 5 and row["windows"]["month"]["claims"] == 1  # pooled per agent
    split = {s["label"]: s["windows"]["month"] for s in row["by_label"]}
    assert list(split) == ["box-1", "box-2", "no label", "not recorded"]
    assert (split["box-1"]["api_calls"], split["box-1"]["api_refused"], split["box-1"]["claims"]) == (2, 1, 1)
    assert split["box-2"]["api_calls"] == 1 and split["no label"]["validate_runs"] == 1
    assert split["not recorded"]["api_calls"] == 1
    assert split["box-1"]["spend_usd"] is None and split["box-1"]["prs_merged"] is None  # not tied to a machine
    assert not [r for r in rep["rows"] if r["key"] == "cli"]  # a host token change is not an API call
    assert "on box-1" in agent_usage.render(rep)


def test_a_request_with_an_agent_token_logs_its_sha_prefix(api: TestClient) -> None:
    tok = agent_tokens.add(OPUS, "work", label="box-1")
    api.post("/audit/packs/none/status", headers=_h(tok), json={"status": "claimed"})
    api.post("/audit/packs/none/status", headers=_h(SHARED), json={"status": "claimed"})
    a, s = action_log.read()[-2:]
    assert a["token_sha"] == agent_tokens.digest(tok)[:12] and "token_sha" not in s
    assert agent_usage.token_labels()[a["token_sha"]] == "box-1"


# ── watchdog ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field", ["expires", "revoke_at"])
def test_the_watchdog_notices_a_token_whose_date_cannot_be_read(field: str) -> None:
    """pack-ai-code-auditor-01ce4bfc04: the API refuses such a token, and the watchdog counted it as live."""
    now = datetime(2026, 12, 10, tzinfo=UTC)
    row = {"sha256": "a" * 12, "agent": OPUS, "scope": "work", "created": "2026-12-01T00:00:00+00:00",
           field: "soon"}
    [c] = watchdog.check_tokens(rows=[row], actions=[], now=now.timestamp())
    assert (c.name, c.status) == (f"tokens:unreadable:{'a' * 12}", "warn") and c.alert_key
    assert field in c.detail and "soon" not in c.detail  # the value is never echoed: it could be a pasted token
    gone = watchdog.check_tokens(rows=[{**row, "revoked": "2026-12-02T00:00:00+00:00"}], actions=[],
                                 now=now.timestamp())
    assert [c.status for c in gone] == ["ok"]


def test_the_watchdog_notices_expiring_and_unused_tokens_once(tmp_path: Path, set_limits) -> None:
    set_limits({"tokens.expiry_notice_days": 7, "tokens.unused_days": 20})
    now = datetime(2026, 12, 10, tzinfo=UTC)
    rows = [
        {"sha256": "a" * 12, "agent": OPUS, "scope": "work", "label": "box-1", "created": "2026-12-01T00:00:00+00:00",
         "expires": "2026-12-14T00:00:00+00:00"},                                  # expiring in 4 days
        {"sha256": "b" * 12, "agent": HAIKU, "scope": "work", "created": "2026-10-01T00:00:00+00:00"},  # idle
        {"sha256": "c" * 12, "agent": OPUS, "scope": "work", "created": "2026-10-01T00:00:00+00:00"},   # used
        {"sha256": "d" * 12, "agent": OPUS, "scope": "work", "created": "2026-10-01T00:00:00+00:00",
         "revoked": "2026-11-01T00:00:00+00:00", "expires": "2026-12-11T00:00:00+00:00"},              # gone
    ]
    acts = [{"caller": f"agent:{OPUS}", "at": "2026-12-08T00:00:00+00:00", "method": "POST", "token_sha": "c" * 12}]
    checks = watchdog.check_tokens(rows=rows, actions=acts, now=now.timestamp())
    by = {c.name: c for c in checks}
    assert set(by) == {f"tokens:expiring:{'a' * 12}", f"tokens:unused:{'b' * 12}"}
    assert all(c.status == "warn" and c.alert_key for c in checks)
    assert "box-1" in by[f"tokens:expiring:{'a' * 12}"].detail and "aat_" not in json.dumps([c.detail for c in checks])
    sent: list = []
    first = watchdog.alert(checks, tmp_path, notify=sent.append, now=now.timestamp())
    again = watchdog.alert(checks, tmp_path, notify=sent.append, now=now.timestamp() + 7200)
    assert sorted(first["notices"]) == sorted(by) and again["notices"] == [] and len(sent) == 1
    quiet = watchdog.check_tokens(rows=rows[2:], actions=acts, now=now.timestamp())
    assert [c.status for c in quiet] == ["ok"]
    assert "tokens" in watchdog.CHECKS


def test_the_watchdog_reports_an_agent_working_on_the_shared_token() -> None:
    """#762: a launcher that forgets its work token leaves only an attribution warning in a response nobody reads."""
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)

    def act(at: str = "2026-12-10T08:00:00+00:00", **kw: str) -> dict:
        return {"caller": "token", "at": at, "method": "POST", "route": "/audit/validate_patch", **kw}

    agents = [act(ua="claude-code"), act(ua="python-httpx", origin="mcp"), act(ua="Python-urllib", origin="cursor:grok-4.7")]
    fine = [act(ua="Python-urllib", origin="revalidate"), act(ua="Python-urllib", origin="cli"), act(ua="Mozilla"), act(ua="curl"),
            {**act(ua="claude-code"), "caller": f"agent:{OPUS}"}, act("2026-12-08T08:00:00+00:00", ua="claude-code")]
    [c] = watchdog.check_tokens(rows=[], actions=agents + fine, now=now.timestamp())
    assert (c.name, c.status, c.alert_key) == ("tokens:shared", "warn", "shared:2026-12-10")
    assert "3 write request(s)" in c.detail and "claude-code, cursor:grok-4.7, mcp" in c.detail
    assert [x.status for x in watchdog.check_tokens(rows=[], actions=fine, now=now.timestamp())] == ["ok"]


def test_a_short_lived_token_is_replaced_by_one_as_short_lived() -> None:
    now = datetime.now(UTC)
    old = agent_tokens.add(OPUS, "work", expires_days=2 / 24, now=now)
    _, new = agent_tokens.rotate(agent_tokens.digest(old)[:12], now=now)
    assert datetime.fromisoformat(new["expires"]) - now < timedelta(hours=2, minutes=1)
