"""PRs parked until another PR merges (auditor/waiting_pr.py): who lets them go, when, and that no session is paid for
while they wait."""
from __future__ import annotations

import functools
import json
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import dev_blocked, dev_moved, pack_loop, pr_scanner, unblock, waiting_pr

SLUG = "acme/demo"
URL = f"https://github.com/{SLUG}/pull/1592"
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)
PARKED = {"state": "OPEN", "headRefName": "fix/x", "headRefOid": "h1", "labels": [{"name": "waiting-for-pr"}],
          "statusCheckRollup": [{"name": "web", "status": "COMPLETED", "conclusion": "FAILURE"}]}
RED = {**PARKED, "labels": []}
OPEN = {"state": "open", "pr": True, "merged_at": None}
MERGED = {"state": "closed", "pr": True, "merged_at": "2026-12-22T01:42:00Z"}
CLOSED = {"state": "closed", "pr": True, "merged_at": None}
ISSUE = {"state": "open", "pr": False, "merged_at": None}


def _api(others: dict[str, dict], *, body: str = "Waiting for #1590", red: bool = True, behind: int = 27,
         labelled: str | None = "2026-12-22T01:33:44Z", in_dev: bool = True, draft: bool = False,
         created_at: str | None = None):
    """A forge holding *others* (``slug#N``); a PR it doesn't hold can't be read, as a 404 can't."""
    def api(path: str, _jq: str) -> list[dict]:
        rest = path.removeprefix("repos/")
        if rest == f"{SLUG}/pulls/1592":
            pr = {"body": body, "draft": draft}
            if created_at is not None:
                pr["created_at"] = created_at
            return [pr]
        if rest.startswith(f"{SLUG}/issues/1592/events"):
            events = [{"name": "needs-human", "at": "2026-12-01T00:00:00Z"}]
            if labelled is not None:
                events.insert(0, {"name": "waiting-for-pr", "at": labelled})
            return events
        if "/issues/" in rest:
            slug, _, n = rest.partition("/issues/")
            if f"{slug}#{n}" not in others:
                raise subprocess.CalledProcessError(1, "gh")
            return [others[f"{slug}#{n}"]]
        if "/pulls/" in rest:
            return [{"sha": "merge-sha"}]
        if rest == f"{SLUG}/compare/dev...merge-sha":
            return [{"ahead_by": 0 if in_dev else 3}]
        if rest == f"{SLUG}/compare/dev...h1":
            return [{"behind_by": behind}]
        if "/check-runs" in rest:
            return [{"name": "web", "status": "completed", "conclusion": "failure" if red else "success",
                     "started_at": "2026-12-22T01:32:29Z", "completed_at": "2026-12-22T01:33:24Z"}]
        if "/statuses" in rest:
            return []
        raise AssertionError(path)
    return api


FIX = f"{SLUG}#1590"


@pytest.mark.parametrize(("forge", "want"), [
    (_api({FIX: OPEN}), "wait"),
    (_api({FIX: MERGED}), "merge"),  # the incident, once #1590 had merged
    (_api({FIX: MERGED}, in_dev=False), "wait"),  # merged into another branch: dev doesn't have it
    (_api({FIX: MERGED}, behind=0), "clear"),  # it already holds all of dev: what is red is its own
    (_api({FIX: MERGED}, red=False), "clear"),
    (_api({FIX: CLOSED}), "person"),
    (_api({FIX: MERGED}, draft=True), "person"),  # no bot works a draft: let go, it would be nobody's
    (_api({FIX: MERGED}, draft=True, red=False), "person"),
    (_api({FIX: OPEN}, draft=True), "wait"),
    (_api({FIX: MERGED, f"{SLUG}#7": OPEN}, body="Waiting for #1590 and #7"), "wait"),  # each PR of a list counts
    (_api({FIX: OPEN}, body="**Waiting for:** #1590"), "wait"),
    (_api({FIX: MERGED, f"{SLUG}#7": OPEN}, body="Waiting for #1590. Depends on #7."), "wait"),  # one of two
    (_api({FIX: MERGED, f"{SLUG}#7": ISSUE}, body="Waiting for #1590. Depends on #7."), "merge"),
    (_api({f"{SLUG}#7": ISSUE}, body="Depends on #7."), "clear"),  # an issue is not waited for
    (_api({}, body="Red for no reason of mine."), "clear"),
    (_api({}, body="Waiting for #1592"), "clear"),  # itself
    (_api({"acme/lib#4": MERGED}, body="Waiting for lib#4"), "merge"),
    (_api({"acme/lib#4": OPEN}, body="Waiting for lib#4"), "wait"),
    (_api({}), "wait"),  # unreadable
])
def test_when_a_waiting_pr_is_let_go(forge, want) -> None:
    assert waiting_pr.verdict(SLUG, 1592, "h1", forge, NOW)[0] == want


def test_every_pr_the_waiting_line_names_is_waited_for() -> None:
    def numbers(body: str) -> list[int]:
        return [n for _, n in waiting_pr.waits_for(body, owner="o", repo="r")]

    assert numbers("Waiting for #12, #13 and #14.") == [12, 13, 14]
    assert numbers("Waiting for PRs #12 & `lib#13`") == [12, 13]
    assert numbers("**Waiting for:** #12") == numbers("**Waiting for**: #12") == numbers("Waiting for **#12**") == [12]
    assert numbers("Waiting for https://github.com/o/r/pull/12 and [#13](https://github.com/o/r/pull/13)") == [12, 13]
    assert numbers("Waiting for #12. Closes #13.\nSee #14.") == [12]
    assert numbers("Waiting for #12.\n\nDepends on #7.") == [12, 7]


def test_any_description_is_read_in_linear_time() -> None:
    started = time.perf_counter()
    for piece in ("waiting for ", "waiting for #1, ", "a", "waiting for a", "waiting for " + "a" * 600, "waiting for #1,requires-#2"):
        waiting_pr.waits_for(piece * (65_000 // len(piece)), owner="o", repo="r")
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("others", [{FIX: OPEN}, {}])
def test_one_that_waits_too_long_goes_to_a_person_a_mistyped_number_included(others) -> None:
    on = datetime(2026, 12, 22, 1, 33, 44, tzinfo=UTC)
    ask = functools.partial(waiting_pr.verdict, SLUG, 1592, "h1", _api(others))
    assert ask(on + waiting_pr.WAIT - timedelta(minutes=1))[0] == "wait"
    assert ask(on + waiting_pr.WAIT)[0] == "person"


@pytest.mark.parametrize("others", [{FIX: OPEN}, {}])
def test_missing_label_time_falls_back_to_pr_created_at_and_never_waits_forever(others, out: Path) -> None:
    created = datetime(2026, 12, 22, 1, 33, 44, tzinfo=UTC)
    ask = functools.partial(waiting_pr.verdict, SLUG, 1592, "h1",
                            _api(others, labelled=None, created_at="2026-12-22T01:33:44Z"))
    assert ask(created + waiting_pr.WAIT - timedelta(minutes=1))[0] == "wait"
    what, why = ask(created + waiting_pr.WAIT)
    assert what == "person" and "label time missing" in why
    did: list[str] = []
    waiting_pr.release(out, [{"url": URL, "head": "h1"}], now=created + waiting_pr.WAIT * 10,
                       api=_api(others, labelled="", created_at=None),
                       hand_over=lambda _u, reason: did.append(reason), unlabel=lambda _u: did.append("unlabel"))
    assert len(did) == 2 and "couldn't be read" in did[0] and did[1] == "unlabel"
    what, why = waiting_pr.verdict(SLUG, 1592, "h1", _api(others, labelled=None, created_at="not-a-date"),
                                   created + waiting_pr.WAIT)
    assert what == "person" and "couldn't be read" in why


def _events_page(path: str) -> int:
    for part in path.split("?")[-1].split("&"):
        if part.startswith("page="):
            return int(part.removeprefix("page="))
    return 1


def _paged_events(pages: list[list[dict]]):
    """Issue events, oldest first. The reply is what the events filter prints: labeled rows, then the raw page length
    (``n``), so a full page of other events is not mistaken for the last page."""
    def api(path: str, jq: str) -> list[dict]:
        if f"{SLUG}/issues/1592/events" in path:
            page = _events_page(path)
            raw = pages[page - 1] if 1 <= page <= len(pages) else []
            labeled = [{"name": e.get("name"), "at": e.get("at")} for e in raw if e.get("event") == "labeled"]
            if "length" in jq:
                return [*labeled, {"n": len(raw)}]
            return labeled
        return _api({FIX: OPEN})(path, jq)
    return api


def test_a_relabel_past_the_first_events_page_is_when_the_wait_started(out: Path) -> None:
    """A full first page hides a later waiting-for-pr label. That stamp, not the earlier one, is the wait."""
    early, late = "2026-12-01T00:00:00Z", "2026-12-20T12:00:00Z"
    filler = [{"event": "commented", "name": None, "at": "2026-12-02T00:00:00Z"}] * 99
    relabelled = _paged_events([
        [{"event": "labeled", "name": "waiting-for-pr", "at": early}, *filler],
        [{"event": "labeled", "name": "waiting-for-pr", "at": late}],
    ])
    only_later = _paged_events([
        [{"event": "commented", "name": None, "at": "2026-12-02T00:00:00Z"}] * 100,
        [{"event": "labeled", "name": "waiting-for-pr", "at": early}],
    ])
    item = [{"url": URL, "head": "h1"}]
    # the first page's stamp is already past WAIT; the re-label on page 2 is not, so nobody is asked yet
    got = waiting_pr.release(out, item, now=NOW, api=relabelled, hand_over=lambda *_a: None, unlabel=lambda *_a: None)
    assert got == {URL: "wait: #1590 hasn't merged into dev yet"}
    # no stamp on page 1 is not "never labelled": the one on page 2 is past WAIT
    handed: list[str] = []
    got = waiting_pr.release(out, item, now=NOW, api=only_later,
                             hand_over=lambda _u, why: handed.append(why), unlabel=lambda *_a: handed.append("unlabel"))
    assert handed == ["#1590 hasn't merged into dev yet, 7 days on", "unlabel"]
    assert got == {URL: "person: #1590 hasn't merged into dev yet, 7 days on"}


def test_events_already_paged_by_the_api_are_not_fetched_again() -> None:
    """``gh api --paginate`` returns every page in one reply. A short page in that reply ends the walk."""
    seen: list[int] = []
    early, late = "2026-12-01T00:00:00Z", "2026-12-20T12:00:00Z"

    def api(path: str, _jq: str) -> list[dict]:
        if f"{SLUG}/issues/1592/events" in path:
            seen.append(_events_page(path))
            return [{"name": "waiting-for-pr", "at": early}, {"n": 100},
                    {"name": "waiting-for-pr", "at": late}, {"n": 4}]
        return _api({FIX: OPEN})(path, _jq)

    assert waiting_pr.verdict(SLUG, 1592, "h1", api, NOW)[0] == "wait"
    assert seen == [1]


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "prs.json").write_text(json.dumps({URL: {
        "pack_id": "p-1", "repo": "demo", "checkout": "/x/demo", "branch": "fix/x", "model": "claude-haiku-5-5",
        "fixes": 0, "state": "", "needs_human": False}}))
    return tmp_path


def _never(*_a, **_k):
    raise AssertionError("a parked PR got a session")


def test_a_merged_blocker_sends_the_pr_to_the_conflict_bot(out: Path, monkeypatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_k: ran.append(cmd))
    parked = unblock.selection(out, view=lambda _u: PARKED, max_age_s=0, now=NOW, states=(waiting_pr.STATE,), with_head=True)
    got = waiting_pr.release(out, parked, now=NOW, hand_over=_never, api=_api({FIX: MERGED}))
    assert got == {URL: "merge: #1590 merged"}
    assert [c[-1] for c in ran] == [f"repos/{SLUG}/issues/1592/labels/waiting-for-pr"]  # its own label, no other
    assert unblock.selection(out, view=lambda _u: RED, max_age_s=0, now=NOW)[0]["state"] == "conflict"
    assert dev_moved.problem(out, URL, "h1") == dev_moved.FIXED_PROBLEM


@pytest.mark.parametrize(("forge", "want", "off"), [
    (_api({FIX: MERGED}, behind=0), "clear: #1590 merged", [URL]),  # red on its own account: its own CI's again
    (_api({}, body="Red for no reason of mine."), "clear: its description names no PR it waits for", [URL]),
    (_api({FIX: OPEN}, behind=0), "wait: #1590 hasn't merged into dev yet", []),
    (_api({}, behind=0), "wait: #1590 hasn't merged into dev yet", []),  # the blocker can't be read
])
def test_a_red_pr_is_let_go_once_its_blocker_is_gone_and_not_before(out: Path, forge, want, off) -> None:
    did: list[str] = []
    got = waiting_pr.release(out, [{"url": URL, "head": "h1"}], now=NOW, api=forge, hand_over=_never, unlabel=did.append)
    assert got == {URL: want} and did == off and dev_moved.load(out) == {}


@pytest.mark.parametrize("broken", ["/check-runs", "/compare/dev...h1", "/pulls/1592"])
def test_a_pr_whose_own_state_cant_be_read_stays_parked(out: Path, broken) -> None:
    def api(path: str, jq: str) -> list[dict]:
        if broken in path:
            raise subprocess.CalledProcessError(1, "gh")
        return _api({FIX: MERGED}, behind=0)(path, jq)

    got = waiting_pr.release(out, [{"url": URL, "head": "h1"}], now=NOW, api=api, hand_over=_never, unlabel=_never)
    assert got == {URL: "wait: CalledProcessError"}


def test_a_closed_blocker_reaches_a_person_before_the_label_comes_off(out: Path) -> None:
    did: list[str] = []
    waiting_pr.release(out, [{"url": URL, "head": "h1"}], now=NOW, api=_api({FIX: CLOSED}),
                       hand_over=lambda _u, why: did.append(why), unlabel=lambda _u: did.append("unlabel"))
    assert did == ["#1590, which it waits for, was closed without merging", "unlabel"]


def test_no_session_runs_on_a_waiting_pr_and_both_passes_ask_about_it(out: Path, monkeypatch) -> None:
    assert unblock.state_of(PARKED) == waiting_pr.STATE and waiting_pr.STATE not in unblock.STATES
    assert unblock.state_of({**PARKED, "labels": [{"name": n} for n in ("waiting-for-pr", "human-only")]}) == "needs_human"
    # ci_pass reads the real clock, so the label's age is counted from it: a fixed date turns 7 days old and fails
    labelled = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    monkeypatch.setattr(dev_blocked, "gh_api", _api({FIX: OPEN}, labelled=labelled))
    r = pack_loop.ci_pass(out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: PARKED,
                          fixer=_never, sync=lambda _r: "")[0]
    assert (r.action, r.error) == ("left", "waiting-for-pr: wait: #1590 hasn't merged into dev yet")
    rep = pr_scanner.scan(out, pr_scanner.Bot("conflict_resolution_bot", "conflict"), binary="claude", day_usd=10,
                          per_session_usd=3, view=lambda _u: PARKED, ci=_never, spent=_never, now=NOW)
    assert rep.todo == [] and rep.left == {URL: "waiting-for-pr: wait: #1590 hasn't merged into dev yet"}


def test_an_agent_is_told_to_name_the_pr_before_it_labels() -> None:
    text = " ".join(unblock.steps("https://audit.example", {"repo": "demo", "number": 1, "url": URL, "branch": "fix/x",
                                                            "state": "red"}))
    assert text.index("Waiting for #<that PR>") < text.index("then add waiting-for-pr")
    assert "waiting-for-pr or blocked-by-dev, only release" in text


def test_a_reference_the_line_cap_cuts_is_read_whole_not_as_another_pr() -> None:
    """The read is capped at a fixed length: a ``#123`` that straddled the cap was read as ``#1``, another PR."""
    body = "We are waiting for " + "a " * 249 + "#123 to land."
    assert waiting_pr.waits_for(body, owner="o", repo="r") == [("o/r", 123)]
