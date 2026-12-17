"""The host's own jobs' token (#310): revalidate, awaiting-evidence, the pack loop's own calls and the merge poll
send ``AI_AUDIT_JOB_TOKEN`` instead of the shared token. It is no agent (never credited), calls only its own routes,
never takes a pack, and never reaches an agent session."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, audit_api, pack_loop
from auditor.agent_pack import load_pack, rebuild_index, write_pack
from tests.test_agent_pack import _mk_pack

SHARED = "shared-" + "t" * 25
ROOT = Path(__file__).parents[1]


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def _h(token: str) -> dict[str, str]:
    return {"X-API-Token": token}


def test_the_job_token_is_logged_as_the_job_and_credits_no_agent(api: TestClient, tmp_path: Path) -> None:
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    status = load_pack(tmp_path, "pack-a")["status"]
    r = api.post("/audit/packs/pack-a/status", headers=_h(job),
                 json={"status": "open", "expect_status": [status], "note": "release"})
    assert r.status_code == 200, r.text
    row = action_log.read()[-1]
    assert row["caller"] == "job:host:jobs" and not row.get("agent")
    assert row.get("token_sha") == agent_tokens.digest(job)[:agent_tokens.SHA_SHOWN]
    assert r.json()["attribution"] == {"agent": "", "caller": "job:host:jobs", "warning": audit_api.JOB_NO_AGENT_NOTE}


@pytest.mark.parametrize(("status", "refusal"), [("claimed", "job_token_claim"), ("in_progress", "job_token_claim"),
                                                  ("wontfix", "job_token_status"), ("obsolete", "job_token_status"),
                                                  ("unverified", "job_token_status"), ("resolved", "job_token_status")])
def test_the_job_token_only_releases_a_claim(api: TestClient, tmp_path: Path, status: str, refusal: str) -> None:
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    r = api.post("/audit/packs/pack-a/status", headers=_h(job), json={"status": status, "expect_status": ["open"]})
    assert r.status_code == 403 and "only releases a claim" in r.json()["detail"]
    assert action_log.read()[-1]["detail"]["refusal"] == refusal
    assert load_pack(tmp_path, "pack-a")["status"] != status
    # a release without compare-and-set is refused too: the loop always names the status it saw
    r = api.post("/audit/packs/pack-a/status", headers=_h(job), json={"status": "open"})
    assert r.status_code == 403


def test_the_job_token_cant_force_or_override(api: TestClient) -> None:
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    r = api.post("/audit/packs/pack-a/status", headers=_h(job),
                 json={"status": "open", "expect_status": ["open"], "force": True})
    assert r.status_code == 403


@pytest.mark.parametrize(("method", "route"), sorted(agent_tokens.WORK_ROUTES - agent_tokens.JOB_ROUTES))
def test_the_job_token_calls_only_its_own_routes(method: str, route: str) -> None:
    grant = agent_tokens.Grant(agent_tokens.JOB_AGENT, "work")
    assert not agent_tokens.allows(grant, method, route)
    assert all(agent_tokens.allows(grant, m, r) for m, r in agent_tokens.JOB_ROUTES)
    # a hand-edited file giving the job admin scope still holds it to its routes
    assert not agent_tokens.allows(agent_tokens.Grant(agent_tokens.JOB_AGENT, "admin"), "POST", "/audit/autonomy/merge")


def test_the_job_token_is_refused_off_its_routes_over_http(api: TestClient) -> None:
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    r = api.post("/audit/prs/opened", headers=_h(job), json={"repo": "ai-code-auditor", "pr": 1})
    assert r.status_code == 403
    assert action_log.read()[-1]["detail"]["refusal"] == "scope_denied"


@pytest.mark.parametrize("scope", ["read", "admin"])
def test_the_job_token_is_issued_at_work_scope_only(scope: str) -> None:
    with pytest.raises(ValueError, match="work scope only"):
        agent_tokens.add(agent_tokens.JOB_AGENT, scope)


def test_the_job_is_not_refused_as_an_unlisted_model_nor_reported_as_one() -> None:
    agent_tokens.check_listed(agent_tokens.JOB_AGENT, "work")  # no ValueError
    agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    assert all(agent != agent_tokens.JOB_AGENT for agent, _ in agent_tokens.unlisted_holders())


def test_job_token_prefers_its_own_and_falls_back_to_the_shared_one_with_a_warning(monkeypatch, caplog) -> None:
    monkeypatch.setattr(agent_tokens, "_job_fallback_warned", False)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv(agent_tokens.JOB_ENV_VAR, "aat_job")
    with caplog.at_level(logging.WARNING, logger="auditor.agent_tokens"):
        assert agent_tokens.job_token() == "aat_job"
    assert not caplog.records
    monkeypatch.delenv(agent_tokens.JOB_ENV_VAR)
    with caplog.at_level(logging.WARNING, logger="auditor.agent_tokens"):
        assert agent_tokens.job_token() == SHARED
        assert agent_tokens.job_token() == SHARED
    assert len(caplog.records) == 1 and agent_tokens.JOB_ENV_VAR in caplog.records[0].getMessage()
    assert SHARED not in caplog.text
    monkeypatch.delenv("AI_AUDIT_API_TOKEN")
    assert agent_tokens.job_token() == ""


def test_revalidate_and_awaiting_evidence_send_the_job_token(monkeypatch) -> None:
    from auditor import http_open, validate_client

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv(agent_tokens.JOB_ENV_VAR, "aat_job")
    sent = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout=None):
        sent.append(req.get_header("X-api-token"))
        return _Resp()

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    validate_client.api_poster("http://api.test", timeout_s=1)({"repo": "r"})
    validate_client.api_poster("http://api.test", timeout_s=1, origin="awaiting-evidence")({"repo": "r"})
    assert sent == ["aat_job", "aat_job"]


@pytest.mark.parametrize(("job", "want"), [(True, "aat_job"), (False, SHARED)])
def test_merge_poll_sends_the_job_token_and_a_persons_merge_refresh_the_shared_one(monkeypatch, job, want) -> None:
    import cli
    from auditor import http_open

    monkeypatch.setenv(agent_tokens.JOB_ENV_VAR, "aat_job")
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    sent = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"ok": True}).encode()

    def urlopen(req, timeout=None):
        sent.append(req.get_header("X-api-token"))
        return _Resp()

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    assert cli._post_merge_refresh("http://api.test", {"repo": "r"}, job=job) == {"ok": True}
    assert sent == [want]


_SHARED_READ = re.compile(r"""(getenv\(|environ\.get\(|environ\[)\s*["']AI_AUDIT_API_TOKEN["']""")


def test_the_hosts_jobs_never_read_the_shared_token_themselves() -> None:
    """Every job reads its token through agent_tokens.job_token(), so moving it off the shared one is one place."""
    for rel in ("auditor/validate_client.py", "auditor/pack_loop.py", "auditor/revalidate.py",
                "auditor/awaiting_evidence.py", "auditor/merge_poll.py"):
        assert not _SHARED_READ.search((ROOT / rel).read_text(encoding="utf-8")), rel
    text = (ROOT / "cli.py").read_text(encoding="utf-8")
    apis = re.findall(r"pack_loop\.Api\(([^)]*\))", text)
    assert apis and all("job_token()" in a for a in apis), apis
    poll = text[text.index('args.command == "merge-poll"'):]
    poll = poll[:poll.index("elif args.command")]
    assert "_post_merge_refresh(" in poll and "job=True" in poll


def test_an_agent_session_never_gets_the_job_token(tmp_path: Path, monkeypatch) -> None:
    assert agent_tokens.JOB_ENV_VAR in agent_tokens.SHARED_SECRET_VARS
    env = pack_loop.session_env(base={agent_tokens.JOB_ENV_VAR: "aat_job", "PATH": "/bin"}, agent_token="aat_agent")
    assert agent_tokens.JOB_ENV_VAR not in env
    _, settings = pack_loop.session_settings("claude-code:claude-sonnet-5.5")
    assert json.loads(settings.read_text())["env"][agent_tokens.JOB_ENV_VAR] == ""


def test_the_job_is_no_model_where_tokens_are_listed(monkeypatch) -> None:
    from auditor import agent_usage, watchdog

    agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    agent_tokens.add("cursor", "work")
    assert agent_tokens.suite_var(agent_tokens.JOB_AGENT, "work") == agent_tokens.JOB_ENV_VAR
    assert agent_tokens.suite_file(agent_tokens.JOB_AGENT) != agent_tokens.SUITE_FILE
    assert agent_tokens.suite_file("cursor") == agent_tokens.SUITE_FILE
    assert agent_tokens.JOB_AGENT not in agent_usage.known_agents() and "cursor" in agent_usage.known_agents()
    assert all("jobs" != m for _, m in watchdog.agent_models(0))
    assert "jobs" not in agent_tokens.model_choices()
    assert "host" not in agent_tokens.report()["issue"]["tools"]


@pytest.mark.parametrize(("caller", "agent", "want"), [
    ("job:host:jobs", "", agent_tokens.JOB_AGENT),
    ("agent:cursor", "cursor", "cursor"),
    ("token", "", "claude-code:claude-opus-5.5"),  # the shared token keeps today's behaviour
])
def test_a_job_validation_attempt_names_the_job_not_the_bodys_agent(api: TestClient, monkeypatch, caller, agent,
                                                                     want) -> None:
    """The body's ``agent`` is the caller's claim: on the job token the attempt names the job, never a model."""
    from auditor import agent_pack

    recorded = []
    monkeypatch.setattr(agent_pack, "record_validation_attempt", lambda _o, _pid, att: recorded.append(att))
    req = audit_api._ValidatePatchRequest(repo="ai-code-auditor", patch="x", pack_ids=["pack-a"],
                                          agent="claude-code:claude-opus-5.5")
    monkeypatch.setattr(audit_api, "_load_pack_for_repo", lambda *_a, **_k: ({"id": "pack-a"}, None))
    _, tok = action_log.new_request()
    try:
        action_log.set_caller(caller, agent=agent)
        audit_api._record_attempts(req, {"passed": False}, [{"pack": {"id": "pack-a"}}])
    finally:
        action_log.end_request(tok)
    assert [a["agent"] for a in recorded] == [want]
