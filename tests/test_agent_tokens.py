"""Per-agent API tokens (#270): the server decides who an agent is and what it may do, and can cut one off."""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, audit_api
from auditor.agent_pack import load_pack, rebuild_index, write_pack
from tests.test_agent_pack import _mk_pack

SHARED = "shared-" + "t" * 25


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def _h(token: str) -> dict[str, str]:
    return {"X-API-Token": token}


def test_the_file_keeps_hashes_only_and_list_shows_none() -> None:
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work", note="test")
    text = agent_tokens.path().read_text()
    assert tok.startswith("aat_") and tok not in text and agent_tokens.digest(tok) in text
    assert oct(agent_tokens.path().stat().st_mode & 0o777) == "0o600"
    [row] = agent_tokens.listing()
    assert row["agent"] == "claude-code:claude-opus-5.5" and len(row["sha256"]) == 12 and tok not in str(row)
    with pytest.raises(ValueError):
        agent_tokens.add("not an agent/id", "work")
    with pytest.raises(ValueError):
        agent_tokens.add("cursor", "root")


def test_the_token_file_is_never_published_wider_than_0600(monkeypatch) -> None:
    # pack-ai-code-auditor-238858093c: the store was renamed into place at the umask's mode (0644) and only then
    # chmodded, so the token hashes were world-readable in between, and for good if the process died there.
    import auditor.fsutil as fsutil
    modes: list[str] = []
    real_replace = fsutil.os.replace

    def replace(src, dst):
        modes.append(oct(os.stat(src).st_mode & 0o777))
        real_replace(src, dst)

    monkeypatch.setattr(fsutil.os, "replace", replace)
    old = os.umask(0o022)
    try:
        agent_tokens.add("claude-code:claude-opus-5.5", "work", note="test")
    finally:
        os.umask(old)
    assert modes == ["0o600"]


def test_a_revoked_or_expired_token_is_refused_at_once(api: TestClient, tmp_path: Path) -> None:
    tok = agent_tokens.add("cursor", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "claimed"}).status_code == 200
    assert agent_tokens.revoke(agent="cursor") == 1
    r = api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "open"})
    assert r.status_code == 401 and "revoked" in r.json()["detail"]

    old = agent_tokens.add("codex", "work", expires_days=1, now=datetime.now(UTC) - timedelta(days=2))
    r = api.post("/audit/packs/pack-a/status", headers=_h(old), json={"status": "open"})
    assert r.status_code == 401 and "expired" in r.json()["detail"]
    assert load_pack(tmp_path, "pack-a")["status"] == "claimed"


def test_a_work_token_cant_decide_force_or_override(api: TestClient) -> None:
    tok = agent_tokens.add("cursor", "work")
    r = api.post("/audit/cycles/c1/decision", headers=_h(tok), json={"decision": "approve", "note": "x" * 30})
    assert r.status_code == 403 and "scope 'work'" in r.json()["detail"]
    for body in ({"status": "claimed", "force": True},
                 {"status": "resolved", "override_reason": "fixed on dev by a person, see abc123"}):
        r = api.post("/audit/packs/pack-a/status", headers=_h(tok), json=body)
        assert r.status_code == 403, body
    read = agent_tokens.add("reader", "read")
    assert api.post("/audit/packs/pack-a/status", headers=_h(read), json={"status": "claimed"}).status_code == 403
    admin = agent_tokens.add("person", "admin")
    r = api.post("/audit/packs/pack-a/status", headers=_h(admin), json={"status": "claimed", "force": True})
    assert r.status_code == 200


def test_changes_record_the_tokens_agent_never_the_requests(api: TestClient, tmp_path: Path) -> None:
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "claimed"}).status_code == 200
    assert load_pack(tmp_path, "pack-a")["status_history"][-1]["agent"] == "claude-code:claude-opus-5.5"
    r = api.post("/audit/packs/pack-a/feedback", headers=_h(tok),
                 json={"category": "blocked_by_env", "message": "no database in the sandbox", "agent": "spoofed:x"})
    assert r.status_code == 200
    fb = str(load_pack(tmp_path, "pack-a").get("feedback") or "") + str(r.json())
    assert "spoofed" not in fb
    assert action_log.read()[-1]["caller"] == "agent:claude-code:claude-opus-5.5"


def test_the_attempt_takes_the_tokens_agent(tmp_path: Path, monkeypatch) -> None:
    """validate_patch's attempt record reads action_log.agent() before the request's own claim.

    The body's ``agent`` is the caller's claim. A per-agent token's agent wins; with none (the shared
    token), the claim is what is kept. The job token's case is test_job_token.
    """
    from tests.test_agent_pack import PATCH, _validate_setup

    out = _validate_setup(tmp_path, monkeypatch, passed=False)
    write_pack(_mk_pack("pack-fixme"), out)
    rebuild_index(out)
    client = TestClient(audit_api.app)
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    body = {"repo": "argus-cortex", "patch": PATCH, "pack_id": "pack-fixme", "agent": "cursor"}
    r = client.post("/audit/validate_patch", headers=_h(tok), json=body)
    assert r.status_code == 200, r.text
    [attempt] = load_pack(out, "pack-fixme")["verification"]["attempts"]
    assert attempt["agent"] == "claude-code:claude-opus-5.5"
    assert "cursor" not in str(attempt)

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    r = client.post("/audit/validate_patch", headers=_h(SHARED), json={**body, "agent": "codex"})
    assert r.status_code == 200, r.text
    assert load_pack(out, "pack-fixme")["verification"]["attempts"][-1]["agent"] == "codex"


def test_the_shared_token_stays_admin_and_an_unknown_token_is_refused(api: TestClient) -> None:
    agent_tokens.add("cursor", "work")
    r = api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open", "force": True})
    assert r.status_code == 200
    assert api.post("/audit/packs/pack-a/status", headers=_h("aat_unknown"), json={"status": "open"}).status_code == 401


def test_the_audit_log_tells_the_shared_token_from_an_agents(api: TestClient) -> None:
    tok = agent_tokens.add("cursor", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open"}).status_code == 200
    assert api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "open"}).status_code == 200
    assert [r["caller"] for r in action_log.read()[-2:]] == ["token", "agent:cursor"]


def test_the_shared_token_can_be_refused_on_work_routes_but_is_not_by_default(api: TestClient, request: pytest.FixtureRequest) -> None:
    tok = agent_tokens.add("cursor", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open"}).status_code == 200
    flags = audit_api.app.state
    # put back by hand: monkeypatch's undo deletes an attribute of a Starlette State rather than restoring it
    request.addfinalizer(lambda was=flags.refuse_shared_on_work_routes: setattr(flags, "refuse_shared_on_work_routes", was))
    flags.refuse_shared_on_work_routes = True
    r = api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open"})
    assert r.status_code == 403 and "AI_AUDIT_AGENT_TOKEN" in r.json()["detail"]
    assert api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "open"}).status_code == 200


@pytest.mark.parametrize("status", ["claimed", "in_progress"])
@pytest.mark.parametrize("force", [False, True])
def test_the_shared_token_never_takes_a_pack_whatever_the_flag(api: TestClient, status: str, force: bool) -> None:
    """A claim on the shared token credits nobody: refused with the way on, flag off, forced or not. An agent's own
    token takes the pack, and the shared token can still release it."""
    assert audit_api.app.state.refuse_shared_on_work_routes is False
    r = api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": status, "force": force})
    assert r.status_code == 403 and "AI_AUDIT_AGENT_TOKEN" in r.json()["detail"]
    assert action_log.read()[-1]["detail"]["refusal"] == "shared_token_claim"
    tok = agent_tokens.add("cursor", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": status}).status_code == 200
    assert api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open"}).status_code == 200


@pytest.mark.parametrize(("value", "out"), [("", "False"), ("0", "False"), ("1", "True"), ("Yes", "True"), ("enabled", None)])
def test_the_flag_that_refuses_it_is_read_at_startup_and_a_typo_stops_the_api(value: str, out: str | None) -> None:
    """#952: a mistyped value read as off, so the protection someone had set was silently missing."""
    code = "from auditor.audit_api import app; print(app.state.refuse_shared_on_work_routes)"
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False,
                       cwd=Path(__file__).parents[1], env={**os.environ, audit_api.REFUSE_SHARED_ON_WORK_ROUTES: value})
    if out is None:
        assert p.returncode != 0 and audit_api.REFUSE_SHARED_ON_WORK_ROUTES in p.stderr and "enabled" in p.stderr
    else:
        assert p.returncode == 0 and p.stdout.strip().splitlines()[-1] == out, p.stderr


def test_a_session_token_is_work_scoped_kept_0600_reused_and_replaced_once_dead() -> None:
    now = datetime.now(UTC)
    tok = agent_tokens.session_token("claude-code:claude-haiku-5.5", now=now)
    assert agent_tokens.resolve(tok) == agent_tokens.Grant("claude-code:claude-haiku-5.5", "work")
    store = agent_tokens.session_store_path()
    assert oct(store.stat().st_mode & 0o777) == "0o600" and oct(store.parent.stat().st_mode & 0o777) == "0o700"
    assert store.parent != agent_tokens.path().parent  # never in the directory the API container mounts
    assert tok not in agent_tokens.path().read_text()  # the API's file keeps its hash only
    assert agent_tokens.session_token("claude-code:claude-haiku-5.5", now=now) == tok
    agent_tokens.revoke(sha_prefix=agent_tokens.digest(tok))
    fresh = agent_tokens.session_token("claude-code:claude-haiku-5.5", now=now)
    assert fresh != tok and agent_tokens.resolve(fresh).scope == "work"
    # one expiring within a day is replaced, and the old one revoked
    later = now + timedelta(days=agent_tokens.SESSION_EXPIRES_DAYS) - timedelta(hours=12)
    newer = agent_tokens.session_token("claude-code:claude-haiku-5.5", now=later)
    assert newer != fresh
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve(fresh)


def test_a_session_token_that_cannot_be_stored_is_revoked(monkeypatch) -> None:
    """pack-ai-code-auditor-63a318b104: each failed write left one more live token that no store named."""
    write = agent_tokens.atomic_write_text

    def full_disk(path, *a, **kw):
        if path == agent_tokens.session_store_path():
            raise OSError("no space left on device")
        write(path, *a, **kw)

    monkeypatch.setattr(agent_tokens, "atomic_write_text", full_disk)
    with pytest.raises(OSError, match="no space left"):
        agent_tokens.session_token("claude-code:claude-haiku-5.5")
    (row,) = agent_tokens.listing()
    assert row.get("revoked")


def test_agent_tokens_alone_turn_auth_on(tmp_path: Path, monkeypatch) -> None:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    c = TestClient(audit_api.app)
    assert c.post("/audit/packs/pack-a/status", json={"status": "claimed"}).status_code == 200  # no auth configured
    agent_tokens.add("cursor", "work")
    assert c.post("/audit/packs/pack-a/status", json={"status": "open"}).status_code == 401


@pytest.mark.parametrize("content", [
    b"\xff\xfe", b"- x\n", b"just text\n", b"tokens: {a: 1}\n", b"tokens: [oops]\n",
    b"tokens:\n- {agent: cursor, scope: work}\n- oops\n", b"token:\n- {agent: cursor, scope: work}\n",
], ids=["not utf-8", "a list", "a string", "tokens is a mapping", "no entry is a mapping", "one entry is not",
        "a misspelt key"])
def test_a_malformed_token_file_keeps_auth_on_and_is_never_written_over(content: bytes) -> None:
    """A store that isn't `tokens:` with a list of mappings refuses every agent token, as an unreadable one does; it
    doesn't count as "no tokens", and an edit leaves it for a person instead of dropping what it can't read."""
    p = agent_tokens.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    assert agent_tokens.configured() is True
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve("aat_x")
    with pytest.raises(ValueError):
        agent_tokens.add("cursor", "work")
    assert p.read_bytes() == content


@pytest.mark.parametrize("content", ["", "{}\n", "tokens:\n", "tokens: []\n"])
def test_an_empty_token_file_holds_no_tokens(content: str) -> None:
    p = agent_tokens.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    assert agent_tokens.configured() is False and agent_tokens.resolve("aat_x") is None
    assert agent_tokens.resolve(agent_tokens.add("cursor", "work")).agent == "cursor"


def test_an_unreadable_token_file_opens_nothing(api: TestClient) -> None:
    agent_tokens.path().parent.mkdir(parents=True, exist_ok=True)
    agent_tokens.path().write_text("tokens: [unclosed")
    r = api.post("/audit/packs/pack-a/status", headers=_h("aat_anything"), json={"status": "claimed"})
    assert r.status_code == 401


def test_a_token_file_that_cant_be_stat_keeps_auth_on(monkeypatch) -> None:
    """Only a missing file is "no tokens": one there but unreadable (stat refused) must not turn auth off."""
    class Unstattable:
        def stat(self) -> os.stat_result:
            raise PermissionError("denied")

    monkeypatch.setattr(agent_tokens, "path", Unstattable)
    assert agent_tokens.configured() is True
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve("aat_anything")


def test_expect_status_cant_take_over_a_held_claim(api: TestClient, tmp_path: Path) -> None:
    # pack-ai-code-auditor-138bc119a2: naming the holder's status in expect_status acted like force.
    first, second = agent_tokens.add("cursor", "work"), agent_tokens.add("codex", "work")
    assert api.post("/audit/packs/pack-a/status", headers=_h(first), json={"status": "claimed"}).status_code == 200
    for held in (["claimed"], ["claimed", "open"], ["in_progress"]):
        r = api.post("/audit/packs/pack-a/status", headers=_h(second),
                     json={"status": "claimed", "expect_status": held})
        assert r.status_code == 409, held
    # Narrowing still works: a claim that expects "open" on an open pack goes through.
    assert api.post("/audit/packs/pack-a/status", headers=_h(first), json={"status": "open"}).status_code == 200
    r = api.post("/audit/packs/pack-a/status", headers=_h(second), json={"status": "claimed", "expect_status": ["open"]})
    assert r.status_code == 200


NOTE = "a person checked this re-land against the revert's reason; it no longer applies"
NO_REPO = {"repo": "no-such-repo", "patch": "diff --git a/x b/x\n"}


def test_a_work_token_cant_send_a_reland_review(api: TestClient) -> None:
    # pack-ai-code-auditor-27b8554f41 / 922682eb20: reland_reviewed is a person's note, but any caller could send it.
    body = {**NO_REPO, "reland_reviewed": NOTE}
    tok = agent_tokens.add("cursor", "work")
    r = api.post("/audit/validate_patch", headers=_h(tok), json=body)
    assert r.status_code == 403 and "reland_reviewed" in r.json()["detail"], r.text
    # without the note the same token gets through to the repo lookup
    assert api.post("/audit/validate_patch", headers=_h(tok), json=NO_REPO).status_code == 404
    # a person: the shared token or an admin token
    assert api.post("/audit/validate_patch", headers=_h(SHARED), json=body).status_code == 404
    admin = agent_tokens.add("person", "admin")
    assert api.post("/audit/validate_patch", headers=_h(admin), json=body).status_code == 404


def test_a_short_reland_review_is_refused_not_held(api: TestClient) -> None:
    r = api.post("/audit/validate_patch", headers=_h(SHARED), json={**NO_REPO, "reland_reviewed": "ok, reviewed"})
    assert r.status_code == 422 and "reland_reviewed" in r.text, r.text


def test_a_status_change_says_which_agent_the_server_credits(api: TestClient) -> None:
    """#503: the status answer names the agent the server credits. A shared-token connection used to get
    no such signal, so the only later sign was autonomy/decide naming nobody."""
    tok = agent_tokens.add("cursor", "work")
    r = api.post("/audit/packs/pack-a/status", headers=_h(tok), json={"status": "claimed"})
    assert r.status_code == 200 and r.json()["attribution"] == {"agent": "cursor"}, r.text
    r = api.post("/audit/packs/pack-a/status", headers=_h(SHARED), json={"status": "open"})
    assert r.status_code == 200, r.text
    got = r.json()["attribution"]
    assert got["agent"] == "" and got["caller"] == "token" and "merge trust" in got["warning"]


def test_revoking_by_agent_matches_the_model_ids_dashed_form() -> None:
    # A person revoking by the API's model id (claude-opus-5-5) must cut off the token stored under the dotted
    # canonical id: a revoke that silently matches nothing leaves a compromised token live.
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work", note="test")
    assert agent_tokens.revoke(agent="claude-code:claude-opus-5-5") == 1
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve(tok)


@pytest.mark.parametrize("blank", [" ", "\t", "  \n"])
def test_a_blank_agent_is_refused_never_every_agent(blank: str) -> None:
    # `agent-token revoke --agent "$AGENT"` with AGENT a stray space must not read as "no agent filter" and cut off
    # every machine's token at once
    agents = ("claude-code:claude-opus-5.5", "codex")
    toks = [agent_tokens.add(agent, "work") for agent in agents]
    with pytest.raises(ValueError, match="name an agent"):
        agent_tokens.revoke(agent=blank)
    for token, agent in zip(toks, agents, strict=True):
        # A revoked token raises TokenRefused; a missing one returns None. Either must fail this.
        grant = agent_tokens.resolve(token)
        assert grant is not None and grant.agent == agent


def test_status_credit_file_has_no_workaround_comment() -> None:
    """The #503 credit gap is closed on the status route, so this file must not keep a comment that the
    workaround scan reads as holding that signal for a later check."""
    from auditor import workaround

    hits = workaround.scan("ai-code-auditor", Path(__file__).parents[1], ["tests/test_agent_tokens.py"])
    assert hits == [], [(h.line, h.title) for h in hits]


def test_suite_token_vars_covers_every_listed_model() -> None:
    """pack-ai-code-auditor-0b514ea726: SUITE_TOKEN_VARS is derived from LISTED_MODELS and suite_var keeps Claude matching scoped."""
    assert agent_tokens.SUITE_TOKEN_VARS == tuple(var for _, _, var in agent_tokens.LISTED_MODELS)
    for _, aid, var in agent_tokens.LISTED_MODELS:
        assert agent_tokens.suite_var(aid, "work") == var, aid
    assert agent_tokens.suite_var("claude-code:claude-7", "work") == "AUDIT_WORK_CLAUDE_CODE_CLAUDE_7"


def test_a_versioned_line_is_only_its_own_models() -> None:
    """Two Opus versions hold two lines: a model the list doesn't name gets its family's line, never the line of a
    version whose number happens to be in its id."""
    assert agent_tokens.suite_var("claude-code:claude-opus-5-6", "work") == "AUDIT_WORK_OPUS_5_6"  # either spelling
    assert agent_tokens.suite_var("claude-code:claude-sonnet-5-6", "work") == "AUDIT_WORK_SONNET_5_6"
    assert agent_tokens.suite_var("claude-code:claude-opus-5-5", "work") == "AUDIT_WORK_OPUS"
    for unlisted, var in (("claude-code:claude-sonnet-4.6", "AUDIT_WORK_SONNET"),
                          ("claude-code:claude-haiku-4.6", "AUDIT_WORK_HAIKU"),
                          ("claude-code:claude-opus-6", "AUDIT_WORK_OPUS"),
                          ("claude-code:claude-sonnet-4-20250614", "AUDIT_WORK_SONNET")):
        assert agent_tokens.suite_var(unlisted, "work") == var, unlisted


def test_revoking_by_label_is_stripped_like_the_agent_filter() -> None:
    # A label from a CLI argument with stray spaces must still cut off its token; a blank label is no filter and
    # is refused, never a silent no-op that revokes nothing.
    tok = agent_tokens.add("claude-code:claude-haiku-5.5", "work", label="box-a")
    with pytest.raises(ValueError, match="name an agent"):
        agent_tokens.revoke(label="  ")
    # a blank label with an agent is refused too, and must not revoke that agent's other live token
    other = agent_tokens.add("claude-code:claude-haiku-5.5", "work", label="box-b")
    with pytest.raises(ValueError, match="blank label"):
        agent_tokens.revoke(agent="claude-code:claude-haiku-5.5", label="  ")
    assert agent_tokens.resolve(tok).agent == "claude-code:claude-haiku-5.5"
    assert agent_tokens.resolve(other).agent == "claude-code:claude-haiku-5.5"
    assert agent_tokens.revoke(label=" box-a ") == 1
    with pytest.raises(agent_tokens.TokenRefused):
        agent_tokens.resolve(tok)


@pytest.mark.parametrize("days", [float("nan"), float("inf"), 1e12])
def test_a_non_finite_or_huge_expiry_is_refused_as_value_error(days: float) -> None:
    with pytest.raises(ValueError, match="expires_days"):
        agent_tokens.add("claude-code:claude-opus-5.5", "work", expires_days=days)
    assert not agent_tokens.path().exists() or agent_tokens.listing() == []


def test_resolve_normalises_a_naive_caller_datetime() -> None:
    """A caller-supplied naive now used to raise TypeError against the aware expiry, so auth 500'd instead of
    granting or refusing cleanly. A zone-less clock is UTC, the same as the stamps the file stores."""
    issued = datetime(2026, 6, 1, 12, tzinfo=UTC)
    tok = agent_tokens.add("cursor", "work", expires_days=2, now=issued)
    assert agent_tokens.resolve(tok, now=datetime(2026, 6, 2, 12)) == agent_tokens.Grant("cursor", "work")
    with pytest.raises(agent_tokens.TokenRefused, match="expired"):
        agent_tokens.resolve(tok, now=datetime(2026, 6, 4, 12))


def test_a_write_that_names_another_agent_than_its_token_is_refused(api: TestClient, tmp_path: Path) -> None:
    """One settings file serves every model a person runs, so an Opus 5.6 session claimed packs as Opus 5.5."""
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")

    def claim(token: str, *said: str):
        return api.post("/audit/packs/pack-a/status", json={"status": "claimed"},
                        headers=_h(token) | {agent_tokens.AGENT_HEADER: s for s in said})

    for said in ("claude-code:claude-opus-5.6", "<your listed agent id>", ""):  # another's, not filled in, blank
        r = claim(tok, said)
        assert r.status_code == 403 and "claude-code:claude-opus-5.5's" in r.json()["detail"], said
        assert tok not in r.text
        assert load_pack(tmp_path, "pack-a")["status"] == "open", said
        # with the right token and no name filled in, the advice is to fill it in, not to change the token
        assert ("doesn't name an agent" in r.json()["detail"]) is (said != "claude-code:claude-opus-5.6"), said
    r = claim(tok, "claude-code:claude-opus-5-5")  # the model id's dashed form is the same agent
    assert r.status_code == 200 and r.json()["attribution"]["agent"] == "claude-code:claude-opus-5.5"


def test_the_agent_header_is_optional_and_never_grants_or_credits(api: TestClient) -> None:
    tok = agent_tokens.add("claude-code:claude-opus-5.5", "work")
    said = {agent_tokens.AGENT_HEADER: "claude-code:claude-opus-5.5"}
    url, body = "/audit/packs/pack-a/status", {"status": "claimed"}
    assert api.post(url, headers=said, json=body).status_code == 401  # a name is no credential
    r = api.post(url, headers=_h(SHARED) | said, json={"status": "wontfix", "note": "a person's call"})
    assert r.status_code == 200 and r.json()["attribution"]["agent"] == ""  # nor credit for the shared token
    api.post(url, headers=_h(SHARED), json={"status": "open"})
    assert api.post(url, headers=_h(tok), json=body).status_code == 200  # an older client sends none
