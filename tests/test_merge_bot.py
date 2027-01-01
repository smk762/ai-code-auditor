"""merge_bot (auditor/merge_bot.py): asks the server's merge route for green pack-loop PRs, and decides nothing itself."""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

import cli
from auditor import http_credential, merge_bot, opened_prs, pr_lease, pr_scanner, standing_agents

GROK, CURSOR = "fix-loop:grok-4.7", "cursor:grok-4.7"
NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
WHO = pr_scanner.Bot("merge_bot", "green", retry=timedelta(minutes=15))
GREEN = {"state": "OPEN", "headRefName": "fix/x", "statusCheckRollup": [
    {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}]}
RED = {**GREEN, "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]}
YES = {"would_merge": True, "agent": GROK, "reasons": []}


def _url(n: int, repo: str = "demo") -> str:
    return f"https://github.com/acme/{repo}/pull/{n}"


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: f"acme/{repo}")
    (tmp_path / "pack_loop").mkdir()
    return tmp_path


def _follow(out: Path, *prs: tuple[int, str]) -> None:
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(n, repo): {
        "pack_id": f"p-{n}", "repo": repo, "checkout": "/x", "branch": "fix/x", "model": "xai/grok-4.7", "fixes": 0,
        "state": "", "needs_human": False} for n, repo in prs}))


class Server:
    """The audit API: what decide answers per PR, and every merge it was asked for."""

    def __init__(self, routes: dict[int, dict], merged: bool = True, refused: tuple[int, ...] = ()) -> None:
        self.routes, self.merged, self.refused, self.decided, self.asked = routes, merged, refused, [], []

    def __call__(self, method: str, path: str, body: dict | None, agent: str) -> dict:
        if method == "GET":
            n = int(path.rsplit("pr=", 1)[1])
            assert path.startswith("/audit/autonomy/decide?") and not agent  # decide takes no token
            self.decided.append(n)
            return {"may_merge": True, "route": self.routes[n]}
        assert path == "/audit/autonomy/merge" and body
        self.asked.append((body["repo"], body["pr"], agent))
        if body["pr"] in self.refused or not self.merged:
            return {"merged": False, "outcome": "refused", "reasons": ["CI is pending on the head"]}
        return {"merged": True, "outcome": "merged", "reasons": []}


def _never(*_a, **_k):
    raise AssertionError("the server was asked")


def _run(out: Path, ask, views: dict[str, dict] | None = None, **kw) -> pr_scanner.Pass:
    return merge_bot.run(out, kw.pop("who", WHO), ask=ask, view=lambda u: (views or {}).get(u, GREEN),
                         **{"now": NOW, "files_fn": lambda _u: None, **kw})


def test_a_pr_handed_to_the_landing_queue_is_no_merge_and_no_refusal(out: Path) -> None:
    """dev didn't move, so the repo's next PR is asked about in the same pass; the reason isn't called a refusal."""
    _follow(out, (1, "a"), (2, "a"))
    server = Server({1: YES, 2: YES})
    queued = {"merged": False, "outcome": "queued", "codes": [], "reasons": ["handed to the landing queue"]}

    def ask(method: str, path: str, body: dict | None, agent: str) -> dict:
        got = server(method, path, body, agent)
        return got if method == "GET" else queued

    rep = _run(out, ask)
    assert [n for _, n, _ in server.asked] == [1, 2] and rep.merged == []
    assert rep.left[_url(1, "a")] == "handed to the landing queue" and pr_lease.leases(out) == {}


def test_it_asks_for_a_merge_only_where_the_server_says_yes_and_as_the_prs_own_agent(out: Path) -> None:
    _follow(out, (1, "a"), (2, "b"), (3, "c"), (4, "d"))
    no = {"would_merge": False, "agent": GROK, "reasons": ["rank pr for LOW, not merge"]}
    server = Server({1: YES, 2: no, 3: {**YES, "agent": "claude-code:claude-opus-5.5"}})
    rep = _run(out, server, {_url(4, "d"): RED})
    assert server.asked == [("a", 1, GROK)] and rep.merged == [_url(1, "a")]
    assert server.decided == [1, 2, 3]  # a red PR isn't even asked about
    assert "rank pr for LOW" in rep.left[_url(2, "b")] and "not its author" in rep.left[_url(3, "c")]
    assert pr_lease.leases(out) == {}
    last = {b["bot"]: b for b in pr_scanner.status(out, now=NOW)}["merge_bot"]["last_pass"]
    assert last["merged"] == [_url(1, "a")] and len(last["waiting"]) == 2
    assert "merged " + _url(1, "a") in standing_agents.runs(standing_agents.get("merge-bot"), out)[-1]["note"]


@pytest.mark.parametrize("route", [None, {}, {"would_merge": "true", "agent": GROK}, {"would_merge": 1, "agent": GROK},
                                   {"would_merge": True, "agent": None}])
def test_an_answer_that_isnt_a_plain_yes_for_the_author_merges_nothing(out: Path, route) -> None:
    _follow(out, (1, "a"))
    server = Server({1: route})
    assert _run(out, server).merged == [] and server.asked == []


def test_a_pr_someone_opened_interactively_is_theirs_to_ask_for(out: Path) -> None:
    opened_prs.register(out, agent=CURSOR, repo="demo", pr=5, head="ab" * 20, pack_backed=False)
    signed = {**GREEN, "commits": [{"messageHeadline": "x", "messageBody": f"Agent: {CURSOR}"}]}
    assert "interactively" in _run(out, _never, {_url(5): signed}).left[_url(5)]
    # also once the scanner worked it: no token is minted for an agent this host doesn't launch
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(5): {
        "repo": "demo", "model": "xai/grok-4.7", "author": CURSOR, "source": "registered", "state": "green"}}))
    rep = _run(out, _never, {_url(5): signed}, now=NOW + timedelta(minutes=5))
    assert "interactively" in rep.left[_url(5)]


def test_one_merge_per_repo_a_pass_and_a_held_pr_is_passed_over(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"), (3, "b"))
    pr_lease.claim(out, _url(3, "b"), GROK, now=NOW)
    server = Server({1: YES, 2: YES, 3: YES})
    rep = _run(out, server)
    assert server.asked == [("a", 1, GROK)] and _url(2, "a") in rep.later and rep.leased == [_url(3, "b")]


def test_a_refused_merge_doesnt_hold_back_the_repos_next_pr(out: Path) -> None:
    _follow(out, *((n, "a") for n in range(1, 6)))
    server = Server(dict.fromkeys(range(1, 6), YES), refused=(1, 2, 3))
    rep = _run(out, server)
    assert rep.merged == [_url(4, "a")] and [n for _, n, _ in server.asked] == [1, 2, 3, 4]
    assert "just moved" in rep.later[_url(5, "a")]


def test_a_merge_the_route_cant_settle_counts_as_a_move(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"))

    def ask(method: str, *_a) -> dict:
        return {"route": YES} if method == "GET" else {"merged": False, "outcome": "error", "reasons": ["unknown"]}

    assert _url(2, "a") in _run(out, ask).later


def test_a_refused_pr_keeps_its_reason_and_is_asked_about_again_only_after_the_wait(out: Path) -> None:
    _follow(out, (1, "a"))
    server = Server({1: YES}, merged=False)
    assert "CI is pending" in _run(out, server).left[_url(1, "a")]
    rep = _run(out, _never, now=NOW + timedelta(minutes=10))
    assert "CI is pending" in rep.left[_url(1, "a")]
    pr_scanner.request(out, "merge_bot", "a person")  # an ask for its next pass skips the wait
    assert _run(out, server, now=NOW + timedelta(minutes=12)).requested_by == "a person" and len(server.asked) == 2
    server.merged = True
    assert _run(out, server, now=NOW + timedelta(minutes=30)).merged == [_url(1, "a")]


def test_off_suspended_or_dry_it_merges_nothing(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"))
    off = pr_scanner.Bot("merge_bot", "green", enabled=False)
    assert "is off (runtime.enabled in config/agents.yaml)" in _run(out, _never, who=off).stopped
    server = Server({1: YES})
    assert _run(out, server, dry_run=True).todo == [_url(1, "a")] and server.asked == []
    monkeypatch.setattr("auditor.suspension.covering", lambda *a, **k: {"id": "s1", "reason": "kill switch"})
    assert "suspended" in _run(out, _never).stopped


def test_a_server_that_never_answers_is_a_failed_pass_and_frees_the_lease(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"))

    def broken(method: str, *_a) -> dict:
        if method == "GET":
            return {"route": YES}
        raise merge_bot.Unanswered("timed out")

    rep = _run(out, broken)
    assert "timed out" in rep.left[_url(1, "a")] and rep.merged == []
    assert _url(2, "a") in rep.later  # the first may have merged: its repo waits
    assert pr_lease.leases(out) == {}
    assert standing_agents.runs(standing_agents.get("merge-bot"), out)[-1]["outcome"] == "failed"


def _runs(out: Path) -> list[str]:
    return [r["outcome"] for r in standing_agents.runs(standing_agents.get("merge-bot"), out)]


def test_a_server_that_stays_silent_stops_the_bot_though_passes_between_asks_are_idle(out: Path) -> None:
    _follow(out, (1, "a"))

    def silent(*_a) -> dict:
        raise merge_bot.Unanswered("timed out")

    for minutes in range(0, 35, 5):  # the timer's every five minutes, the PR's wait of fifteen
        _run(out, silent, now=NOW + timedelta(minutes=minutes))
    assert _runs(out) == ["failed"] * 3
    assert "stopped" in _run(out, _never, now=NOW + timedelta(minutes=50)).stopped


def test_merges_that_never_get_an_answer_fail_the_pass_though_decide_answers(out: Path) -> None:
    _follow(out, (1, "a"), (2, "b"))

    def ask(method: str, path: str, *_a) -> dict:
        if method == "POST":
            raise merge_bot.Unanswered("POST /audit/autonomy/merge answered 401")
        return {"route": YES if path.endswith("pr=1") else {"would_merge": False, "reasons": ["rank pr"]}}

    _run(out, ask)
    assert _runs(out) == ["failed"]


def test_one_prs_broken_read_doesnt_end_the_pass(out: Path) -> None:
    import yaml

    _follow(out, (1, "a"), (2, "b"))
    server = Server({1: YES, 2: YES})

    def ask(method: str, path: str, body: dict | None, agent: str) -> dict:
        if method == "POST" and body and body["pr"] == 1:
            raise yaml.YAMLError("the token store can't be read")
        return server(method, path, body, agent)

    assert _run(out, ask).merged == [_url(2, "b")]


def test_a_pass_that_ran_long_leaves_the_rest_for_the_next(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"))
    monkeypatch.setattr(merge_bot, "START_WITHIN_S", -1)
    assert "too long" in _run(out, _never).later[_url(1, "a")]


def test_the_prs_a_long_pass_left_come_first_in_the_next(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"), (2, "b"), (3, "c"))
    clock = [0.0]
    monkeypatch.setattr(merge_bot.time, "monotonic", lambda: clock[0])
    asked: list[str] = []

    def slow(_method: str, path: str, *_a) -> dict:
        asked.append(path[-1])
        clock[0] += merge_bot.START_WITHIN_S * 0.6
        return {"route": {"would_merge": False, "reasons": ["rank pr"]}}

    for minutes in (0, 25):
        _run(out, slow, now=NOW + timedelta(minutes=minutes))
    assert asked == ["1", "2", "3", "1"]


def test_an_answer_cut_off_part_way_is_no_answer(monkeypatch) -> None:
    import http.client

    def urlopen(_req, timeout):
        raise http.client.IncompleteRead(b"{")

    monkeypatch.setattr("auditor.http_open.urlopen", urlopen)
    with pytest.raises(merge_bot.Unanswered):
        merge_bot.api("https://audit.example")("GET", "/x", None, "")


def test_the_api_client_sends_the_agents_own_token_only_where_asked_and_reads_a_refusal(monkeypatch) -> None:
    import io
    import urllib.error

    sent: list = []

    class Answer(io.BytesIO):
        pass

    def urlopen(req, timeout):
        sent.append(req)
        if req.get_method() == "POST":
            raise urllib.error.HTTPError(req.full_url, 409, "no", {}, io.BytesIO(b'{"detail": {"merged": false, "reasons": ["r"]}}'))
        return Answer(b'{"route": {}}')

    monkeypatch.setattr("auditor.http_open.urlopen", urlopen)
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda agent: f"tok-{agent}")
    call = merge_bot.api("https://audit.example")
    assert call("GET", "/x", None, "") == {"route": {}}
    assert call("POST", "/y", {"a": 1}, GROK) == {"merged": False, "reasons": ["r"]}
    assert [r.get_header("X-api-token") for r in sent] == [None, f"tok-{GROK}"]
    assert "X-api-token" not in sent[1].headers  # an unredirected header: a redirect elsewhere doesn't take it along
    assert sent[0].get_header("X-audit-origin") == "merge-bot"
    with pytest.raises(ValueError):
        merge_bot.api("file:///etc")


def test_the_agents_token_never_crosses_the_network_in_the_clear(monkeypatch) -> None:
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    monkeypatch.setattr("auditor.http_open.urlopen", lambda *_a, **_k: pytest.fail("sent"))
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda agent: f"tok-{agent}")
    with pytest.raises(http_credential.CredentialRefused) as refused:
        merge_bot.api("http://audit.example")  # before a pass starts: no PR waiting to be validated loses a try to it
    assert "tok-" not in str(refused.value)
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "http://audit.example")
    monkeypatch.setattr(merge_bot, "run", lambda *_a, **_k: pytest.fail("a pass started"))
    with pytest.raises(SystemExit, match="use an https URL"):
        cli._run_merge_bot(argparse.Namespace(dry_run=False), "reports")


@pytest.mark.parametrize("code", [200, 409])
def test_an_answer_too_big_to_be_one_is_no_answer(monkeypatch, code: int) -> None:
    import io
    import urllib.error

    body = io.BytesIO(b'{"detail": {"pad": "' + b"x" * 200 + b'"}}')

    def urlopen(req, timeout):
        if code == 409:
            raise urllib.error.HTTPError(req.full_url, 409, "no", {}, body)
        return body

    monkeypatch.setattr("auditor.http_open.urlopen", urlopen)
    monkeypatch.setattr(merge_bot, "MAX_RESPONSE_BYTES", 100)
    with pytest.raises(merge_bot.Unanswered):
        merge_bot.api("https://audit.example")("GET", "/x", None, "")


def test_a_lease_that_cannot_be_taken_is_no_merge_that_may_have_happened(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"), (2, "a"))
    server, real = Server({1: YES, 2: YES}), pr_lease.claim

    def claim(o, url, agent, **kw):
        if url == _url(1, "a"):
            raise OSError("no space left on device")
        return real(o, url, agent, **kw)

    monkeypatch.setattr(pr_lease, "claim", claim)
    rep = _run(out, server)
    assert "no space left" in rep.left[_url(1, "a")] and _url(1, "a") not in rep.todo
    assert rep.merged == [_url(2, "a")]  # nothing was asked for the first, so its repo doesn't wait


def test_a_pass_that_could_take_no_lease_failed_though_another_pr_was_refused(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"), (2, "a"))
    monkeypatch.setattr(pr_lease, "claim", lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("lock")))
    rep = _run(out, Server({1: YES, 2: {"would_merge": False, "reasons": ["rank pr"]}}))
    assert rep.merged == rep.todo == []
    last = standing_agents.runs(standing_agents.get("merge-bot"), out)[-1]
    assert last["outcome"] == "failed" and "lock" in last["note"]
    _run(out, Server({}), now=NOW + timedelta(minutes=1))  # too soon to ask again: no quiet run after the failure
    assert standing_agents.runs(standing_agents.get("merge-bot"), out)[-1] == last


def test_a_merge_counts_though_its_lease_could_not_be_released(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"))
    monkeypatch.setattr(pr_lease, "release", lambda *_a: (_ for _ in ()).throw(OSError("no space left on device")))
    rep = _run(out, Server({1: YES}))
    assert (rep.merged, rep.left) == ([_url(1, "a")], {})


def test_the_api_client_sends_no_token_over_plain_http_to_another_host(monkeypatch) -> None:
    sent: list = []
    monkeypatch.setattr("auditor.http_open.urlopen", lambda req, timeout: sent.append(req))
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda agent: f"tok-{agent}")
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    with pytest.raises(ValueError, match="ARGUS_PLAIN_HTTP_KEY_HOSTS"):
        merge_bot.api("http://audit.example")("POST", "/y", {"a": 1}, GROK)
    assert sent == []


def test_oversized_api_response_and_refusal_are_unanswered(monkeypatch) -> None:
    import io
    import urllib.error

    oversized = b'{"x": "' + (b"a" * merge_bot.MAX_RESPONSE_BYTES) + b'"}'

    def urlopen_ok(_req, timeout):
        return io.BytesIO(oversized)

    monkeypatch.setattr("auditor.http_open.urlopen", urlopen_ok)
    with pytest.raises(merge_bot.Unanswered):
        merge_bot.api("https://audit.example")("GET", "/x", None, "")

    def urlopen_409(req, timeout):
        raise urllib.error.HTTPError(
            req.full_url, 409, "no", {}, io.BytesIO(b'{"detail": ' + oversized + b"}")
        )

    monkeypatch.setattr("auditor.http_open.urlopen", urlopen_409)
    with pytest.raises(merge_bot.Unanswered):
        merge_bot.api("https://audit.example")("POST", "/y", {"a": 1}, "")


# ── a PR the route refused because dev moved next to it (auditor/dev_moved.py) ──────────────────────────────────

class MovedServer(Server):
    """The merge route refuses PR 1 at head h1 because dev moved; validate_patch answers as *validated* says."""

    def __init__(self, validated: dict | Exception | None = None) -> None:
        super().__init__({1: YES})
        self.validated, self.validations = validated, []

    def __call__(self, method: str, path: str, body: dict | None, agent: str) -> dict:
        if path == "/audit/validate_patch":
            self.validations.append((body, agent))
            if isinstance(self.validated, Exception):
                raise self.validated
            return self.validated or {"passed": True}
        if method == "POST":
            self.asked.append((body["repo"], body["pr"], agent))
            return {"merged": False, "outcome": "refused", "head": "h1", "codes": ["dev_moved_here"],
                    "reasons": ["dev changed the lines next to this PR's changes"]}
        return super().__call__(method, path, body, agent)


def _diff(around: str, *changed: str) -> str:
    adds = "".join(f"+{c}\n" for c in changed)
    return (f"diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1,2 +1,{2 + len(changed)} @@\n {around}\n"
            f"{adds} end\n")


REFUSED, MERGED = _diff("a = 0", "x = 1"), _diff("a = 2", "x = 1")  # the same change, by other lines once dev moved


def _github(monkeypatch, heads: dict[str, str]) -> list[str]:
    asked: list[str] = []
    def compare(slug: str, head: str) -> tuple[str, str]:
        assert slug == "acme/a"
        asked.append(head)
        if isinstance(heads[head], Exception):
            raise heads[head]
        return "base-" + head, heads[head]
    monkeypatch.setattr(merge_bot, "gh_compare", compare)
    return asked


def _validated(out: Path, diff: str = REFUSED, agent: str = GROK) -> None:
    from auditor import merge_trust

    assert merge_trust.record(out, repo="a", patch=diff, agent=agent, base_sha="b0",
                              packs=[{"id": "p-1", "class": "c"}, {"id": "p-2", "class": "c"}])


def test_a_pr_refused_for_dev_moving_goes_to_the_conflict_bot_then_is_validated_once_as_its_author(
        out: Path, monkeypatch) -> None:
    from auditor import dev_moved, pack_loop, unblock

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED, "h3": MERGED})
    _validated(out)
    _follow(out, (1, "a"))
    at = {"head": "h1"}
    def view(u: str) -> dict:
        return {**GREEN, "headRefOid": at["head"]}

    server = MovedServer()
    rep = merge_bot.run(out, WHO, ask=server, view=view, now=NOW)
    assert server.asked == [("a", 1, GROK)] and "conflict bot" in rep.left[_url(1, "a")]
    # until dev is merged in, the conflict bot has it and the merge bot doesn't
    assert [i["state"] for i in unblock.selection(out, view=view, now=NOW, max_age_s=0)] == ["conflict"]
    assert merge_bot.run(out, WHO, ask=_never, view=view, now=NOW + timedelta(hours=1)).looked_at == 0
    assert dev_moved.PROBLEM in pack_loop.CI_FIX.format(repo="a", branch="b", pr_url="u", pack_id="p", attempt=1,
                                                         max_fixes=3, problem=dev_moved.PROBLEM, detail="")
    # dev merged in: the new head is validated once, as the PR's author, for the packs its run resolved
    at["head"] = "h2"
    rep = merge_bot.run(out, WHO, ask=server, view=view, now=NOW + timedelta(hours=2))
    [(body, agent)] = server.validations
    assert agent == GROK and body == {"repo": "a", "patch": MERGED, "pack_ids": ["p-1", "p-2"], "base_ref": "base-h2",
                                      "agent": GROK, "replay": True}
    assert "validated" in rep.left[_url(1, "a")] and len(server.asked) == 1
    assert _url(1, "a") not in dev_moved.load(out)  # one try: a later push isn't validated as the author
    at["head"] = "h3"
    later = MovedServer()
    merge_bot.run(out, WHO, ask=later, view=view, now=NOW + timedelta(hours=3))
    assert later.validations == []


@pytest.mark.parametrize(("new", "runs", "why"), [
    (_diff("a = 2", "x = 1", "y = 2"), [GROK], "other lines"),  # someone pushed more than the dev merge
    (MERGED, ["claude-code:claude-opus-5.5"], "no passing run of"),  # the run was another agent's
    (MERGED, [], "no passing run of"),
])
def test_a_new_head_is_not_validated_as_its_author_unless_only_dev_changed_and_the_author_validated_it(
        out: Path, monkeypatch, new: str, runs: list[str], why: str) -> None:
    from auditor import dev_moved

    _github(monkeypatch, {"h1": REFUSED, "h2": new})
    for agent in runs:
        _validated(out, agent=agent)
    _follow(out, (1, "a"))
    dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    server = MovedServer()
    rep = merge_bot.run(out, WHO, ask=server, view=lambda u: {**GREEN, "headRefOid": "h2"}, now=NOW)
    assert server.validations == [] and why in rep.left[_url(1, "a")]
    assert _url(1, "a") not in dev_moved.load(out)


def test_a_validation_that_outlasts_the_call_is_not_sent_again(out: Path, monkeypatch) -> None:
    from auditor import dev_moved

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED})
    _validated(out)
    _follow(out, (1, "a"))
    dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    def view(u: str) -> dict:
        return {**GREEN, "headRefOid": "h2"}

    server = MovedServer(merge_bot.Unanswered("POST /audit/validate_patch: TimeoutError"))
    rep = merge_bot.run(out, WHO, ask=server, view=view, now=NOW)
    assert "running" in rep.left[_url(1, "a")] and len(server.validations) == 1
    no = {"would_merge": False, "agent": GROK, "reasons": ["no validate_patch run matches yet"]}
    rep = merge_bot.run(out, WHO, ask=Server({1: no}), view=view, now=NOW + timedelta(hours=1))
    assert "no validate_patch run" in rep.left[_url(1, "a")]
    assert not dev_moved.problem(out, _url(1, "a"), "h1") and not dev_moved.problem(out, _url(1, "a"), "h2")


def test_a_call_that_fails_before_the_server_answers_is_tried_again_a_few_times_then_left(
        out: Path, monkeypatch) -> None:
    from auditor import dev_moved

    _github(monkeypatch, {"h1": REFUSED, "h2": merge_bot.Unanswered("gh api compare: HTTP 502")})
    _follow(out, (1, "a"))
    dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    server = MovedServer()
    def view(u: str) -> dict:
        return {**GREEN, "headRefOid": "h2"}

    for n in range(dev_moved.TRIES):
        rep = merge_bot.run(out, WHO, ask=server, view=view, now=NOW + timedelta(hours=n))
        assert "couldn't be read" in rep.left[_url(1, "a")] and not rep.stopped
    assert "left for its author" in rep.left[_url(1, "a")] and _url(1, "a") not in dev_moved.load(out)
    assert server.validations == []


def _gh_answers(monkeypatch, calls: list[str], diff: bytes = b"+x = 1\r\n") -> None:
    import subprocess

    def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
        assert "encoding" not in kw and "text" not in kw
        path = cmd[-1]
        calls.append(path)
        bodies = {"repos/acme/a/commits/h2": b'{"sha": "c2"}',
                  "repos/acme/a/compare/dev...c2": b'{"merge_base_commit": {"sha": "b0"}}',
                  "repos/acme/a/compare/b0...c2": diff}
        body = bodies[path]
        return subprocess.CompletedProcess(cmd, 0, body, b"")
    monkeypatch.setattr(merge_bot.subprocess, "run", run)


def test_github_s_diff_is_read_as_bytes_so_crlf_lines_keep_their_carriage_returns(monkeypatch) -> None:
    calls: list[str] = []
    _gh_answers(monkeypatch, calls)
    assert merge_bot.gh_compare("acme/a", "h2") == ("b0", "+x = 1\r\n")


def test_the_diff_is_read_between_the_merge_base_and_head_commit_the_base_came_from(monkeypatch) -> None:
    calls: list[str] = []
    _gh_answers(monkeypatch, calls)
    assert merge_bot.gh_compare("acme/a", "h2") == ("b0", "+x = 1\r\n")
    # the diff is pinned to the commits the base was read from: a dev or head push between calls can't split them
    assert calls == ["repos/acme/a/commits/h2", "repos/acme/a/compare/dev...c2", "repos/acme/a/compare/b0...c2"]


def test_an_author_token_that_cant_be_had_counts_as_a_failed_try(out: Path, monkeypatch) -> None:
    from auditor import dev_moved

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED})
    _validated(out)
    _follow(out, (1, "a"))
    dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    server = MovedServer(OSError("session store unreadable"))
    def view(u: str) -> dict:
        return {**GREEN, "headRefOid": "h2"}

    for n in range(dev_moved.TRIES):
        rep = merge_bot.run(out, WHO, ask=server, view=view, now=NOW + timedelta(hours=n))
        assert "token couldn't be had" in rep.left[_url(1, "a")]
    assert _url(1, "a") not in dev_moved.load(out) and len(server.validations) == dev_moved.TRIES


# ── disjoint-file batching (up to MAX_DISJOINT_MERGES_PER_REPO per repo per pass) ───────────────────────────────


def test_disjoint_prs_in_same_repo_all_merge_in_one_pass(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"), (3, "a"))
    files = {_url(1, "a"): {"a.py"}, _url(2, "a"): {"b.py"}, _url(3, "a"): {"c.py"}}
    server = Server({1: YES, 2: YES, 3: YES})
    rep = _run(out, server, files_fn=files.get)
    assert rep.merged == [_url(1, "a"), _url(2, "a"), _url(3, "a")]
    assert [n for _, n, _ in server.asked] == [1, 2, 3]
    assert rep.later == {}


def test_overlapping_pr_is_deferred_while_disjoint_sibling_still_merges(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"), (3, "a"))
    files = {
        _url(1, "a"): {"shared.py", "a.py"},
        _url(2, "a"): {"shared.py", "b.py"},
        _url(3, "a"): {"c.py"},
    }
    server = Server({1: YES, 2: YES, 3: YES})
    rep = _run(out, server, files_fn=files.get)
    assert rep.merged == [_url(1, "a"), _url(3, "a")]
    assert [n for _, n, _ in server.asked] == [1, 3]
    assert "overlaps" in rep.later[_url(2, "a")]


def test_disjoint_batch_respects_max_per_repo_cap(out: Path) -> None:
    assert merge_bot.MAX_DISJOINT_MERGES_PER_REPO == 5
    _follow(out, *((n, "a") for n in range(1, 7)))
    files = {_url(n, "a"): {f"mod_{n}.py"} for n in range(1, 7)}
    server = Server(dict.fromkeys(range(1, 7), YES))
    rep = _run(out, server, files_fn=files.get)
    assert rep.merged == [_url(n, "a") for n in range(1, 6)]
    assert [n for _, n, _ in server.asked] == [1, 2, 3, 4, 5]
    assert "reached 5 disjoint merges" in rep.later[_url(6, "a")]

    with pytest.raises(ValueError, match="max_per_repo"):
        _run(out, _never, max_per_repo=0)


@pytest.mark.parametrize("bad_files", [None, set()])
def test_unknown_or_empty_changed_files_fails_safe_to_one_merge_per_repo(out: Path, bad_files) -> None:
    _follow(out, (1, "a"), (2, "a"), (3, "a"))
    files = {_url(1, "a"): bad_files, _url(2, "a"): {"b.py"}, _url(3, "a"): {"c.py"}}
    server = Server({1: YES, 2: YES, 3: YES})
    rep = _run(out, server, files_fn=files.get)
    assert rep.merged == [_url(1, "a")]
    assert _url(2, "a") in rep.later and _url(3, "a") in rep.later

    # Also fail safe when a later candidate's own file set is unknown, while a third disjoint PR still merges
    out2 = out / "cand_unknown"
    (out2 / "pack_loop").mkdir(parents=True)
    _follow(out2, (1, "a"), (2, "a"), (3, "a"))
    files2 = {_url(1, "a"): {"a.py"}, _url(2, "a"): bad_files, _url(3, "a"): {"c.py"}}
    server2 = Server({1: YES, 2: YES, 3: YES})
    rep2 = _run(out2, server2, files_fn=files2.get)
    assert rep2.merged == [_url(1, "a"), _url(3, "a")]
    assert "changed files unknown" in rep2.later[_url(2, "a")]


def test_uncertain_merge_halts_further_merges_in_same_repo_even_with_disjoint_files(out: Path) -> None:
    _follow(out, (1, "a"), (2, "a"), (3, "b"))
    files = {_url(1, "a"): {"a.py"}, _url(2, "a"): {"b.py"}, _url(3, "b"): {"c.py"}}
    server = Server({1: YES, 2: YES, 3: YES})

    def flaky(method: str, path: str, body: dict | None, agent: str) -> dict:
        if method == "POST" and body and body["pr"] == 1:
            raise merge_bot.Unanswered("timed out after POST")
        return server(method, path, body, agent)

    rep = _run(out, flaky, files_fn=files.get)
    assert rep.merged == [_url(3, "b")]
    assert "timed out" in rep.left[_url(1, "a")]
    assert "just moved" in rep.later[_url(2, "a")]


def test_file_lookup_exception_halts_repo_post_merge_and_defers_candidate_pre_merge(out: Path, caplog) -> None:
    # Post-merge lookup raising after PR #1 merges must log, halt repo a, and let repo b continue.
    _follow(out, (1, "a"), (2, "a"), (3, "b"))
    files = {_url(2, "a"): {"b.py"}, _url(3, "b"): {"c.py"}}

    def post_boom(url: str) -> set[str] | None:
        if url == _url(1, "a"):
            raise OSError("gh unavailable")
        return files.get(url)

    server = Server({1: YES, 2: YES, 3: YES})
    with caplog.at_level("WARNING", logger="auditor.merge_bot"):
        rep = _run(out, server, files_fn=post_boom)
    assert rep.merged == [_url(1, "a"), _url(3, "b")]
    assert "just moved" in rep.later[_url(2, "a")]
    assert any("gh unavailable" in r.getMessage() for r in caplog.records)

    # Pre-merge lookup raising for PR #2 must log, defer PR #2, and still let disjoint PR #3 merge.
    out2 = out / "pre_boom"
    (out2 / "pack_loop").mkdir(parents=True)
    _follow(out2, (1, "a"), (2, "a"), (3, "a"))
    files2 = {_url(1, "a"): {"a.py"}, _url(3, "a"): {"c.py"}}

    def pre_boom(url: str) -> set[str] | None:
        if url == _url(2, "a"):
            raise OSError("gh pre-merge failure")
        return files2.get(url)

    caplog.clear()
    server2 = Server({1: YES, 2: YES, 3: YES})
    with caplog.at_level("WARNING", logger="auditor.merge_bot"):
        rep2 = _run(out2, server2, files_fn=pre_boom)
    assert rep2.merged == [_url(1, "a"), _url(3, "a")]
    assert "changed files unknown" in rep2.later[_url(2, "a")]
    assert any("gh pre-merge failure" in r.getMessage() for r in caplog.records)


def test_gh_pr_files_parses_renames_and_fails_safe_on_errors_or_truncation(monkeypatch) -> None:
    import subprocess

    assert merge_bot.gh_pr_files("https://evil.example/acme/a/pull/1") is None
    assert merge_bot.gh_pr_files("not-a-url") is None

    def _run_returning(rc: int, stdout: str, stderr: str = ""):
        def fake(cmd: list[str], **kw) -> subprocess.CompletedProcess:
            assert cmd == ["gh", "api", "repos/acme/a/pulls/7/files?per_page=100"]
            return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
        monkeypatch.setattr(merge_bot.subprocess, "run", fake)

    # Normal files + rename (previous_filename included)
    _run_returning(0, json.dumps([
        {"filename": "auditor/new.py", "previous_filename": "auditor/old.py"},
        {"filename": "tests/test_new.py"},
    ]))
    assert merge_bot.gh_pr_files(_url(7, "a")) == {"auditor/new.py", "auditor/old.py", "tests/test_new.py"}

    # Truncated (>= 100 files) -> None
    _run_returning(0, json.dumps([{"filename": f"f{i}.py"} for i in range(100)]))
    assert merge_bot.gh_pr_files(_url(7, "a")) is None

    # Empty, non-zero exit, invalid JSON, subprocess error -> None
    for rc, out_text in [(0, "[]"), (1, ""), (0, "{not-json"), (0, '[{"filename": ""}]')]:
        _run_returning(rc, out_text, "err")
        assert merge_bot.gh_pr_files(_url(7, "a")) is None

    def _boom(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="gh", timeout=60)

    monkeypatch.setattr(merge_bot.subprocess, "run", _boom)
    assert merge_bot.gh_pr_files(_url(7, "a")) is None


def test_gh_pr_files_preserves_whitespace_in_paths_and_rejects_blank(out: Path, monkeypatch) -> None:
    import subprocess

    responses = {
        "repos/acme/a/pulls/1/files?per_page=100": [
            {"filename": " foo.py", "previous_filename": " old.py "},
            {"filename": "bar.py ", "previous_filename": "   "},
        ],
        "repos/acme/a/pulls/2/files?per_page=100": [
            {"filename": "foo.py"},
        ],
        "repos/acme/a/pulls/7/files?per_page=100": [
            {"filename": "   "},
        ],
    }

    def fake(cmd: list[str], **kw) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(cmd, 0, json.dumps(responses[cmd[2]]), "")

    monkeypatch.setattr(merge_bot.subprocess, "run", fake)

    assert merge_bot.gh_pr_files(_url(1, "a")) == {" foo.py", " old.py ", "bar.py "}
    assert merge_bot.gh_pr_files(_url(7, "a")) is None

    _follow(out, (1, "a"), (2, "a"))
    server = Server({1: YES, 2: YES})
    rep = _run(out, server, files_fn=None)
    assert rep.merged == [_url(1, "a"), _url(2, "a")]
    assert rep.later == {}


# ── a PR its author's own later session pushed to (auditor/followup_heads.py) ───────────────────────────────────

OPENED, FIXED = _diff("a = 0", "x = 1"), _diff("a = 0", "x = 1", "y = 2")  # a CI fix changed the PR's own lines


class NoCredit(MovedServer):
    """Decide credits no agent until validate_patch has run; its merge is never asked for here."""

    def __call__(self, method: str, path: str, body: dict | None, agent: str) -> dict:
        assert path == "/audit/validate_patch" or method == "GET"
        return super().__call__(method, path, body, agent)


def _at(head: str):
    return lambda _u: {**GREEN, "headRefOid": head}


def test_what_the_authors_own_sessions_pushed_is_validated_once_as_the_author(out: Path, monkeypatch) -> None:
    from auditor import followup_heads

    asked = _github(monkeypatch, {"h1": OPENED, "h3": FIXED})
    _validated(out, OPENED)
    _follow(out, (1, "a"))
    url = _url(1, "a")
    followup_heads.mark(out, url, start="h1", head="h2", agent=GROK, now=NOW)
    followup_heads.mark(out, url, start="h2", head="h3", agent=GROK, now=NOW)  # a second fix goes on from the first
    server = NoCredit()
    rep = merge_bot.run(out, WHO, ask=server, view=_at("h3"), now=NOW)
    assert server.validations == [({"repo": "a", "patch": FIXED, "pack_ids": ["p-1", "p-2"], "base_ref": "base-h3",
                                    "agent": GROK, "replay": True}, GROK)]
    assert asked == ["h1", "h3"] and "is validated" in rep.left[url]
    # once a head, whatever it answered
    merge_bot.run(out, WHO, ask=Server({1: {"would_merge": False}}), view=_at("h3"), now=NOW + timedelta(hours=1))
    assert followup_heads.due(out, url, "h3", GROK) == ""
    # and a later session's push still leads back to the diff the author validated
    followup_heads.mark(out, url, start="h3", head="h4", agent=GROK, now=NOW)
    assert followup_heads.due(out, url, "h4", GROK) == "h1"


@pytest.mark.parametrize(("start", "head", "ran"), [
    ("h1", "other", GROK),  # someone pushed after the session: the head isn't the one it left
    ("other", "h3", GROK),  # someone pushed before it: the author never validated what it started on
    ("h1", "h3", "claude-code:claude-opus-5.5"),  # the opening diff was validated by another agent
])
def test_a_diff_anyone_else_had_a_hand_in_is_never_validated_as_the_author(
        out: Path, monkeypatch, start: str, head: str, ran: str) -> None:
    from auditor import followup_heads

    _github(monkeypatch, {"h1": OPENED, "h3": FIXED, "other": _diff("a = 0", "z = 9")})
    _validated(out, OPENED, agent=ran)
    _follow(out, (1, "a"))
    followup_heads.mark(out, _url(1, "a"), start=start, head="h3", agent=GROK, now=NOW)
    server = NoCredit()
    server.routes = {1: {"would_merge": False}}
    merge_bot.run(out, WHO, ask=server, view=_at(head), now=NOW)
    assert server.validations == []


def test_a_full_validator_costs_no_try_and_other_failures_end_after_a_few(out: Path, monkeypatch) -> None:
    from auditor import followup_heads

    _github(monkeypatch, {"h1": OPENED, "h3": FIXED})
    _validated(out, OPENED)
    _follow(out, (1, "a"))
    url = _url(1, "a")
    followup_heads.mark(out, url, start="h1", head="h3", agent=GROK, now=NOW)
    busy = NoCredit(merge_bot.Unanswered("POST /audit/validate_patch answered 429"))
    for n in range(5):
        merge_bot.run(out, WHO, ask=busy, view=_at("h3"), now=NOW + timedelta(hours=n))
    assert len(busy.validations) == 5 and followup_heads.due(out, url, "h3", GROK)
    down = NoCredit(merge_bot.Unanswered("POST /audit/validate_patch: ConnectionRefusedError"))
    down.routes = {1: {"would_merge": False}}
    for n in range(5, 10):
        merge_bot.run(out, WHO, ask=down, view=_at("h3"), now=NOW + timedelta(hours=n))
    assert len(down.validations) == followup_heads.TRIES


@pytest.mark.parametrize("answer", [None, {"passed": False, "failure_summary": ["FAILED t"]},
                                    merge_bot.Unanswered("POST /audit/validate_patch: TimeoutError")])
def test_a_dev_merge_by_the_authors_session_is_validated_once_not_once_a_way(out: Path, monkeypatch, answer) -> None:
    from auditor import dev_moved, followup_heads

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED})
    _validated(out)
    _follow(out, (1, "a"))
    url = _url(1, "a")
    dev_moved.mark(out, url, "h1", "dev_moved_here", now=NOW)
    followup_heads.mark(out, url, start="h1", head="h2", agent=GROK, now=NOW)  # the conflict session's own push
    server = NoCredit(answer)
    server.routes = {1: {"would_merge": False}}
    for n in range(3):
        merge_bot.run(out, WHO, ask=server, view=_at("h2"), now=NOW + timedelta(hours=n))
    assert len(server.validations) == 1


def test_a_suspended_author_costs_no_try(out: Path, monkeypatch) -> None:
    from auditor import followup_heads, suspension

    _github(monkeypatch, {"h1": OPENED, "h3": FIXED})
    _validated(out, OPENED)
    _follow(out, (1, "a"))
    url = _url(1, "a")
    followup_heads.mark(out, url, start="h1", head="h3", agent=GROK, now=NOW)
    suspension.suspend(reason="too many reverts this week", agent=GROK, output_dir=out)
    refused = NoCredit(merge_bot.Unanswered("POST /audit/validate_patch answered 423"))
    refused.routes = {1: {"would_merge": False}}
    for n in range(4):
        rep = merge_bot.run(out, WHO, ask=refused, view=_at("h3"), now=NOW + timedelta(hours=n))
    assert refused.validations == [] and "suspended" in rep.left[url]
    monkeypatch.setattr(suspension, "covering", lambda *_a, **_k: None)  # resumed
    server = NoCredit()
    merge_bot.run(out, WHO, ask=server, view=_at("h3"), now=NOW + timedelta(hours=4))
    assert len(server.validations) == 1


@pytest.mark.parametrize("dev_merge", [False, True])
def test_every_pack_the_opening_diff_was_validated_for_is_sent_again(out: Path, monkeypatch, dev_merge: bool) -> None:
    """Its packs may have resolved in several runs, one with the shared token: decide counts them all, so a run on the
    next diff without one of them would be judged at a lower tier."""
    from auditor import dev_moved, followup_heads, merge_trust

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED if dev_merge else FIXED})
    for pack, agent in (("p-high", GROK), ("p-shared", ""), ("p-low", GROK)):
        assert merge_trust.record(out, repo="a", patch=REFUSED, agent=agent, base_sha="b0",
                                  packs=[{"id": pack, "class": "c"}])
    _follow(out, (1, "a"))
    if dev_merge:
        dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    else:
        followup_heads.mark(out, _url(1, "a"), start="h1", head="h2", agent=GROK, now=NOW)
    server = NoCredit()
    merge_bot.run(out, WHO, ask=server, view=_at("h2"), now=NOW)
    ((body, agent),) = server.validations
    assert body["pack_ids"] == ["p-high", "p-shared", "p-low"] and body["replay"] is True and agent == GROK


@pytest.mark.parametrize("dev_merge", [False, True])
def test_an_opening_diff_two_agents_validated_credits_neither_with_the_next_one(
        out: Path, monkeypatch, dev_merge: bool) -> None:
    """Decide credits nobody with a diff two agents validated: a replay of the next one must not pick one of them."""
    from auditor import dev_moved, followup_heads

    _github(monkeypatch, {"h1": REFUSED, "h2": MERGED if dev_merge else FIXED})
    _validated(out, REFUSED)
    _validated(out, REFUSED, agent="claude-code:claude-opus-5.5")
    _follow(out, (1, "a"))
    if dev_merge:
        dev_moved.mark(out, _url(1, "a"), "h1", "dev_moved_here", now=NOW)
    else:
        followup_heads.mark(out, _url(1, "a"), start="h1", head="h2", agent=GROK, now=NOW)
    server = NoCredit()
    server.routes = {1: {"would_merge": False}}
    merge_bot.run(out, WHO, ask=server, view=_at("h2"), now=NOW)
    assert server.validations == []


class Actions:
    """GitHub Actions for :func:`merge_bot.rerun_dev`: one failed dev push run behind each check."""

    def __init__(self, newest: str = "completed", older: tuple[str, ...] = (), **run) -> None:
        self.run = {"event": "push", "head_branch": "dev", "status": "completed", "run_attempt": 1, "workflow_id": 9, **run}
        self.newest = newest  # the status of the workflow's newest push run on dev
        self.older = older  # the statuses of its other runs there, whatever started them
        self.reruns: list[str] = []

    def __call__(self, path: str, *args: str) -> dict:
        if path.endswith("/rerun-failed-jobs"):
            assert args == ("--method", "POST")
            self.reruns.append(path)
            self.run["run_attempt"] += 1
            return {}
        if "/check-runs?" in path:
            return {"check_runs": [{"conclusion": "failure",
                                    "details_url": "https://github.com/acme/a/actions/runs/77/job/5"}]}
        if path.startswith("repos/acme/a/actions/workflows/9/runs?"):
            runs = [{"id": 78, "event": "push", "status": self.newest},
                    *({"event": "schedule", "status": status} for status in self.older)]
            query = parse_qs(urlsplit(path).query)
            assert query["branch"] == ["dev"]
            if event := query.get("event"):  # as GitHub filters
                runs = [r for r in runs if r["event"] == event[0]]
            return {"workflow_runs": runs[:int(query["per_page"][0])]}
        assert path == "repos/acme/a/actions/runs/77"
        return self.run


def test_a_failed_run_on_dev_is_rerun_once_ever() -> None:
    gh = Actions()
    assert merge_bot.rerun_dev("acme/a", {"pytest (2)": "d1", "pytest (4)": "d1"}, gh=gh) == [77]
    assert merge_bot.rerun_dev("acme/a", {"pytest (2)": "d1"}, gh=gh) == []
    assert gh.reruns == ["repos/acme/a/actions/runs/77/rerun-failed-jobs"]


@pytest.mark.parametrize("run", [{"event": "pull_request"}, {"head_branch": "main"}, {"status": "in_progress"},
                                 {"run_attempt": 2}])
def test_only_a_finished_first_push_run_on_dev_is_rerun(run: dict) -> None:
    gh = Actions(**run)
    assert merge_bot.rerun_dev("acme/a", {"pytest": "d1"}, gh=gh) == [] and gh.reruns == []


def test_a_failed_run_is_not_rerun_while_a_newer_one_runs_on_dev() -> None:
    gh = Actions(newest="in_progress")  # with cancel-in-progress, a rerun would cancel it: the fix's own run, say
    assert merge_bot.rerun_dev("acme/a", {"pytest": "d1"}, gh=gh) == [] and gh.reruns == []
    gh.newest = "completed"
    assert merge_bot.rerun_dev("acme/a", {"pytest": "d1"}, gh=gh) == [77]


@pytest.mark.parametrize("status", ["in_progress", "queued", "waiting", "pending"])
def test_a_failed_run_is_not_rerun_while_a_run_another_event_started_is_unfinished(status: str) -> None:
    gh = Actions(older=("completed", status))
    assert merge_bot.rerun_dev("acme/a", {"pytest": "d1"}, gh=gh) == [] and gh.reruns == []


def test_a_rerun_github_refuses_leaves_the_pass_standing() -> None:
    def refused(*_a):
        raise subprocess.CalledProcessError(1, "gh")
    assert merge_bot.rerun_dev("acme/a", {"pytest": "d1"}, gh=refused) == []


def test_a_merge_refused_for_a_red_dev_starts_the_failed_run_again(out: Path, monkeypatch) -> None:
    _follow(out, (1, "a"))
    asked: list[tuple[str, dict]] = []
    monkeypatch.setattr(merge_bot, "rerun_dev", lambda slug, red: asked.append((slug, red)) or [77])

    def ask(method: str, path: str, body: dict | None, agent: str) -> dict:
        if method == "GET":
            return {"route": YES}
        return {"merged": False, "outcome": "refused", "codes": ["dev_red"], "red_on_dev": {"pytest": "d1"},
                "reasons": ["dev is red (pytest at d1)"]}
    rep = _run(out, ask)
    assert asked == [("acme/a", {"pytest": "d1"})] and "started again, once" in rep.left[_url(1, "a")]
    assert rep.merged == []


def test_http_error_response_is_closed_on_409_path(monkeypatch) -> None:
    import io
    import urllib.error
    from email.message import Message

    from auditor import http_open

    class TrackingBody(io.BytesIO):
        def __init__(self, data: bytes) -> None:
            super().__init__(data)
            self.was_closed = False

        def close(self) -> None:
            self.was_closed = True
            super().close()

    body = TrackingBody(json.dumps({"detail": {"merged": False, "outcome": "refused", "reasons": ["conflict"]}}).encode())
    err = urllib.error.HTTPError("https://audit.example/audit/autonomy/merge", 409, "Conflict", Message(), body)

    def fake_urlopen(_req, timeout=None):
        raise err

    monkeypatch.setattr(http_open, "urlopen", fake_urlopen)
    call = merge_bot.api("https://audit.example")
    got = call("POST", "/audit/autonomy/merge", {"repo": "demo", "pr": 1}, "")
    assert got == {"merged": False, "outcome": "refused", "reasons": ["conflict"]}
    assert body.was_closed
