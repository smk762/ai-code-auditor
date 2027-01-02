"""PRs parked until dev is fixed (auditor/dev_blocked.py): who lets them go, when, and that no session is paid for
while they wait."""
from __future__ import annotations

import functools
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import dev_blocked, dev_moved, pack_loop, pr_labels, pr_scanner, unblock

SLUG = "acme/demo"
URL = f"https://github.com/{SLUG}/pull/1"
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
PARKED = {"state": "OPEN", "headRefName": "fix/x", "headRefOid": "h1", "labels": [{"name": "blocked-by-dev"}],
          "statusCheckRollup": [{"name": "bake", "status": "COMPLETED", "conclusion": "FAILURE"}]}
RED = {**PARKED, "labels": []}


def _run(name: str, conclusion: str, at: str, status: str = "completed") -> dict:
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": f"2026-12-22T{at}:00Z",
            "completed_at": f"2026-12-22T{at}:30Z" if status == "completed" else None}


def _api(pr: list[dict], dev: list[dict], behind: int = 27):
    def api(path: str, _jq: str) -> list[dict]:
        if "/compare/" in path:
            return [{"behind_by": behind}]
        if "/statuses" in path:
            return []
        return dev if "/commits/dev/" in path else pr
    return api


def test_a_record_holding_a_unicode_line_break_is_read_whole(monkeypatch):
    rows = [{"name": "build\x85docs\u2028x"}, {"name": "web"}]
    out = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=out))
    assert dev_blocked.gh_api("repos/acme/demo/commits/dev/check-runs", ".check_runs[]") == rows


FAILED = [_run("bake", "failure", "06:46"), _run("web", "success", "06:46")]


@pytest.mark.parametrize(("pr", "dev", "behind", "want"), [
    # the incident: dev's last run was green, but from before the release that broke the check
    (FAILED, [_run("bake", "success", "05:00")], 27, "wait"),
    (FAILED, [_run("bake", "success", "07:57")], 27, "merge"),
    (FAILED, [_run("bake", "failure", "07:57")], 27, "wait"),
    (FAILED, [_run("bake", "", "07:57", "in_progress")], 27, "wait"),
    (FAILED, [_run("web", "success", "07:57")], 27, "wait"),  # dev never ran the red check
    (FAILED, [_run("bake", "success", "07:57"), _run("bake", "failure", "08:30")], 27, "wait"),  # its newest run counts
    ([*FAILED, _run("lint", "failure", "06:46")], [_run("bake", "success", "07:57")], 27, "wait"),  # one of two
    (FAILED, [_run("bake", "success", "07:57")], 0, "clear"),  # it holds all of a fixed dev and is red: its own failure
    (FAILED, [_run("bake", "failure", "07:57")], 0, "wait"),  # it holds all of dev, and dev is broken too
    (FAILED, [_run("bake", "success", "05:00")], 0, "wait"),
    (FAILED, [_run("bake", "skipped", "07:57")], 27, "wait"),  # a skipped run tested nothing
    (FAILED, [{**_run("bake", "success", "06:40"), "completed_at": "2026-12-22T06:50:00Z"}], 27, "wait"),  # began before
    ([*FAILED, _run("bake", "failure", "08:10")], [_run("bake", "success", "07:57")], 27, "merge"),  # rerun, same failure
    ([*FAILED, _run("bake", "success", "07:00"), _run("bake", "failure", "08:10")],
     [_run("bake", "success", "07:57")], 27, "wait"),  # it passed between: a new failure
    ([*FAILED, _run("bake", "success", "07:00")], [], 27, "clear"),  # a re-run passed
    ([*FAILED, _run("bake", "", "07:00", "in_progress")], [], 27, "wait"),
    # a check still running may fail, so it holds the merge even when dev has fixed the red one
    ([*FAILED, _run("deploy", "", "06:46", "waiting")], [_run("bake", "success", "07:57")], 27, "wait"),
])
def test_when_a_parked_pr_is_let_go(pr, dev, behind, want) -> None:
    assert dev_blocked.verdict(SLUG, "h1", _api(pr, dev, behind), NOW)[0] == want


def test_a_next_line_character_inside_a_record_does_not_split_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-c13e2360c2: str.splitlines also breaks at U+0085, so a record with that character raw
    inside a field was cut in two, json.loads failed, and the whole read failed with it."""
    record = {"title": "a\x85b", "n": 1}
    line = json.dumps(record, ensure_ascii=False)
    monkeypatch.setattr(dev_blocked.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=line + "\n"))
    assert dev_blocked.gh_api("repos/o/r/pulls", ".") == [record]


def test_a_check_still_running_holds_merge_and_clear() -> None:
    """Dev has passed every red check, but another check on the PR is still in progress and may fail.
    Merging, or clearing because the branch already holds all of dev, would let the PR go before that check finishes."""
    pr = [*FAILED, _run("deploy", "", "08:00", "in_progress")]
    dev = [_run("bake", "success", "07:57")]
    what, why = dev_blocked.verdict(SLUG, "h1", _api(pr, dev, 27), NOW)
    assert (what, why) == ("wait", "deploy still running")
    # the branch already holds all of dev: that used to clear, which is the PR's own red, while deploy can still fail
    what, why = dev_blocked.verdict(SLUG, "h1", _api(pr, dev, 0), NOW)
    assert (what, why) == ("wait", "deploy still running")


def test_a_red_commit_status_counts_and_the_pre_merge_review_never_does() -> None:
    def api(statuses: list[dict]):
        checks = _api([_run("bake", "success", "06:46")], [])
        return lambda path, jq: (statuses if "/h1/statuses" in path else checks(path, jq))

    assert dev_blocked.verdict(SLUG, "h1", api([_run("ext/ci", "error", "06:46")]), NOW)[0] == "wait"
    assert dev_blocked.verdict(SLUG, "h1", api([_run("pre-merge review", "failure", "06:46")]), NOW)[0] == "clear"


def test_one_still_blocked_after_the_wait_goes_to_a_person() -> None:
    api = _api(FAILED, [_run("bake", "failure", "07:57")])
    failed = datetime(2026, 12, 22, 6, 46, 30, tzinfo=UTC)
    assert dev_blocked.verdict(SLUG, "h1", api, failed + dev_blocked.WAIT - timedelta(minutes=1))[0] == "wait"
    assert dev_blocked.verdict(SLUG, "h1", api, failed + dev_blocked.WAIT)[0] == "person"


def test_a_red_run_missing_completed_at_still_dates_the_first_failure() -> None:
    """Check-run records from the forge can omit a parseable completed_at. The first red run still starts the streak
    (started_at stands in), and a later red run must not move that time or leave it unset."""
    first = {**_run("bake", "failure", "06:00"), "completed_at": "not-a-time"}
    later = _run("bake", "failure", "08:10")
    # dev went green after the first failure started, but before the later red run finished
    assert dev_blocked.verdict(SLUG, "h1", _api([first, later], [_run("bake", "success", "07:00")]), NOW)[0] == "merge"

    undated = {"name": "bake", "status": "completed", "conclusion": "failure",
               "started_at": None, "completed_at": None}
    # no time on the first red run: a later one's stamp must not become the start, or dev passing after it would merge
    assert dev_blocked.verdict(SLUG, "h1", _api([undated, later], [_run("bake", "success", "09:00")]), NOW)[0] == "wait"

    old = {**_run("bake", "failure", "06:46"), "completed_at": None, "started_at": "2026-12-19T06:46:00Z"}
    assert dev_blocked.verdict(SLUG, "h1", _api([old], []), NOW)[0] == "person"


def test_the_newest_run_is_the_latest_in_time_not_the_last_in_text() -> None:
    """GitHub timestamps in mixed forms: '.5Z' sorts before 'Z' as text, yet .5s is later, and an offset is an instant.
    The later failing run stands for the check, so the head is red; text order would keep the earlier pass."""
    passed = {**_run("bake", "success", "06:00"), "started_at": "2026-12-25T10:00:00Z"}
    failed = {**_run("bake", "failure", "06:00"), "started_at": "2026-12-25T10:00:00.5Z"}
    assert dev_blocked.red_checks(SLUG, "h1", _api([failed, passed], [])) == ["bake"]
    assert dev_blocked.red_checks(SLUG, "h1", _api([passed, failed], [])) == ["bake"]

    # 11:00+02:00 is 09:00Z, before the failure at 10:00Z, though its text sorts after it
    passed_early = {**_run("bake", "success", "06:00"), "started_at": "2026-12-25T11:00:00+02:00"}
    failed_later = {**_run("bake", "failure", "06:00"), "started_at": "2026-12-25T10:00:00Z"}
    assert dev_blocked.red_checks(SLUG, "h1", _api([passed_early, failed_later], [])) == ["bake"]


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    monkeypatch.setattr(dev_blocked, "gh_api", lambda *_a: [])  # nothing is red on dev, unless a test says so
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "prs.json").write_text(json.dumps({URL: {
        "pack_id": "p-1", "repo": "demo", "checkout": "/x/demo", "branch": "fix/x", "model": "claude-haiku-5-5",
        "fixes": 0, "state": "", "needs_human": False}}))
    return tmp_path


def _release(out: Path, api) -> tuple[dict[str, str], list[str]]:
    did: list[str] = []

    def unlabel(url: str) -> None:
        assert "person" in did or dev_moved.problem(out, url, "h1"), "the label came off before anyone had the PR"
        did.append("unlabel")

    got = dev_blocked.release(out, unblock.selection(
        out, view=lambda _u: PARKED, max_age_s=0, now=NOW, states=(dev_blocked.STATE,), with_head=True), now=NOW, api=api, unlabel=unlabel,
                              hand_over=lambda _u, _w: did.append("person"))
    return got, did


def _release_clear(out: Path, api) -> tuple[dict[str, str], list[str]]:
    """:func:`_release` for a PR no person is to get and that isn't marked for the conflict bot when it is let go."""
    did: list[str] = []
    got = dev_blocked.release(out, [{"url": URL, "head": "h1"}], now=NOW, api=api, hand_over=_never,
                              unlabel=lambda _u: did.append("unlabel"))
    return got, did


def test_a_fixed_dev_sends_the_pr_to_the_conflict_bot(out: Path) -> None:
    got, did = _release(out, _api(FAILED, [_run("bake", "success", "07:57")]))
    assert got[URL].startswith("merge") and did == ["unlabel"]
    # with its label off, the red PR is the conflict bot's until its head moves, then its own CI's again
    assert unblock.selection(out, view=lambda _u: RED, max_age_s=0, now=NOW)[0]["state"] == "conflict"
    assert dev_moved.problem(out, URL, "h1") == dev_moved.FIXED_PROBLEM
    moved = {**RED, "headRefOid": "h2"}
    assert unblock.selection(out, view=lambda _u: moved, max_age_s=0, now=NOW)[0]["state"] == "red"
    assert dev_moved.due(out, URL, "h2") == "h1"  # and the merge bot validates the new diff


def test_a_waiting_or_unreadable_pr_keeps_its_label(out: Path) -> None:
    got, did = _release(out, _api(FAILED, [_run("bake", "failure", "07:57")]))
    assert got[URL].startswith("wait") and did == []

    def down(_path: str, _jq: str):
        raise subprocess.CalledProcessError(1, "gh")

    got, did = _release(out, down)
    assert got[URL].startswith("wait") and did == [] and dev_moved.load(out) == {}


def test_one_whose_red_check_is_its_own_is_let_go(out: Path) -> None:
    """Kept parked for being red, it would wait for ever: no session runs on it and no person is asked."""
    got, did = _release_clear(out, _api(FAILED, [_run("bake", "success", "07:57")], behind=0))
    assert got[URL].startswith("clear") and did == ["unlabel"] and dev_moved.load(out) == {}
    assert unblock.selection(out, view=lambda _u: RED, max_age_s=0, now=NOW)[0]["state"] == "red"  # its own CI's again


@pytest.mark.parametrize("dev", [[_run("bake", "failure", "07:57")], [_run("bake", "", "07:57", "in_progress")], []])
def test_one_that_holds_all_of_a_dev_not_yet_fixed_stays_parked(out: Path, dev) -> None:
    got, did = _release_clear(out, _api(FAILED, dev, behind=0))
    assert got[URL].startswith("wait") and did == []


def test_dev_breaking_again_after_the_verdict_keeps_the_label_and_leaves_no_mark(out: Path) -> None:
    for behind in (0, 27):
        reads = iter([[_run("bake", "success", "07:57")], [_run("bake", "failure", "08:30")]])

        def api(path: str, jq: str, behind: int = behind, reads=reads) -> list[dict]:
            return _api(FAILED, next(reads) if "/commits/dev/check-runs" in path else [], behind)(path, jq)

        got, did = _release_clear(out, api)
        assert got[URL].startswith("wait") and did == [] and dev_moved.load(out) == {}


def test_one_nobody_fixed_reaches_a_person_before_its_label_comes_off(out: Path) -> None:
    old = [{**_run("bake", "failure", "06:46"), "completed_at": "2026-12-19T06:46:30Z"}]
    for dev in ([], [_run("bake", "failure", "07:57")]):  # dev still broken is why a person gets it
        got, did = _release(out, _api(old, dev))
        assert got[URL].startswith("person") and did == ["person", "unlabel"]


def test_a_refused_green_pr_that_went_red_is_still_red(out: Path) -> None:
    dev_moved.mark(out, URL, "h1", "dev_moved_here", now=NOW)
    assert dev_moved.shown(out, URL, "h1", "green") == "conflict" and dev_moved.shown(out, URL, "h1", "red") == "red"


def _never(*_a, **_k):
    raise AssertionError("a parked PR got a session")


def test_a_rerun_that_never_ends_goes_to_a_person_after_the_wait() -> None:
    api = _api([*FAILED, _run("bake", "", "07:00", "queued")], [])
    failed = datetime(2026, 12, 22, 6, 46, 30, tzinfo=UTC)
    assert dev_blocked.verdict(SLUG, "h1", api, failed + dev_blocked.WAIT)[0] == "person"


def test_a_check_that_never_ends_beside_one_dev_has_passed_goes_to_a_person_after_the_wait() -> None:
    api = _api([*FAILED, _run("deploy", "", "06:46", "waiting")], [_run("bake", "success", "07:57")])
    failed = datetime(2026, 12, 22, 6, 46, 30, tzinfo=UTC)
    assert dev_blocked.verdict(SLUG, "h1", api, failed + dev_blocked.WAIT - timedelta(minutes=1))[0] == "wait"
    assert dev_blocked.verdict(SLUG, "h1", api, failed + dev_blocked.WAIT)[0] == "person"


def test_a_pr_a_person_could_not_be_given_stays_parked(out: Path, monkeypatch) -> None:
    """needs-human first, or neither label is on and the PR gets paid sessions again."""
    def refused(*_a, **_k):
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr("auditor.awaiting_evidence.GitHubHub", lambda: (_ for _ in ()).throw(RuntimeError("no token")))
    monkeypatch.setattr(pack_loop, "_gh_labels", refused)
    monkeypatch.setattr(subprocess, "run", _never)  # no comment either: the next pass would post it again
    old = [{**_run("bake", "failure", "06:46"), "completed_at": "2026-12-19T06:46:30Z"}]
    got = dev_blocked.release(out, [{"url": URL, "head": "h1"}], now=NOW, api=_api(old, []), unlabel=_never,
                              hand_over=functools.partial(pack_loop.hand_over_parked, out))
    assert got[URL].startswith("wait")


def test_a_parked_pr_handed_over_is_not_called_out_of_tries(tmp_path: Path, monkeypatch) -> None:
    gave: list[dict] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **kw: gave.append(kw))
    pack_loop.hand_over_parked(tmp_path, URL, "dev has to be fixed")
    assert gave == [{"reason": "agent-cant-fix", "must_label": True}]


def test_the_pack_loops_own_pass_lets_a_parked_pr_go_too(out: Path, monkeypatch) -> None:
    """The conflict bot may be off, or its term over, while the loop goes on parking PRs."""
    api = _api(FAILED, [_run("bake", "success", "07:57")])
    off: list[str] = []
    monkeypatch.setattr(dev_blocked, "gh_api", api)
    monkeypatch.setattr(dev_blocked.release, "__kwdefaults__", {**dev_blocked.release.__kwdefaults__, "unlabel": off.append})
    ci = functools.partial(pack_loop.ci_pass, out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0,
                           view=lambda _u: PARKED, fixer=_never, sync=lambda _r: "")
    assert ci(states_only=["red"])[0].action == "left" and off == []
    assert "merge: " in ci()[0].error and off == [URL]
    assert dev_moved.shown(out, URL, "h1", "red") == "conflict"


def test_an_agent_that_parks_a_pr_is_not_told_to_hand_it_over() -> None:
    last = unblock.steps("https://audit.example", {"repo": "demo", "number": 1, "url": URL, "branch": "fix/x",
                                                   "state": "red"})[-1]
    assert last.index("blocked-by-dev, only release") < last.index("for any other reason") < last.index("needs-human and")


def test_no_session_runs_on_a_parked_pr(out: Path, monkeypatch) -> None:
    assert unblock.state_of(PARKED) == dev_blocked.STATE and dev_blocked.STATE not in unblock.STATES
    assert unblock.state_of({**PARKED, "labels": [{"name": n} for n in ("blocked-by-dev", "human-only")]}) == "needs_human"
    monkeypatch.setattr(dev_blocked, "gh_api", _api(FAILED, []))
    r = pack_loop.ci_pass(out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: PARKED,
                          fixer=_never, sync=lambda _r: "")[0]
    assert r.action == "left" and "blocked-by-dev" in r.error
    monkeypatch.setattr(dev_blocked, "gh_api", _never)
    red_bot = pr_scanner.Bot("red_ci_bot", "red")
    rep = pr_scanner.scan(out, red_bot, binary="claude", day_usd=10, per_session_usd=3, view=lambda _u: PARKED,
                          ci=_never, spent=_never, now=NOW)
    assert rep.todo == []


def test_the_conflict_bots_pass_asks_about_parked_prs_and_a_dry_run_does_not(out: Path, monkeypatch) -> None:
    asked: list[Path] = []
    monkeypatch.setattr(dev_blocked, "release", lambda o, _items, **_k: asked.append(o) or {URL: "wait: x"})
    bot = pr_scanner.Bot("conflict_resolution_bot", "conflict")
    scan = functools.partial(pr_scanner.scan, out, bot, binary="claude", day_usd=10, per_session_usd=3,
                             view=lambda _u: PARKED, ci=_never, spent=_never, now=NOW)
    assert scan(dry_run=True).left == {} and asked == []
    assert scan().left == {URL: "blocked-by-dev: wait: x"} and asked == [out]


@pytest.mark.parametrize(("labelled", "fixes"), [(True, 0), (False, 1)])
def test_a_session_that_finds_the_cause_outside_parks_the_pr(out: Path, monkeypatch, labelled, fixes) -> None:
    """The attempt is given back only when the label went on: without it the next pass would pay again, for ever."""
    parked: list[str] = []
    monkeypatch.setattr(dev_blocked, "park", lambda _u, _c, why, **_k: parked.append(why) or labelled)
    monkeypatch.setattr(pack_loop, "needs_human", _never)

    def fixer(r, p, v, **_kw):
        r.action, r.result_line = "fix", "RESULT: blocked_by_dev bake: argus-lens 0.20.0 changed the fixture"
        return r

    pack_loop.ci_pass(out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: RED,
                      fixer=fixer, sync=lambda _r: "")
    entry = json.loads((out / "pack_loop" / "prs.json").read_text())[URL]
    assert parked == ["bake: argus-lens 0.20.0 changed the fixture"]
    assert entry["fixes"] == fixes and not entry["needs_human"]


@pytest.mark.parametrize(("pr", "dev", "want"), [
    (FAILED, [_run("bake", "failure", "05:00")], ["bake"]),
    (FAILED, [_run("bake", "failure", "05:00"), _run("bake", "success", "06:00")], []),  # dev's newest run counts
    ([*FAILED, _run("lint", "failure", "06:46")], [_run("bake", "failure", "05:00")], []),  # lint is the PR's own
    (FAILED, [], []),
    ([_run("bake", "success", "06:46")], [_run("bake", "failure", "05:00")], []),
])
def test_a_cause_is_outside_only_when_every_red_check_is_red_on_dev(pr, dev, want) -> None:
    assert dev_blocked.red_on_dev(URL, "h1", api=_api(pr, dev)) == want


def test_an_unreadable_forge_shows_no_cause_outside() -> None:
    def down(*_a):
        raise subprocess.CalledProcessError(1, "gh")

    assert dev_blocked.red_on_dev(URL, "h1", api=down) == [] and dev_blocked.red_on_dev("u/1", "h1", api=_never) == []


@pytest.mark.parametrize(("on_dev", "labelled", "fixes", "handed"), [
    (["bake"], True, 0, []), (["bake"], False, 1, ["agent-cant-fix"]), ([], True, 1, ["agent-cant-fix"])])
def test_cant_fix_parks_a_pr_whose_red_checks_are_red_on_dev_too(out: Path, monkeypatch, on_dev, labelled, fixes,
                                                                handed) -> None:
    """2026-12-22: #1709's session couldn't fix a flaky test that failed on dev as well, and a person got the PR."""
    parked: list[str] = []
    gave: list[str] = []
    answers = iter([[], on_dev])  # dev broke while the session ran: before it, the PR would have been parked unpaid
    monkeypatch.setattr(dev_blocked, "red_on_dev", lambda *_a, **_k: next(answers))
    monkeypatch.setattr(dev_blocked, "park", lambda _u, _c, why, **_k: parked.append(why) or labelled)
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, reason="", **_k: gave.append(reason))

    def fixer(r, p, v, **_kw):
        r.action, r.turns, r.result_line = "fix", 3, "RESULT: cant_fix the test is flaky"
        return r

    pack_loop.ci_pass(out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: RED,
                      fixer=fixer, sync=lambda _r: "")
    entry = json.loads((out / "pack_loop" / "prs.json").read_text())[URL]
    assert gave == handed and entry["fixes"] == fixes and bool(entry["needs_human"]) == bool(handed)
    assert parked == (["bake fails on dev too. The session's own words: the test is flaky"] if on_dev else [])


def test_a_pr_parked_again_at_the_same_head_spends_its_attempts(out: Path, monkeypatch) -> None:
    """Let go and found blocked again with nothing pushed: given back each time, the paid sessions would never end."""
    monkeypatch.setattr(dev_blocked, "park", lambda *_a, **_k: True)

    def fixer(r, p, v, **_kw):
        r.action, r.result_line = "fix", "RESULT: blocked_by_dev bake"
        return r

    def fixes(head: str) -> int:
        pack_loop.ci_pass(out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0,
                          view=lambda _u: {**RED, "headRefOid": head}, fixer=fixer, sync=lambda _r: "")
        return json.loads((out / "pack_loop" / "prs.json").read_text())[URL]["fixes"]

    assert [fixes("h1"), fixes("h1"), fixes("h2")] == [0, 1, 1]


def test_a_hand_over_that_must_label_refuses_a_url_it_cannot_label(tmp_path: Path, monkeypatch) -> None:
    """The caller keeps the PR and tries again: no comment may say a person has it."""
    ran: list = []
    monkeypatch.setattr(pack_loop.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    with pytest.raises(OSError, match="not a GitHub PR URL"):
        pack_loop.needs_human("https://git.example/o/r/pulls/7", tmp_path, "red on dev too", must_label=True)
    assert ran == []
    pack_loop.needs_human("https://git.example/o/r/pulls/7", tmp_path, "red on dev too")
    assert [c[:3] for c in ran] == [["gh", "pr", "comment"]]


def test_parking_labels_and_comments_and_never_hands_over(tmp_path: Path, monkeypatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_k: ran.append(cmd))
    put: list[tuple] = []
    assert dev_blocked.park(URL, tmp_path, "bake fails on dev", label=lambda *a: put.append(a)) is True
    assert put == [(tmp_path, SLUG, 1, ["blocked-by-dev"])]
    assert ran[-1][:3] == ["gh", "pr", "comment"] and not any(pr_labels.NEEDS_HUMAN in " ".join(c) for c in ran)

    def slow(cmd, **_k):
        raise subprocess.TimeoutExpired(cmd, 60)

    monkeypatch.setattr(subprocess, "run", slow)  # the label is on: a comment that hangs must not end the CI pass
    assert dev_blocked.park(URL, tmp_path, "x", label=lambda *_a: None) is True

    def fails(*_a):
        raise subprocess.CalledProcessError(1, "gh")

    assert dev_blocked.park(URL, tmp_path, "x", label=fails) is False


def test_labelled_at_matches_mixed_case_label_argument() -> None:
    ts = "2026-12-20T12:00:00Z"
    api = lambda _ep, _jq: [{"name": "Blocked-By-Dev", "at": ts}, {"n": 1}]
    got = dev_blocked.labelled_at("smk762/demo", 1, "Blocked-By-Dev", api)
    assert got == datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
