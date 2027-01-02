"""The host's own jobs' token (#310): revalidate, awaiting-evidence, the pack loop's own calls and the merge poll
send ``AI_AUDIT_JOB_TOKEN`` instead of the shared token. It is no agent (never credited), calls only its own routes,
never takes a pack, and never reaches an agent session."""
from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, api_app, api_core, pack_loop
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
    return TestClient(api_app.app, raise_server_exceptions=False)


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
    assert r.json()["attribution"] == {"agent": "", "caller": "job:host:jobs", "warning": api_core.JOB_NO_AGENT_NOTE}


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
    agent_tokens.warn_job_fallback.cache_clear()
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

        def read(self, n: int = -1):
            return b"{}" if n is None or n < 0 else b"{}"[:n]

    def urlopen(req, timeout=None):
        sent.append(req.get_header("X-api-token"))
        return _Resp()

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    validate_client.api_poster("https://api.test", timeout_s=1)({"repo": "r"})
    validate_client.api_poster("https://api.test", timeout_s=1, origin="awaiting-evidence")({"repo": "r"})
    assert sent == ["aat_job", "aat_job"]


@pytest.mark.parametrize(("origin", "own", "job", "want"), [
    ("revalidate", "aat_mine", "aat_job", "aat_mine"),
    ("revalidate", "aat_mine", "", "aat_mine"),  # a worktree without .env: only the shared token is around
    ("revalidate", " ", "aat_job", "aat_job"),  # set but blank is not a token
    ("awaiting-evidence", "aat_mine", "aat_job", "aat_job"),  # another agent's PR: never credited to this session
])
def test_an_agent_sessions_revalidate_sends_its_own_token(monkeypatch, origin, own, job, want) -> None:
    """A refusal of the session's token is raised: nothing is sent again with the job's token or the shared one."""
    import io
    import urllib.error

    from auditor import http_open, validate_client

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setenv(agent_tokens.JOB_ENV_VAR, job)
    monkeypatch.setenv(agent_tokens.ENV_VAR, own)
    sent = []

    def refuse(req, timeout=None):
        sent.append(req.get_header("X-api-token"))
        raise urllib.error.HTTPError(req.full_url, 401, "refused", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(http_open, "urlopen", refuse)
    with pytest.raises(urllib.error.HTTPError):
        validate_client.api_poster("https://api.test", timeout_s=1, origin=origin)({"repo": "r"})
    assert sent == [want]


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

        def read(self, n: int = -1):
            data = json.dumps({"ok": True}).encode()
            return data if n is None or n < 0 else data[:n]

    def urlopen(req, timeout=None):
        sent.append(req.get_header("X-api-token"))
        return _Resp()

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    assert cli._post_merge_refresh("https://api.test", {"repo": "r"}, job=job) == {"ok": True}
    assert sent == [want]


_SHARED_READ = re.compile(r"""(getenv\(|environ\.get\(|environ\[)\s*["']AI_AUDIT_API_TOKEN["']""")
_MERGE_POLL_HEADER = re.compile(r"""args\.command\s*==\s*(['"])merge-poll\1""")
_NEXT_BRANCH = re.compile(r"\n[ \t]*(?:elif\b|else\s*:)")


def _is_merge_poll_test(test: ast.AST) -> bool:
    return (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1 and isinstance(test.comparators[0], ast.Constant)
            and test.comparators[0].value == "merge-poll"
            and isinstance(test.left, ast.Attribute) and test.left.attr == "command"
            and isinstance(test.left.value, ast.Name) and test.left.value.id == "args")


def _merge_poll_block(text: str) -> str:
    """Body of the merge-poll command branch.

    ``str.index("elif args.command")`` raises ValueError when that branch is last or is followed by
    ``else:``. Parse the branch when the text is a module; otherwise cut at the next ``elif``/``else``
    and, if neither exists, use the rest of the text. A missing branch is an assertion, not ValueError.
    """
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        lines = text.splitlines(keepends=True)
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and node.body and _is_merge_poll_test(node.test):
                start, end = node.body[0].lineno - 1, node.body[-1].end_lineno
                return "".join(lines[start:end])
    match = _MERGE_POLL_HEADER.search(text)
    assert match, 'no merge-poll branch (expected args.command == "merge-poll")'
    rest = text[match.end():]
    nxt = _NEXT_BRANCH.search(rest)
    return rest[:nxt.start()] if nxt else rest


def test_the_hosts_jobs_never_read_the_shared_token_themselves() -> None:
    """Every job reads its token through agent_tokens.job_token(), so moving it off the shared one is one place."""
    for rel in ("auditor/validate_client.py", "auditor/pack_loop.py", "auditor/revalidate.py",
                "auditor/awaiting_evidence.py", "auditor/merge_poll.py"):
        assert not _SHARED_READ.search((ROOT / rel).read_text(encoding="utf-8")), rel
    text = (ROOT / "cli.py").read_text(encoding="utf-8")
    # every call parsed, so a nested call before the token argument can't cut the match short
    apis = [node for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "pack_loop.Api"]
    assert apis and all(any(ast.unparse(a).endswith("job_token()") for a in node.args) for node in apis), \
        [ast.unparse(node) for node in apis]
    poll = _merge_poll_block(text)
    assert "_post_merge_refresh(" in poll, "merge-poll block should call _post_merge_refresh"
    assert "job=True" in poll, "merge-poll block should pass the job token"


def test_merge_poll_block_does_not_raise_when_no_following_elif() -> None:
    """Last branch, ``else:``, or a nested ``elif`` must yield the merge-poll body, not ValueError."""
    body = "    _post_merge_refresh(job=True)\n"
    header = 'elif args.command == "merge-poll":\n'
    # Not a module, so ast cannot parse it: the text fallback must not require a following elif.
    last = _merge_poll_block(header + body)
    assert "_post_merge_refresh(" in last and "job=True" in last
    after_else = _merge_poll_block(header + body + "else:\n    missing = True\n")
    assert "job=True" in after_else and "missing" not in after_else
    module = (
        "def main(args):\n"
        "    if args.command == \"merge-poll\":\n"
        "        note = \"elif args.command\"\n"
        "        if False:\n"
        "            pass\n"
        "        elif args.command == \"nope\":\n"
        "            skipped = True\n"
        "        _post_merge_refresh(job=True)\n"
    )
    parsed = _merge_poll_block(module)
    assert "job=True" in parsed and "skipped" in parsed
    cut = _merge_poll_block(module + "    else:\n        missing = True\n")
    assert "job=True" in cut and "missing" not in cut
    later = _merge_poll_block(
        module + "    elif args.command == \"later\":\n        _post_merge_refresh(job=False)\n")
    assert "job=True" in later and "job=False" not in later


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


def test_a_job_validation_attempt_names_the_job_not_the_bodys_agent(tmp_path: Path, monkeypatch) -> None:
    """The body's ``agent`` is the caller's claim: on the job token the attempt names the job, never a model."""
    from tests.test_agent_pack import PATCH, _validate_setup

    out = _validate_setup(tmp_path, monkeypatch, passed=False)
    write_pack(_mk_pack("pack-fixme"), out)
    rebuild_index(out)
    job = agent_tokens.add(agent_tokens.JOB_AGENT, "work")
    r = TestClient(api_app.app).post("/audit/validate_patch", headers=_h(job), json={
        "repo": "argus-cortex", "patch": PATCH, "pack_id": "pack-fixme", "agent": "claude-code:claude-opus-5.5"})
    assert r.status_code == 200, r.text
    [attempt] = load_pack(out, "pack-fixme")["verification"]["attempts"]
    assert attempt["agent"] == agent_tokens.JOB_AGENT
