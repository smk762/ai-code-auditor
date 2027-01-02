"""Who reviewed or corrected a PR (#713): the token's agent, one shape, nothing that decides."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import (
    action_log,
    agent_tokens,
    audit_api,
    autonomy,
    opened_prs,
    review_findings,
    review_records,
)

HEAD = "ab" * 20
FIXES = "cd" * 20
STRAY = "ef" * 20
OPUS = "claude-code:claude-opus-5.5"
GROK = "cursor:grok-4.7"
SHARED = "shared-" + "t" * 25
URL = "https://github.com/acme/lantern/pull/7"
BUG = {"file": "app/x.py", "lines": "3-9", "severity": "HIGH", "status": "fixed", "what": "the words of a finding"}
MARK = {"author_association": "OWNER", "user": {"login": "o", "type": "User"},
        "body": f"<!-- pre-merge-review head={HEAD} level=xhigh -->\nreviewed"}


def _forge(*, comments: list | None = (), commits: tuple[str, ...] = (HEAD, FIXES)) -> review_records.Forge:
    return review_records.Forge(url=URL, head=commits[-1], commits=commits,
                                comments=None if comments is None else list(comments))


def _token(agent: str, scope: str = "work") -> str:
    return agent_tokens.add(agent, scope)


def _post(client: TestClient, token: str, **body):
    return client.post("/audit/prs/reviewed", json={"repo": "lantern", "pr": 7, "head": HEAD, **body},
                       headers={"X-API-Token": token})


def _opened(tmp_path: Path, agent: str) -> None:
    assert opened_prs.register(tmp_path, agent=agent, repo="lantern", pr=7, head=HEAD, pack_backed=False)["recorded"]


@pytest.fixture
def api(client: TestClient, monkeypatch) -> TestClient:
    monkeypatch.setattr(review_records, "lookup", lambda repo, number: _forge())
    return client


# ── the reviewer ─────────────────────────────────────────────────────────────

def test_the_reviewer_is_the_tokens_agent_never_a_field_of_the_request(api: TestClient, tmp_path: Path) -> None:
    src = inspect.getsource(audit_api.post_reviewed_pr)
    assert "body.agent" not in src and "body.reviewer" not in src and "body.author" not in src
    assert "agent=agent" in src and "action_log.agent()" in src
    _opened(tmp_path, OPUS)
    tok = _token(GROK)
    # a body naming someone else, as reviewer or as author, is refused whole: nothing is written under either name
    for claim in ({"reviewer": OPUS}, {"agent": OPUS}, {"author": GROK}, {"marked": True}):
        assert _post(api, tok, **claim).status_code == 422, claim
    assert not review_findings.path(tmp_path).exists()

    saved = _post(api, tok).json()
    assert saved["recorded"] is True and saved["attribution"]["agent"] == GROK
    assert (saved["record"]["reviewer"], saved["record"]["author"]) == (GROK, OPUS)
    row = review_findings.history(tmp_path, "lantern", 7)[0]
    assert (row["reviewer"], row["author"], row["source"]) == (GROK, OPUS, "route")


def test_a_person_or_the_shared_token_cannot_record_as_an_agent(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    body = {"repo": "lantern", "pr": 7, "head": HEAD}
    # auth is open and no token is configured: the call names no agent
    assert api.post("/audit/prs/reviewed", json=body).status_code == 403
    assert action_log.read()[-1]["detail"]["refusal"] == "no_agent_token"

    called: list[str] = []
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    monkeypatch.setattr(review_records, "lookup", lambda repo, number: called.append(repo) or _forge())
    assert _post(api, SHARED).status_code == 403
    assert action_log.read()[-1]["detail"]["refusal"] == "shared_token_pr_review"
    assert _post(api, _token(GROK, "read")).status_code == 403  # a read token writes nothing either
    assert called == [] and not review_findings.path(tmp_path).exists()
    assert ("POST", "/audit/prs/reviewed") in agent_tokens.WORK_ROUTES


def test_a_review_by_the_authors_own_agent_is_recorded_as_same_agent(api: TestClient, tmp_path: Path) -> None:
    """Only the session that wrote a PR may not review it, and a token names an agent, not a session."""
    _opened(tmp_path, "claude-code:claude-opus-5-5")  # an id stored before versions were dotted is the same agent
    saved = _post(api, _token(OPUS)).json()
    assert saved["recorded"] is True and saved["record"]["same_agent"] is True
    assert "can't tell from a token whether this was the same session" in saved["note"] and OPUS in saved["note"]
    assert api.get("/audit/prs/reviews.json").json()["records"][0]["same_agent"] is True
    # another agent's review of the same PR carries neither
    other = _post(api, _token(GROK)).json()
    assert other["recorded"] is True and other["record"]["same_agent"] is False and other["note"] == ""


def test_the_author_is_the_recorded_one_and_an_unknown_author_is_said(api: TestClient, tmp_path: Path) -> None:
    tok = _token(GROK)
    first = _post(api, tok).json()
    assert first["recorded"] is True and first["record"]["author"] == "" and "could not be checked" in first["note"]
    # the pack loop's own record of a PR it opened names the author too
    d = tmp_path / "pack_loop"
    d.mkdir(parents=True, exist_ok=True)
    (d / "prs.json").write_text(json.dumps({URL: {"repo": "lantern", "model": "claude-opus-5-5"}}), encoding="utf-8")
    assert review_records.author_of(tmp_path, "lantern", 7) == OPUS
    # a registration, where there is one, is the author: the token's agent, before the loop's model
    _opened(tmp_path, GROK)
    assert review_records.author_of(tmp_path, "lantern", 7) == GROK


# ── the record ───────────────────────────────────────────────────────────────

def test_a_loop_review_and_a_recorded_one_land_in_one_shape(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    """The fix loop's row, the pack loop's and the route's are read by one function into one set of keys."""
    review_findings.record(tmp_path, repo="lantern", pr_url=URL, head=HEAD, reviewer="fix-loop:grok-4.7",
                           source="fix-loop", findings=[{**BUG, "status": "left", "severity": "LOW"}], marked=True,
                           author="fix-loop:grok-4.7")
    review_findings.record(tmp_path, repo="lantern", pr_url=URL, head=HEAD, reviewer=OPUS, source="pack-loop",
                           findings=None, author=OPUS)
    monkeypatch.setattr(review_records, "lookup", lambda repo, number: _forge(comments=[MARK]))
    _opened(tmp_path, OPUS)
    saved = _post(api, _token(GROK), fix_head=FIXES, findings=[BUG, {**BUG, "status": "open"}]).json()
    assert saved["recorded"] is True, saved

    rows = review_findings.history(tmp_path, "lantern", 7)
    assert len({frozenset(r) for r in rows}) == 1 and [r["source"] for r in rows] == ["fix-loop", "pack-loop", "route"]
    got = api.get("/audit/prs/reviews.json", params={"repo": "lantern", "pr": 7}).json()
    assert got["total"] == 3 and len({frozenset(r) for r in got["records"]}) == 1
    by = {r["source"]: r for r in got["records"]}
    # the loops' review pass runs as the author's own agent in another session: kept, and shown for what it is
    assert (by["fix-loop"]["outcome"], by["fix-loop"]["same_agent"], by["fix-loop"]["findings"]) == ("marked", True, 1)
    assert (by["pack-loop"]["outcome"], by["pack-loop"]["marked"], by["pack-loop"]["findings"]) == (
        "reviewed", None, None)
    route = by["route"]
    assert (route["outcome"], route["fix_head"], route["same_agent"]) == ("corrected", FIXES, False)
    assert (route["findings"], route["fixed"], route["reviewer"], route["author"]) == (2, 1, GROK, OPUS)
    # whether the head is marked, and at what level, is the forge's: the body can't say either
    assert (route["marked"], route["level"]) == (True, "xhigh")
    # the list never serves a reviewer's words about a finding
    assert "words of a finding" not in json.dumps(got)


def test_a_loop_review_that_fixed_a_finding_is_a_correction_without_its_commit(api: TestClient, tmp_path: Path) -> None:
    """The pack loop records no fix commit for a Claude session: the session's own ``fixed`` says it corrected the PR."""
    review_findings.record(tmp_path, repo="lantern", pr_url=URL, head=HEAD, reviewer=OPUS, source="pack-loop",
                           findings=[BUG], author=OPUS)
    row = review_records.listing(tmp_path)["records"][0]
    assert (row["outcome"], row["fix_head"], row["fixed"]) == ("corrected", "", 1)
    # by the route the commit is what counts: the forge confirms it, and a finding's status is only the caller's word
    assert _post(api, _token(GROK), findings=[BUG]).json()["record"]["outcome"] == "reviewed"


def test_the_commits_are_the_prs_and_the_same_review_is_kept_once(api: TestClient, tmp_path: Path,
                                                                 monkeypatch) -> None:
    tok = _token(GROK)
    assert _post(api, tok, head=STRAY).status_code == 422
    assert _post(api, tok, fix_head=STRAY).status_code == 422
    assert _post(api, tok, fix_head=HEAD).status_code == 422  # the commit it read holds no fixes of its own
    assert _post(api, tok, findings=[{"file": "a.py", "severity": "AWFUL", "status": "open"}]).status_code == 422
    assert action_log.read()[-1]["detail"]["refusal"] == "bad_findings"
    assert not review_findings.path(tmp_path).exists()

    # comments that could not all be read: the marker is not known, which is not "not marked"
    monkeypatch.setattr(review_records, "lookup", lambda repo, number: _forge(comments=None))
    first = _post(api, tok).json()
    assert first["recorded"] is True and first["record"]["marked"] is None and first["record"]["level"] == "high"
    again = _post(api, tok).json()
    assert again["recorded"] is False and again["note"] and again["record"]["at"] == first["record"]["at"]
    assert len(review_findings.history(tmp_path, "lantern", 7)) == 1
    # a marker a contributor posted, or one quoted in a reply, marks nothing
    untrusted = {**MARK, "author_association": "CONTRIBUTOR"}
    monkeypatch.setattr(review_records, "lookup", lambda repo, number: _forge(comments=[untrusted]))
    assert _post(api, _token(OPUS)).json()["record"]["marked"] is False


def test_fixes_older_than_the_commit_read_are_refused(api: TestClient, tmp_path: Path) -> None:
    """A commit that was already there when the reviewer read *head* is not the review's correction."""
    assert _post(api, _token(GROK), head=FIXES, fix_head=HEAD).status_code == 422
    assert not review_findings.path(tmp_path).exists()


def test_an_app_marker_this_process_cannot_vouch_for_is_not_known(tmp_path: Path, monkeypatch) -> None:
    """CI trusts the Apps its repo variable names; the API may not have that list, so it can't say "not marked"."""
    from auditor import pre_merge_review

    monkeypatch.delenv(pre_merge_review.MARKER_BOTS_ENV, raising=False)
    app = {**MARK, "author_association": "NONE", "user": {"login": "box-app[bot]", "type": "Bot"}}

    def level_and_mark(agent: str) -> tuple:
        got = review_records.record(tmp_path, agent=agent, repo="lantern", pr=7, head=HEAD,
                                    look=lambda *_a: _forge(comments=[app]))["record"]
        return got["level"], got["marked"]

    assert level_and_mark(GROK) == ("high", None)
    monkeypatch.setenv(pre_merge_review.MARKER_BOTS_ENV, "box-app[bot]")
    assert level_and_mark(OPUS) == ("xhigh", True)


def test_a_review_is_kept_without_its_findings_when_the_screen_cannot_run(api: TestClient, tmp_path: Path,
                                                                          monkeypatch) -> None:
    from auditor import secret_screen

    def down(*_a, **_k):
        raise secret_screen.ScreenUnavailable("no detector")

    monkeypatch.setattr(secret_screen, "redact", down)
    saved = _post(api, _token(GROK), findings=[BUG]).json()
    assert saved["recorded"] is True and saved["record"]["findings"] is None
    assert "findings were not kept" in saved["note"]


def test_two_calls_at_once_keep_one_row(tmp_path: Path, monkeypatch) -> None:
    import threading
    import time

    real = review_findings.history

    def slow(*a):
        rows = real(*a)
        time.sleep(0.05)  # both calls would have looked before either wrote
        return rows

    monkeypatch.setattr(review_findings, "history", slow)
    calls = [threading.Thread(target=review_records.record, args=(tmp_path,), kwargs={
        "agent": GROK, "repo": "lantern", "pr": 7, "head": HEAD, "look": lambda *_a: _forge()}) for _ in range(3)]
    for t in calls:
        t.start()
    for t in calls:
        t.join()
    assert len(real(tmp_path, "lantern", 7)) == 1


def test_the_list_reads_the_authors_once_and_a_bad_model_hides_no_other(tmp_path: Path, monkeypatch) -> None:
    for n in (7, 8, 9):
        review_findings.record(tmp_path, repo="lantern", pr_url=f"https://github.com/acme/lantern/pull/{n}", head=HEAD,
                               reviewer=GROK, source="pack-loop", findings=None)
    (tmp_path / "pack_loop" / "prs.json").write_text(json.dumps({
        "https://github.com/acme/lantern/pull/8": {"repo": "lantern", "model": "x" * 300},
        URL: {"repo": "lantern", "model": "claude-opus-5-5"}}), encoding="utf-8")
    reads: list[Path] = []
    real = review_records.authors
    monkeypatch.setattr(review_records, "authors", lambda out: reads.append(out) or real(out))
    got = {r["pr"]: r["author"] for r in review_records.listing(tmp_path)["records"]}
    assert got[7] == OPUS and got[8] == got[9] == "" and len(reads) == 1


def test_an_unreadable_prs_json_leaves_the_registered_authors(tmp_path: Path) -> None:
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "prs.json").write_text('{"cut o')
    assert review_records.authors(tmp_path) == {}


def test_a_pr_the_forge_does_not_confirm_is_not_recorded(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    tok = _token(GROK)
    for exc, status in ((LookupError("no pull request acme/lantern#7"), 404), (ValueError("the PR is closed"), 422),
                        (review_records.Unavailable("GitHub HTTP 503"), 503)):
        def fail(repo: str, number: int, exc: Exception = exc):
            raise exc

        monkeypatch.setattr(review_records, "lookup", fail)
        assert _post(api, tok).status_code == status
    assert not review_findings.path(tmp_path).exists()


def test_the_forge_is_read_for_the_head_the_commits_and_the_marker(monkeypatch) -> None:
    pages: list[str] = []

    class Hub:
        def __init__(self, token: str) -> None:
            pass

        def _call(self, method: str, path: str):
            pages.append(path)
            if "/comments" in path:
                return [MARK] * (100 if path.endswith("page=1") else 1)
            return {"state": "open", "base": {"ref": "dev"}, "head": {"sha": FIXES}}

        def _pr_commits(self, slug: str, number: int) -> list:
            return [{"sha": HEAD}, {"sha": FIXES}]

    monkeypatch.setattr("auditor.github_auth.github_token", lambda: "t")
    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", Hub)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "acme/lantern")
    got = review_records.lookup("lantern", 7)
    assert (got.url, got.head, got.commits) == (URL, FIXES, (HEAD, FIXES))
    assert got.comments is not None and len(got.comments) == 101 and len(pages) == 3
    monkeypatch.setattr(review_records, "COMMENT_PAGES", 1)  # more comments than are read: not known
    assert review_records.lookup("lantern", 7).comments is None
    monkeypatch.setattr(review_records, "COMMENT_PAGES", 10)
    real = Hub._call
    monkeypatch.setattr(Hub, "_call", lambda self, m, p: {} if "/comments" in p else real(self, m, p))
    assert review_records.lookup("lantern", 7).comments is None  # an empty answer is not "no comments"
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: "")
    with pytest.raises(LookupError):
        review_records.lookup("lantern", 7)


def test_the_loops_write_the_prs_author_into_the_row() -> None:
    from auditor import fix_loop, pack_loop

    assert pack_loop.pr_author({"author": GROK, "model": "claude-opus-5-5"}) == GROK
    assert pack_loop.pr_author({"model": "claude-opus-5-5"}) == OPUS
    assert pack_loop.recorded_author({"model": "claude-opus-5-5"}) == OPUS
    # neither recorded, or a model that is no agent id: unknown, never the agent a session is launched on
    assert pack_loop.recorded_author({"model": ""}) == pack_loop.recorded_author({"model": "x" * 300}) == ""
    # its own row, and the fix loop's
    assert inspect.getsource(pack_loop.fix_pr).count("author=recorded_author(p)") == 2
    assert "author=author" in inspect.getsource(fix_loop.run_review)


def test_a_page_copies_a_line_that_fetches_the_instruction(api: TestClient) -> None:
    got = api.get("/audit/prs/reviewed/handoff", params={"repo": "lantern", "pr": 7}).json()
    assert got["instruction"].startswith("Fetch your instructions")
    assert "/audit/prs/reviewed/handoff?repo=lantern&pr=7&format=text" in got["instruction"]
    text = api.get("/audit/prs/reviewed/handoff", params={"repo": "lantern", "pr": 7, "format": "text"}).text
    assert text == got["prompt"] and "/audit/prs/reviewed" in text and "AI_AUDIT_AGENT_TOKEN" in text
    assert "not the session that wrote it" in text and "post that first" in text and "refused" not in text
    assert "does not change merge trust" in text
    assert api.get("/audit/prs/reviewed/handoff", params={"repo": "nope/../x", "pr": 7}).status_code == 422


# ── information only ─────────────────────────────────────────────────────────

FIX = ("diff --git a/app/x.py b/app/x.py\nindex 1111111..2222222 100644\n--- a/app/x.py\n+++ b/app/x.py\n"
       "@@ -1,2 +1,2 @@\n ctx\n-a\n+b\n")


def test_the_merge_decision_is_the_same_with_and_without_review_records(client: TestClient, tmp_path: Path,
                                                                        monkeypatch) -> None:
    """A fixture PR's decide answer and its merge-trust credit, before any record and after records of every kind."""
    from auditor import merge_trust

    cfg = autonomy.Config(**{**autonomy.load_config().__dict__, "ceiling": "merge"})
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: cfg)
    monkeypatch.setattr("auditor.merge_trust.fetch_pr", lambda repo, n: {
        "title": "Fix x", "draft": False, "head": HEAD, "diff": FIX,
        "messages": [f"Fix x\n\nPack: pack-demo-1\nClass: style\nAgent: {OPUS}"]})
    assert merge_trust.record(tmp_path, repo="demo", patch=FIX, agent=OPUS, base_sha="0123456789abcdef",
                              packs=[{"id": "pack-demo-1", "class": ""}])
    (tmp_path / autonomy.STATE_NAME).write_text(json.dumps({"units": {
        autonomy.unit_key(OPUS, t): {"rank": "merge", "reason": "test"} for t in ("LOW", "MEDIUM", "HIGH")}}))

    def ask() -> dict:
        return client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 7}).json()

    def trust() -> str:
        return next(tmp_path.rglob(merge_trust.RECORD_NAME)).read_text(encoding="utf-8")

    before, state, runs = ask(), (tmp_path / autonomy.STATE_NAME).read_text(), trust()
    assert before["may_merge"] is True and before["derived"]["agent"] == OPUS, before

    monkeypatch.setattr(review_records, "lookup", lambda repo, number: review_records.Forge(
        url="https://github.com/acme/demo/pull/7", head=FIXES, commits=(HEAD, FIXES), comments=[MARK]))
    opened_prs.register(tmp_path, agent=OPUS, repo="demo", pr=7, head=HEAD, pack_backed=True)
    post = {"repo": "demo", "pr": 7, "head": HEAD}
    hdr = {"X-API-Token": _token(GROK)}
    assert client.post("/audit/prs/reviewed", json={**post, "findings": [BUG]}, headers=hdr).json()["recorded"]
    assert client.post("/audit/prs/reviewed", json={**post, "fix_head": FIXES, "findings": [{**BUG, "status": "open"}]},
                       headers=hdr).json()["record"]["outcome"] == "corrected"
    assert client.post("/audit/prs/reviewed", json=post, headers={"X-API-Token": _token(OPUS)}).json()[
        "record"]["same_agent"] is True
    review_findings.record(tmp_path, repo="demo", pr_url="https://github.com/acme/demo/pull/7", head=HEAD,
                           reviewer=OPUS, source="pack-loop", findings=[BUG], author=OPUS)
    assert client.get("/audit/prs/reviews.json", params={"repo": "demo"}).json()["total"] == 4

    assert ask() == before
    assert (tmp_path / autonomy.STATE_NAME).read_text() == state and trust() == runs


def test_nothing_that_decides_reads_a_review_record() -> None:
    """These modules are what the status, decide, merge, grants and the trust metrics run."""
    root = Path(review_records.__file__).parent
    banned = ("review_records", "review_findings", "prs/reviewed", "prs/reviews")
    for name in ("pre_merge_review.py", "merge_trust.py", "server_merge.py", "autonomy.py", "trust_metrics.py",
                 "merge_grants.py", "tag_grants.py", "merge_bot.py", "merge_credit.py", "trust_policy.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert not any(b in text for b in banned), name
    readers = sorted(p.name for p in root.rglob("*.py") if "review_records" in p.read_text(encoding="utf-8")
                     and p.name != "review_records.py")
    # approval_list shows a person who reviewed a PR; whether it is ready is read from the forge's status.
    # pr_cap only ever lets a claim through by one: no PR is merged, approved or held by it
    assert readers == ["approval_list.py", "audit_api.py", "pr_cap.py", "prs.py", "prs.py", "review_findings.py"]
