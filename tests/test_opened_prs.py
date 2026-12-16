"""Who opened a PR (#1022): the token's agent, the first record kept, nothing of it read by merge trust."""
from __future__ import annotations

import inspect
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, audit_api, opened_prs

HEAD = "ab" * 20
OTHER = "cd" * 20
OPUS = "claude-code:claude-opus-5.5"
GROK = "cursor:grok-4.7"
SHARED = "shared-" + "t" * 25


def _forge(head: str = HEAD, *, pack_backed: bool = False) -> opened_prs.ForgePr:
    return opened_prs.ForgePr(head=head, pack_backed=pack_backed)


def _token(agent: str, scope: str = "work") -> str:
    return agent_tokens.add(agent, scope)


def _post(client: TestClient, token: str, body: dict | None = None):
    return client.post("/audit/prs/opened", json=body if body is not None else {"repo": "lantern", "pr": 7},
                       headers={"X-API-Token": token})


# ── the forge ────────────────────────────────────────────────────────────────

def test_an_open_pr_into_dev_is_recorded_with_whether_a_pack_backs_it() -> None:
    feature = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": HEAD}, "body": "a feature"}
    assert opened_prs.judge(feature, ["Subject\n\nAgent: cursor:grok-4.7\n"]) == opened_prs.ForgePr(
        head=HEAD, pack_backed=False, opener=(GROK,))
    pack = {**feature, "body": "See\n\n| `pack-lantern-abc` | open |"}
    assert opened_prs.judge(pack, []).pack_backed is True
    commit = "Fix it\n\nPack: pack-lantern-abc\n"
    assert opened_prs.judge(feature, [commit]).pack_backed is True


@pytest.mark.parametrize("meta, messages", [
    ({"state": "closed", "base": {"ref": "dev"}, "head": {"sha": HEAD}}, []),
    ({"state": "open", "base": {"ref": "main"}, "head": {"sha": HEAD}}, []),
    ({"state": "open", "base": {"ref": "dev"}, "head": {"sha": "abc"}}, []),
])
def test_a_pr_that_is_not_open_against_dev_is_refused(meta: dict, messages: list) -> None:
    with pytest.raises(ValueError):
        opened_prs.judge(meta, messages)


def test_a_missing_pr_and_a_forge_error_are_different(monkeypatch) -> None:
    import http.client
    import io
    import urllib.error

    class Hub:
        def __init__(self, token: str) -> None:
            self.calls = 0

        def _call(self, method: str, path: str) -> dict:
            self.calls += 1
            raise urllib.error.HTTPError(path, 404, "gone", http.client.HTTPMessage(), io.BytesIO())

        def _pr_commits(self, slug: str, number: int) -> list:
            raise AssertionError("commits are not read after a 404")

    monkeypatch.setattr(opened_prs, "github_token", lambda: "t", raising=False)
    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "t")
    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", Hub)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "acme/lantern")
    with pytest.raises(LookupError):
        opened_prs.lookup("lantern", 7)
    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "")
    with pytest.raises(opened_prs.Unavailable):
        opened_prs.lookup("lantern", 7)


# ── the record ───────────────────────────────────────────────────────────────

def test_the_first_record_stands_and_a_second_call_only_appends(tmp_path: Path) -> None:
    first = opened_prs.register(tmp_path, agent=OPUS, repo="lantern", pr=7, head=HEAD, pack_backed=True)
    assert first["recorded"] is True and first["agent"] == OPUS
    line = (tmp_path / opened_prs.LOG_NAME).read_text(encoding="utf-8").splitlines()[0]
    second = opened_prs.register(tmp_path, agent=GROK, repo="lantern", pr=7, head=OTHER, pack_backed=False)
    text = (tmp_path / opened_prs.LOG_NAME).read_text(encoding="utf-8")
    assert text.splitlines()[0] == line
    assert second["recorded"] is False and second["agent"] == OPUS and second["head"] == HEAD
    assert second["attempt_logged"] is True and second["note"]
    assert opened_prs.records(tmp_path) == [opened_prs.records(tmp_path)[0]]
    listed = opened_prs.listing(tmp_path)
    assert listed["total"] == 1 and listed["attempts"] == 1 and listed["records"][0]["agent"] == OPUS


def test_a_torn_last_line_does_not_swallow_the_next_record(tmp_path: Path) -> None:
    (tmp_path / opened_prs.LOG_NAME).write_text('{"kind": "rec', encoding="utf-8")
    assert opened_prs.register(tmp_path, agent=OPUS, repo="lantern", pr=7, head=HEAD, pack_backed=False)["recorded"]
    assert [r["agent"] for r in opened_prs.records(tmp_path)] == [OPUS]


def test_two_callers_at_once_leave_one_record(tmp_path: Path) -> None:
    barrier = threading.Barrier(2)
    out: list[dict] = []

    def go(agent: str) -> None:
        barrier.wait()
        out.append(opened_prs.register(tmp_path, agent=agent, repo="lantern", pr=3, head=HEAD, pack_backed=False))

    threads = [threading.Thread(target=go, args=(a,)) for a in (OPUS, GROK)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r["recorded"] for r in out) == [False, True]
    assert len(opened_prs.records(tmp_path)) == 1
    assert opened_prs.listing(tmp_path)["attempts"] == 1


def test_a_quote_in_the_repo_never_reaches_the_instruction() -> None:
    with pytest.raises(ValueError):
        opened_prs.handoff("https://audit.example", "lantern'; rm", 7)
    got = opened_prs.handoff("https://audit.example", "lantern", 7)
    assert got["instruction"].startswith("Fetch your instructions")
    assert "POST https://audit.example/audit/prs/opened" in got["prompt"]
    assert got["repo"] == "lantern" and got["pr"] == 7


# ── the route ────────────────────────────────────────────────────────────────

@pytest.fixture
def api(client: TestClient, monkeypatch) -> TestClient:
    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: _forge(pack_backed=True))
    return client


def test_the_agent_is_the_tokens_and_a_shared_token_records_nothing(api: TestClient, tmp_path: Path,
                                                                    monkeypatch) -> None:
    """The body cannot name an agent, and the shared token writes no line."""
    src = inspect.getsource(audit_api.post_opened_pr)
    assert "body.agent" not in src and "request.agent" not in src
    assert "action_log.agent()" in src

    # auth is open and no token is configured: the call still names no agent
    assert api.post("/audit/prs/opened", json={"repo": "lantern", "pr": 7}).status_code == 403
    assert action_log.read()[-1]["detail"]["refusal"] == "no_agent_token"
    assert api.post("/audit/prs/opened", json={"repo": "lantern", "pr": 7, "agent": GROK}).status_code == 422

    called: list[str] = []
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: called.append(repo) or _forge(pack_backed=True))
    assert _post(api, SHARED).status_code == 403
    assert called == [] and not (tmp_path / opened_prs.LOG_NAME).exists()
    assert action_log.read()[-1]["detail"]["refusal"] == "shared_token_pr_open"

    tok = _token(GROK)
    saved = _post(api, tok).json()
    assert saved["recorded"] is True and saved["agent"] == GROK and saved["attribution"]["agent"] == GROK
    assert saved["head"] == HEAD and saved["pack_backed"] is True
    assert opened_prs.records(tmp_path)[0]["agent"] == GROK


def test_a_second_registration_keeps_the_first_line_and_logs_the_attempt(api: TestClient, tmp_path: Path) -> None:
    first_tok, second_tok = _token(OPUS), _token(GROK)
    assert _post(api, first_tok).json()["recorded"] is True
    line = (tmp_path / opened_prs.LOG_NAME).read_text(encoding="utf-8").splitlines()[0]
    again = _post(api, second_tok)
    body = again.json()
    assert again.status_code == 200 and body["recorded"] is False and body["agent"] == OPUS
    assert body["attribution"]["agent"] == GROK and body["attempt_logged"] is True
    text = (tmp_path / opened_prs.LOG_NAME).read_text(encoding="utf-8")
    assert text.splitlines()[0] == line and len(text.splitlines()) == 2
    listed = api.get("/audit/prs/opened.json").json()
    assert listed["total"] == 1 and listed["attempts"] == 1 and listed["records"][0]["agent"] == OPUS


def test_the_opener_is_the_earliest_commit_that_names_an_agent() -> None:
    feature = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": HEAD}, "body": "a feature"}
    grok_first = ["Start\n\nCo-authored-by: Grok Build <cursoragent@cursor.com>\n",
                  "Review fixes\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"]
    found = opened_prs.judge(feature, ["A person's commit", *grok_first])
    assert found.opener == ("cursor",)
    assert opened_prs.same_agent(GROK, found.opener)  # a commit naming only the tool matches its models
    assert not opened_prs.same_agent(OPUS, found.opener)  # a later review-fix commit doesn't make Opus the opener
    assert opened_prs.same_agent("claude-code:claude-opus-5-5", (OPUS,))  # the older undotted id is the same agent
    assert opened_prs.judge(feature, ["no trailers"]).opener == ()


def test_an_agent_cannot_register_a_pr_another_agent_opened(api: TestClient, tmp_path: Path,
                                                            monkeypatch) -> None:
    monkeypatch.setattr(opened_prs, "lookup", lambda repo, number: opened_prs.ForgePr(
        head=HEAD, pack_backed=False, opener=("cursor",)))
    refused = _post(api, _token(OPUS))
    assert refused.status_code == 403 and "cursor" in refused.json()["detail"]
    assert action_log.read()[-1]["detail"]["refusal"] == "not_pr_opener"
    assert not (tmp_path / opened_prs.LOG_NAME).exists()
    saved = _post(api, _token(GROK)).json()
    assert saved["recorded"] is True and saved["agent"] == GROK


def test_a_pr_the_forge_does_not_confirm_is_not_recorded(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    tok = _token(OPUS)

    def miss(repo: str, number: int):
        raise LookupError("no pull request acme/lantern#7")

    monkeypatch.setattr(opened_prs, "lookup", miss)
    assert _post(api, tok).status_code == 404

    def closed(repo: str, number: int):
        raise ValueError("the PR is closed")

    monkeypatch.setattr(opened_prs, "lookup", closed)
    assert _post(api, tok).status_code == 422

    def down(repo: str, number: int):
        raise opened_prs.Unavailable("GitHub HTTP 503")

    monkeypatch.setattr(opened_prs, "lookup", down)
    assert _post(api, tok).status_code == 503
    assert not (tmp_path / opened_prs.LOG_NAME).exists()


def test_a_read_token_cannot_register(api: TestClient, tmp_path: Path) -> None:
    tok = _token(OPUS, "read")
    assert _post(api, tok).status_code == 403
    assert not (tmp_path / opened_prs.LOG_NAME).exists()


def test_the_page_copies_a_line_that_fetches_the_instruction(api: TestClient) -> None:
    got = api.get("/audit/prs/opened/handoff", params={"repo": "lantern", "pr": 7}).json()
    assert got["instruction"].startswith("Fetch your instructions")
    assert "/audit/prs/opened/handoff?repo=lantern&pr=7&format=text" in got["instruction"]
    text = api.get("/audit/prs/opened/handoff", params={"repo": "lantern", "pr": 7, "format": "text"}).text
    assert text == got["prompt"] and "POST" in text and "/audit/prs/opened" in text
    assert api.get("/audit/prs/opened/handoff", params={"repo": "nope/../x", "pr": 7}).status_code == 422


def test_the_house_rules_and_the_pr_step_tell_an_agent_to_register() -> None:
    from auditor import trailers

    rules = Path(trailers.__file__).parent.joinpath("house_rules.md").read_text(encoding="utf-8")
    assert "/audit/prs/opened" in rules and "pr_opened" in rules
    assert "/audit/prs/opened" in trailers.PR_STEP and "/audit/prs/opened" in trailers.LOOP_PR_STEP
    assert "does not change merge trust" in trailers.PR_STEP


def test_decide_and_merge_do_not_read_the_record() -> None:
    """The record is information only. These modules are what decide, merge, grants and the trust metrics run."""
    root = Path(opened_prs.__file__).parent
    banned = ("opened_prs", "prs_opened")
    for name in ("merge_trust.py", "server_merge.py", "autonomy.py", "trust_metrics.py", "merge_grants.py",
                 "tag_grants.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert not any(b in text for b in banned), name
