"""Who opened a PR (#1022): the token's agent, the first record kept, nothing of it read by merge trust."""
from __future__ import annotations

import inspect
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, api_prs, opened_prs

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
    assert opened_prs.judge(feature, ["Subject\n\nAgent: cursor:grok-4.7\n"]) == _forge()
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


@pytest.mark.parametrize("body", [
    "Why.\n\nPack: pack-demo-s1\n\nGenerated with a tool",
    "## Audit packs\n\n| Pack | Class |\n|---|---|\n| `pack-demo-s1` `A title` | silent_failure |\n\nGenerated with a tool",
])
def test_a_pack_pr_names_the_packs_its_body_does(body: str) -> None:
    """The co-author line in a paragraph of its own hides the commit's ``Pack:`` trailer, so the body has to do."""
    meta = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": "e" * 40}, "body": body}
    commit = "fix: a.py\n\nPack: pack-demo-s1\nEvidence: repro\n\nCo-Authored-By: A <a@example.com>"
    found = opened_prs.judge(meta, [commit])
    assert found.pack_backed and found.packs == ("pack-demo-s1",)
    plain = opened_prs.judge({**meta, "body": "It mentions pack-demo-s1."}, [commit])
    assert not plain.pack_backed and plain.packs == ()


def test_a_missing_pr_and_a_forge_error_are_different(monkeypatch) -> None:
    import http.client
    import io
    import urllib.error

    class Hub:
        def __init__(self, token: str) -> None:
            self.calls = 0

        def _call(self, method: str, path: str, accept: str = "") -> dict:
            self.calls += 1
            raise urllib.error.HTTPError(path, 404, "gone", http.client.HTTPMessage(), io.BytesIO())

        def _pr_commits(self, slug: str, number: int) -> list:
            raise AssertionError("a 404 is answered before the commits' outcome counts")

        def _pr_files(self, slug: str, number: int) -> None:
            return None

    monkeypatch.setattr(opened_prs, "github_token", lambda: "t", raising=False)
    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "t")
    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", Hub)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "acme/lantern")
    with pytest.raises(LookupError):
        opened_prs.lookup("lantern", 7)
    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "")
    with pytest.raises(opened_prs.Unavailable):
        opened_prs.lookup("lantern", 7)


DIFF = "diff --git a/src/auth/session.py b/src/auth/session.py\n--- a/src/auth/session.py\n" \
       "+++ b/src/auth/session.py\n@@ -1 +1 @@\n-a\n+b\n"
SENSITIVE = {"needs-human", "touches-auth"}


class FakeGitHub:
    """GitHub behind the real ``GitHubHub``: every request counted by what it asks for, any of them made to fail."""

    def __init__(self, monkeypatch, **meta) -> None:
        import http.client
        import io
        import urllib.error

        from auditor import awaiting_evidence

        self.meta = {"state": "open", "base": {"ref": "dev"}, "head": {"sha": HEAD, "ref": "fix/x"}, "title": "t",
                     "body": "b", "draft": False, "node_id": "N", "user": {"login": "someone"},
                     "labels": [{"name": "bug"}], **meta}
        self.commits = 1
        self.fail: dict[str, Exception] = {}
        self.asked: list[str] = []
        self.wrote: list[tuple[str, str, object]] = []

        def call(hub, method, path, body=None, accept="application/vnd.github+json"):
            if method != "GET":
                self.wrote.append((method, path, body))
                return {}
            what = ("diff" if "diff" in accept else "commits" if "/commits" in path else "files" if "/files" in path
                    else "labels" if "/issues/" in path else "meta")
            self.asked.append(what)
            if what in self.fail:
                raise self.fail[what]
            if what == "commits":
                start = (int(path.rsplit("=", 1)[1]) - 1) * 100
                return [{"commit": {"message": "c"}}] * max(0, min(100, self.commits - start))
            return {"diff": DIFF, "files": [], "labels": [{"name": "hold-lifted"}], "meta": self.meta}[what]

        monkeypatch.setattr(awaiting_evidence.GitHubHub, "_call", call)
        monkeypatch.setenv("GITHUB_TOKEN", "t")
        monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "acme/lantern")
        monkeypatch.setattr("auditor.pr_card.enabled_repos", lambda: set())  # the card reads the PR for itself
        self.http_error = lambda code: urllib.error.HTTPError("u", code, "no", http.client.HTTPMessage(), io.BytesIO())

    def added(self) -> set[str]:
        return {n for _m, path, body in self.wrote if path.endswith("/issues/7/labels") for n in body["labels"]}


def test_registering_and_labelling_share_one_read_of_the_pr(client: TestClient, monkeypatch) -> None:
    """Four GitHub reads, where the registration's two were followed by the labels' five."""
    gh = FakeGitHub(monkeypatch)
    r = _post(client, _token(OPUS)).json()
    assert r["recorded"] is True and r["head"] == HEAD
    assert set(r["labels"]["added"]) == SENSITIVE == gh.added()
    assert sorted(gh.asked) == ["commits", "diff", "files", "meta"]


def test_the_shared_read_is_what_merge_trusts_own_read_returns(monkeypatch) -> None:
    from auditor import merge_trust

    FakeGitHub(monkeypatch, draft=True)
    reads = opened_prs.lookup("lantern", 7).reads
    assert reads is not None and reads.pull("lantern", 7) == merge_trust.fetch_pr("lantern", 7)


def test_pull_rejects_non_mapping_metadata_as_pr_unavailable() -> None:
    from concurrent.futures import Future

    from auditor.merge_trust import PrUnavailable

    def ready(value):
        future = Future()
        future.set_result(value)
        return future

    reads = opened_prs.PrReads.__new__(opened_prs.PrReads)
    reads._meta = ready(["not metadata"])
    reads._commits = ready([])
    reads._diff = ready("diff")
    reads._files = ready([])

    with pytest.raises(PrUnavailable):
        reads.pull("lantern", 7)


def test_metadata_without_labels_is_unknown_so_a_lifted_hold_is_still_read(client: TestClient, monkeypatch) -> None:
    gh = FakeGitHub(monkeypatch, labels=None)
    r = _post(client, _token(OPUS)).json()
    assert "labels" in gh.asked and r["labels"]["added"] == [] and gh.added() == set()  # GET says hold-lifted
    # and one the metadata itself lists holds the same
    gh = FakeGitHub(monkeypatch, labels=[{"name": "hold-lifted"}])
    assert _post(client, _token(OPUS)).json()["labels"]["added"] == [] and "labels" not in gh.asked


def test_with_labels_off_the_diff_and_files_are_not_read(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_PR_LABELS", "0")
    gh = FakeGitHub(monkeypatch)
    r = _post(client, _token(OPUS)).json()
    assert r["recorded"] is True and "skipped" in r["labels"] and sorted(gh.asked) == ["commits", "meta"]


def test_a_diff_github_refuses_or_times_out_on_still_registers(client: TestClient, monkeypatch) -> None:
    gh = FakeGitHub(monkeypatch)
    for error in (gh.http_error(406), TimeoutError("timed out")):
        gh.fail = {"diff": error}
        r = _post(client, _token(OPUS))
        assert r.status_code == 200 and type(error).__name__ in r.json()["labels"]["problem"]
        assert r.json()["labels"]["added"] == [] and gh.wrote == []


def test_a_pr_with_more_commits_than_github_lists_still_registers(client: TestClient, monkeypatch) -> None:
    gh = FakeGitHub(monkeypatch, body="See\n\n| `pack-lantern-abc` | open |")
    gh.commits = 250
    r = _post(client, _token(OPUS)).json()
    assert r["recorded"] is True and r["pack_backed"] is True  # from the body
    assert "250+ commits" in r["labels"]["problem"] and gh.wrote == []


@pytest.mark.parametrize("meta", [{"state": "closed"}, {"base": {"ref": "main"}}])
def test_a_closed_pr_or_one_into_main_is_refused_as_that_whatever_else_fails(client: TestClient, tmp_path: Path,
                                                                             monkeypatch, meta: dict) -> None:
    gh = FakeGitHub(monkeypatch, **meta)
    gh.fail = {"commits": gh.http_error(502), "diff": gh.http_error(406)}
    assert _post(client, _token(OPUS)).status_code == 422
    assert gh.wrote == [] and not (tmp_path / opened_prs.LOG_NAME).exists()


def test_a_forge_error_keeps_its_own_answer(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    gh = FakeGitHub(monkeypatch)
    tok = _token(OPUS)
    for fail, status in (({"meta": gh.http_error(404), "diff": gh.http_error(404)}, 404),
                         ({"meta": gh.http_error(502)}, 503), ({"commits": gh.http_error(502)}, 503),
                         ({"commits": TimeoutError()}, 503)):
        gh.fail = fail
        assert _post(client, tok).status_code == status, fail
    assert gh.wrote == [] and not (tmp_path / opened_prs.LOG_NAME).exists()


def test_a_refusal_does_not_wait_for_a_slow_diff(monkeypatch) -> None:
    """The reads run side by side; an answer already in hand is given while GitHub still works on the diff."""
    from auditor import awaiting_evidence

    FakeGitHub(monkeypatch, state="closed")
    release, quick = threading.Event(), awaiting_evidence.GitHubHub._call

    def slow(hub, method, path, body=None, accept=""):
        if "diff" in accept:
            assert release.wait(30)
        return quick(hub, method, path, body, accept)

    monkeypatch.setattr(awaiting_evidence.GitHubHub, "_call", slow)
    done = threading.Event()

    def ask() -> None:
        with pytest.raises(ValueError, match="closed"):
            opened_prs.lookup("lantern", 7)
        done.set()

    asker = threading.Thread(target=ask)
    asker.start()
    try:
        assert done.wait(10)
    finally:
        release.set()
        asker.join()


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
    src = inspect.getsource(api_prs.post_opened_pr)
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
    banned = ("opened_prs", "prs_opened", "opened_pr_log")
    for name in ("merge_trust.py", "server_merge.py", "autonomy.py", "trust_metrics.py", "merge_grants.py",
                 "tag_grants.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert not any(b in text for b in banned), name
