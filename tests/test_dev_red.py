"""A PR whose red checks fail on dev too is parked before a fix session is paid for (#1895): `pack_loop.ci_pass` asking
`dev_blocked.red_on_dev`, what lets the PR come back, and the one notice that dev is broken."""
from __future__ import annotations

import functools
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import dev_blocked, pack_loop, pr_lease, pr_scanner, watchdog

pytestmark = pytest.mark.usefixtures("crew_since_2026_12_19")

SLUG = "acme/demo"
NOW = datetime(2026, 12, 24, 21, tzinfo=UTC)


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


def _run(name: str, conclusion: str, at: str = "2026-12-24T18:00:00Z", status: str = "completed") -> dict:
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": at,
            "completed_at": at if status == "completed" else None}


def _ago(minutes: int) -> str:
    """A timestamp *minutes* before now. The wait these tests count against is :data:`dev_blocked.WAIT`, and the pass
    reads the real clock, so a date written down here names the day the test was written and fails later."""
    return (datetime.now(UTC) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Forge:
    """GitHub for the tests: each PR's red checks and labels, dev's runs, and every path that was read."""

    def __init__(self, red: dict[int, list[str]], dev: list[dict]) -> None:
        self.red, self.dev, self.read, self.labels = red, dev, [], {n: [] for n in red}
        self.heads = {n: f"h{n}" for n in red}
        self.dev_down = self.label_down = False
        self.labelled_at = ""
        self.behind = 3  # commits of dev each PR lacks
        self.pr_at = "2026-12-24T18:00:00Z"  # when the PRs' red checks last ran
        self.label_events: dict[int, str] = {}  # when this fixed forge put a label on, per PR

    def api(self, path: str, _jq: str) -> list[dict]:
        self.read.append(path)
        if "/commits/dev/" in path and self.dev_down:
            raise subprocess.CalledProcessError(1, "gh")
        if "/compare/" in path:
            return [{"behind_by": self.behind}]
        if "/events" in path:
            # a label this forge put on is an event on it: the pass parks a PR now, so the wait runs from now
            n = int(path.split("/issues/", 1)[1].split("/", 1)[0])
            at = self.label_events.get(n) or self.labelled_at
            return [{"name": "blocked-by-dev", "at": at}, {"n": 1}] if at else [{"n": 0}]
        if "/statuses" in path:
            return []
        if "/commits/dev/" in path:
            return self.dev
        n = next(n for n, head in self.heads.items() if f"/commits/{head}/" in path)
        return [_run(name, "failure", self.pr_at) for name in self.red[n]]

    def view(self, url: str) -> dict:
        n = int(url.rsplit("/", 1)[1])
        return {"state": "OPEN", "headRefName": f"fix/{n}", "headRefOid": self.heads[n],
                "labels": [{"name": x} for x in self.labels[n]],
                "statusCheckRollup": [{"name": c, "status": "COMPLETED", "conclusion": "FAILURE"} for c in self.red[n]]}

    def label(self, _cwd: Path, _slug: str, number: int, names: list[str]) -> None:
        if self.label_down:
            raise subprocess.CalledProcessError(1, "gh")
        self.labels[number] += names
        self.label_events[number] = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        if dev_blocked.pr_labels.BLOCKED_BY_DEV in names:  # the forge dates the label: when it went on
            self.labelled_at = datetime.now(UTC).isoformat()

    def dev_reads(self) -> int:
        return sum("/commits/dev/check-runs" in p for p in self.read)


class _Clock(datetime):
    """``datetime`` at :data:`NOW` for a pass that runs on it.

    The forge here stamps its runs ``2026-12-24T18:00:00Z`` and ``pack_loop.ci_pass`` asks ``dev_blocked.release``
    about a parked PR at ``datetime.now(UTC)``. On the real clock the run would be more than ``dev_blocked.WAIT``
    old two days later, so the pass would hand a PR dev is still broken for to a person and take its label off. The
    test is about what the pass does, not about the day it runs on: it runs at NOW, a few hours after the failure."""

    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture
def loop(tmp_path: Path, monkeypatch):
    """``loop(forge)`` runs one CI pass and answers with the PRs that got a session.

    The pass's clock is pinned at :data:`NOW`, the time the fixtures' dev runs are written around: a pass lets a
    parked PR go to ``dev_blocked.verdict``, which asks whether it has been blocked for ``dev_blocked.WAIT``, so on a
    real day more than 48 hours after 2026-12-24T18:00 every parked PR would read as overdue and reach a person."""
    monkeypatch.setattr(pack_loop, "datetime", _Clock)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_k: subprocess.CompletedProcess(cmd, 0, "", ""))  # comments
    (tmp_path / "pack_loop").mkdir()

    def start(forge: Forge, result: str = "RESULT: pushed", scan: bool = False, **kw) -> list[int]:
        prs = tmp_path / "pack_loop" / "prs.json"
        if not prs.exists():
            prs.write_text(json.dumps({_url(n): {
                "pack_id": f"p-{n}", "repo": "demo", "checkout": "/x/demo", "branch": f"fix/{n}",
                "model": "claude-haiku-5-5", "fixes": 0, "state": "", "needs_human": False} for n in forge.red}))
        monkeypatch.setattr(dev_blocked, "gh_api", forge.api)

        class _Clock(datetime):  # the pass runs at NOW, whatever the wall clock says
            @classmethod
            def now(cls, tz=None) -> datetime:
                return NOW

        monkeypatch.setattr(pack_loop, "datetime", _Clock)
        monkeypatch.setattr(pack_loop, "_gh_labels", forge.label)
        monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **_k: None)
        ran: list[int] = []

        def fixer(r, p, v, **_kw):
            ran.append(int(r.url.rsplit("/", 1)[1]))
            r.action, r.turns, r.result_line = "fix", 3, result
            return r

        ci = functools.partial(pack_loop.ci_pass, fixer=fixer, sync=lambda _r: "")
        if scan:
            start.rep = pr_scanner.scan(tmp_path, pr_scanner.Bot("red_ci_bot", "red"), binary="claude", day_usd=10,
                                        per_session_usd=3, view=forge.view, ci=ci, spent=lambda _n: 0.0,
                                        month=lambda: 100.0, preflight=lambda _b: "ok", now=NOW)
        else:
            start.results = ci(tmp_path, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0,
                               view=forge.view, **kw)
        return ran

    start.out = tmp_path
    start.prs = lambda: json.loads((tmp_path / "pack_loop" / "prs.json").read_text())
    return start


def test_prs_red_only_for_devs_broken_check_are_parked_with_no_session_or_attempt(loop) -> None:
    forge = Forge({1: ["adr"], 2: ["adr"], 3: ["adr"], 4: ["lint"], 5: ["adr", "lint"]},
                  [_run("adr", "failure"), _run("lint", "success")])
    assert loop(forge) == [4, 5]  # lint passes on dev: it is their own to fix
    assert forge.labels == {1: ["blocked-by-dev"], 2: ["blocked-by-dev"], 3: ["blocked-by-dev"], 4: [], 5: []}
    prs = loop.prs()
    assert [prs[_url(n)]["fixes"] for n in range(1, 6)] == [0, 0, 0, 1, 1]
    assert not any(p["needs_human"] for p in prs.values()) and pr_lease.leases(loop.out) == {}
    assert [r.action for r in loop.results[:3]] == ["left"] * 3 and "adr fails on dev too" in loop.results[0].error
    assert forge.dev_reads() == 1  # once for the repo, not once per PR


def test_the_red_ci_bot_parks_them_too(loop) -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    assert loop(forge, scan=True) == [] and forge.labels[1] == ["blocked-by-dev"]
    assert loop.prs()[_url(1)]["fixes"] == 0 and loop.rep.spent == 0


@pytest.mark.parametrize(("dev", "ran"), [
    ([], [1, 2]),  # its head has no run of the check
    ([_run("adr", "", status="in_progress")], [1, 2]),
    ([_run("adr", "cancelled")], [1, 2]),  # tested nothing
    ([_run("adr", "failure"), _run("adr", "skipped", "2026-12-24T19:00:00Z")], [1, 2]),
    ([_run("adr", "", "2026-12-24T19:00:00Z", "in_progress"), _run("adr", "failure")], []),  # the newest completed one
])
def test_only_a_completed_failure_on_devs_head_parks(loop, dev, ran) -> None:
    assert loop(Forge({1: ["adr"], 2: ["adr"]}, dev)) == ran


def test_an_unreadable_dev_or_a_label_that_wont_go_on_changes_nothing(loop) -> None:
    forge = Forge({1: ["adr"], 2: ["adr"]}, [_run("adr", "failure")])
    forge.dev_down = True
    assert loop(forge) == [1, 2] and forge.dev_reads() == 1 and forge.labels == {1: [], 2: []}
    forge.dev_down, forge.label_down = False, True
    assert loop(forge) == [1, 2] and [p["fixes"] for p in loop.prs().values()] == [2, 2]


def test_a_cant_fix_asks_dev_again_since_it_may_have_broken_meanwhile(loop, monkeypatch) -> None:
    forge = Forge({1: ["adr"], 2: ["adr"]}, [])
    api = forge.api

    def breaks_after_the_first_read(path: str, jq: str) -> list[dict]:
        got = api(path, jq)
        if "/commits/dev/check-runs" in path:
            forge.dev = [_run("adr", "failure")]
        return got

    forge.api = breaks_after_the_first_read
    assert loop(forge, "RESULT: cant_fix the check is broken") == [1]  # 2 is parked on what 1's session led to
    assert forge.labels == {1: ["blocked-by-dev"], 2: ["blocked-by-dev"]}
    assert dev_blocked.waiting(loop.prs()) == {("demo", "adr"): [_url(1), _url(2)]}


def test_a_parked_pr_comes_back_with_no_attempt_used_once_dev_passes(loop, monkeypatch) -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    forge.pr_at = _ago(60)  # red an hour ago, so the PR is well inside dev_blocked.WAIT as the pass reads the clock
    loop(forge)
    monkeypatch.setitem(dev_blocked.release.__kwdefaults__, "unlabel", lambda _u: forge.labels[1].clear())
    assert loop(forge) == [] and forge.labels[1] == ["blocked-by-dev"]  # dev still fails: it waits
    forge.dev = [_run("adr", "success", _ago(30))]
    assert loop(forge) == [] and forge.labels[1] == [] and loop.results[0].error.startswith("blocked-by-dev: merge")
    entry = loop.prs()[_url(1)]
    assert entry["fixes"] == 0 and not entry["needs_human"] and not entry["dev_red"]
    loop(forge)
    assert loop.results[0].state == "conflict"  # dev, which has the fix, is merged in next


def test_a_let_go_pr_red_on_its_own_account_gets_its_session_on_the_next_pass(loop, monkeypatch) -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    monkeypatch.setitem(dev_blocked.release.__kwdefaults__, "unlabel", lambda _u: forge.labels[1].clear())
    loop(forge)
    forge.behind = 0
    assert loop(forge) == [] and forge.labels[1] == ["blocked-by-dev"]  # dev still fails: not let go to be parked again
    forge.dev = [_run("adr", "success", "2026-12-24T19:00:00Z")]
    assert loop(forge) == [] and loop.results[0].error.startswith("blocked-by-dev: clear") and forge.labels[1] == []
    assert loop(forge, scan=True) == [1] and forge.labels[1] == []


def test_a_pr_whose_blocker_is_gone_but_red_on_dev_too_is_parked_for_dev_once(loop, monkeypatch) -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    forge.labels[1] = ["waiting-for-pr"]
    api = forge.api
    monkeypatch.setattr(forge, "api", lambda path, jq: [{"body": "", "draft": False}] if path.endswith("/pulls/1")
                        else api(path, jq))
    monkeypatch.setitem(dev_blocked.release.__kwdefaults__, "unlabel", lambda _u: forge.labels[1].clear())
    seen = []
    for _ in range(4):
        assert loop(forge) == []
        seen.append(list(forge.labels[1]))
    assert seen == [[], ["blocked-by-dev"], ["blocked-by-dev"], ["blocked-by-dev"]]


def test_the_pr_that_fixes_dev_is_worked_when_red_for_anything_else_or_its_label_is_taken_off(loop) -> None:
    forge = Forge({1: ["lint"], 2: ["adr"]}, [_run("adr", "failure"), _run("lint", "success")])
    assert loop(forge) == [1]  # 1 fixes adr and fails lint. 2 is a first try at adr that failed
    assert forge.labels[2] == ["blocked-by-dev"]
    forge.labels[2].clear()  # a person wants it worked
    assert loop(forge, urls=[_url(2)]) == [2] and forge.labels[2] == []
    forge.heads[2] = "h2-pushed"
    assert loop(forge, urls=[_url(2)]) == [] and forge.labels[2] == ["blocked-by-dev"]


def test_a_person_is_told_after_the_wait_counted_from_the_parking() -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    parked = datetime(2026, 12, 28, 9, tzinfo=UTC)  # days after the check failed
    forge.labelled_at = parked.isoformat()

    def asked(at: datetime) -> list[str]:
        gave: list[str] = []
        dev_blocked.release(Path("/nowhere"), [{"url": _url(1), "head": "h1"}], now=at, api=forge.api,
                            unlabel=lambda _u: None, hand_over=lambda _u, why: gave.append(why))
        return gave

    assert asked(parked + timedelta(hours=1)) == []
    assert "dev has to be fixed" in asked(parked + dev_blocked.WAIT)[0]


def test_one_notice_per_repo_and_check_once_three_prs_wait(loop, monkeypatch) -> None:
    sent: list[str] = []

    def notices() -> list[str]:
        checks = watchdog.check_dev_red(output_dir=loop.out)
        return watchdog.alert(checks, loop.out, notify=lambda s: sent.append(s["summary"]))["notices"]

    forge = Forge({n: ["suite: adr"] for n in range(1, 5)}, [_run("suite: adr", "failure")])
    loop(forge, urls=[_url(1), _url(2)])
    assert notices() == [] and sent == []
    loop(forge, urls=[_url(3)])
    assert notices() == ["dev_red:demo:suite:adr"] and "3 PRs wait for it" in sent[0]
    loop(forge, urls=[_url(4)])
    assert notices() == [] and len(sent) == 1  # a fourth is no news
    assert "dev_red" in watchdog.CHECKS and watchdog.RUNNERS["dev_red"] is watchdog.check_dev_red
    for n in (1, 2):
        forge.labels[n].clear()
        forge.red[n] = []
    loop(forge, states_only=["red"])  # green, and no longer parked: they no longer count
    assert [c.status for c in watchdog.check_dev_red(output_dir=loop.out)] == ["ok"]


def test_the_conflict_bot_letting_one_go_takes_it_off_the_count(loop, monkeypatch) -> None:
    forge = Forge({1: ["adr"]}, [_run("adr", "failure")])
    loop(forge)
    assert dev_blocked.waiting(loop.prs()) == {("demo", "adr"): [_url(1)]}
    monkeypatch.setitem(dev_blocked.release.__kwdefaults__, "unlabel", lambda _u: forge.labels[1].clear())
    forge.dev = [_run("adr", "success", "2026-12-24T23:00:00Z")]
    pr_scanner.scan(loop.out, pr_scanner.Bot("conflict_resolution_bot", "conflict"), binary="claude", day_usd=10,
                    per_session_usd=3, view=forge.view, ci=lambda *_a, **_k: [], spent=lambda _n: 0.0,
                    month=lambda: 100.0, preflight=lambda _b: "ok", now=NOW)
    assert forge.labels[1] == [] and dev_blocked.waiting(loop.prs()) == {}


def _route_log(out: Path, *rows: tuple[int, str, list[str]]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    (out / "server_merges.jsonl").write_text("".join(json.dumps({
        "at": (now - timedelta(minutes=ago)).isoformat(), "repo": "demo", "outcome": outcome, "codes": codes,
        "red_on_dev": {"pytest": "d1"} if "dev_red" in codes else {}}) + "\n" for ago, outcome, codes in rows))


@pytest.mark.parametrize("rows, told", [
    ([(90, "refused", ["dev_red"]), (50, "refused", ["dev_red"]), (10, "refused", ["dev_red"])], True),
    ([(30, "refused", ["dev_red"]), (10, "refused", ["dev_red"])], False),  # not an hour yet
    ([(90, "refused", ["dev_red"]), (50, "merged", []), (10, "refused", ["dev_red"])], False),  # merged since
    ([(200, "refused", ["dev_red"]), (150, "refused", ["dev_red"])], False),  # over
    ([(300, "refused", ["dev_red"]), (10, "refused", ["dev_red"])], False),  # an earlier hold, and a new one
    ([(90, "refused", ["draft"]), (10, "refused", ["draft"])], False),
])
def test_a_red_dev_that_holds_every_merge_for_an_hour_is_told(tmp_path: Path, rows: list, told: bool) -> None:
    _route_log(tmp_path, *rows)
    got = [c for c in watchdog.check_dev_red(output_dir=tmp_path) if c.status == "warn"]
    assert [c.name for c in got] == (["dev_red:demo:merges"] if told else [])
    assert not told or "pytest" in got[0].detail
