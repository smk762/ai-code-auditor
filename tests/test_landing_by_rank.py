"""Merge rank and the landing queue (#2660): where the queue lands a repo's PRs, the merge route hands a PR it would
merge to the queue instead, and the queue asks the route's own conditions again before it tests it and before it lands."""
from __future__ import annotations

import fcntl
import json
import threading
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from auditor import (agent_tokens, audit_api, autonomy, landing_entries, landing_queue, merge_grants, merge_trust, pr_labels, profile,
                     repo_readiness, server_merge, suspension)
from tests.test_landing_queue import CFG, T0, FakeGitHub, _label

AGENT, OTHER = "fix-loop:gpt-5.6-luna", "cursor"
ON = replace(CFG, by_rank=True)


def _diff(path: str) -> str:
    return (f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n"
            "@@ -1,2 +1,2 @@\n ctx\n-a\n+b\n")


class Forge(FakeGitHub):
    """The queue's fake, which also answers what only the merge route reads."""

    def __init__(self) -> None:
        super().__init__()
        self.dev_changed: set[str] = set()
        self.reads = 0

    def ranked(self, number: int, **kw: object) -> dict:
        p = self.pr(number, **{"labels": [], "events": [_label(name="other")], **kw})
        p["diff"] = "".join(_diff(f) for f in sorted(p["files"]))
        return p

    def of(self, sha: str) -> dict:
        return next(p for p in self.prs.values() if p["head"] == sha)

    def pull_state(self, slug: str, number: int) -> dict:
        self.reads += 1
        return super().pull_state(slug, number)

    def change_at(self, slug: str, base: str, sha: str) -> dict:
        return {"diff": self.of(sha)["diff"], "files": None}

    def changed_between(self, slug: str, old: str, new: str) -> set[str] | None:
        return super().changed_between(slug, old, new) if old == "dev" else self.dev_changed

    def test_merge(self, slug: str, number: int) -> tuple[str, list[str]]:
        return "", []


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "ghs_" + "m" * 30)
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: "owner/demo" if repo == "demo" else "")
    monkeypatch.setattr(repo_readiness, "ci_merge_signal", lambda *a, **k: repo_readiness.MergeSignal(True, "ok"))

    class World:
        hub, out, told, minute = Forge(), tmp_path, [], 0.0
        queue = ON
        policy = replace(autonomy.load_config(), ceiling="merge")

        def __init__(self) -> None:
            self.rank("merge")

        def rank(self, rank: str, agent: str = AGENT) -> None:
            (self.out / autonomy.STATE_NAME).write_text(json.dumps({"units": {
                autonomy.unit_key(agent, t): {"rank": rank, "reason": "test"} for t in ("LOW", "MEDIUM", "HIGH")}}))

        def pr(self, number: int, **kw: object) -> dict:
            p = self.hub.ranked(number, **kw)
            self.validated(p, number)
            return p

        def validated(self, p: dict, number: int) -> None:
            assert merge_trust.record(self.out, repo="demo", patch=p["diff"], agent=AGENT, base_sha="0123456789abcdef",
                                      packs=[{"id": f"pack-demo-{number}", "class": "style"}])

        def push(self, number: int) -> None:
            p = self.hub.prs[number]
            self.hub.commits["new"] = self.hub.commits[p["head"]]
            p["head"] = "new"

        def ask(self, number: int, agent: str = AGENT) -> server_merge.Outcome:
            return server_merge.merge("demo", number, agent=agent, output_dir=self.out, hub=self.hub, now=self.now)

        @property
        def now(self) -> datetime:
            return T0 + timedelta(minutes=self.minute)

        def run(self, times: int = 1) -> dict:
            for _ in range(times):
                got = landing_queue.run(self.out, cfg=self.queue, hub=self.hub, now=self.now, sleep=lambda s: None,
                                        notify=lambda slug, n, why, **kw: self.told.append((n, why, kw)))
                self.minute += 3
            return got

        @property
        def entries(self) -> dict:
            return landing_entries.read_entries(self.out).get("demo", {})

        def events(self, name: str) -> list[dict]:
            return [r for r in landing_queue.read_log(self.out) if r["event"] == name]

    w = World()
    monkeypatch.setattr(landing_entries, "load_config", lambda *a: w.queue)
    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: w.policy)
    monkeypatch.setattr(merge_trust, "fetch_pr", lambda repo, n: {
        "title": f"Change {n}", "draft": w.hub.prs[n]["draft"], "head": w.hub.prs[n]["head"], "messages": [],
        "diff": w.hub.prs[n]["diff"], "files": None})
    return w


# ── the route ────────────────────────────────────────────────────────────────

def test_the_route_hands_a_pr_it_would_merge_to_the_queue_which_lands_it_tested(world) -> None:
    for n in (1, 2):
        world.pr(n)
        got = world.ask(n)
        assert (got.outcome, got.merged, got.codes) == ("queued", False, []) and "landing queue" in got.reasons[0]
    assert world.hub.dev == ()
    world.run(2)
    assert world.hub.dev == ("c1", "c2") and len(world.hub.ci_runs) == 1, "one batch, tested together"
    assert world.entries == {} and world.told == []
    assert all(landing_queue.LABEL not in p["labels"] for p in world.hub.prs.values())


def test_the_merge_log_credits_the_agent_and_its_unit(world) -> None:
    world.pr(1)
    world.ask(1)
    world.run(2)
    rows = server_merge.read_log(world.out)
    assert [r["outcome"] for r in rows] == ["queued", "merged"]
    assert (rows[1]["agent"], rows[1]["credited_agent"], rows[1]["rank"]) == (AGENT, AGENT, "merge")
    assert rows[1]["unit"] == rows[0]["unit"] and rows[1]["unit"].startswith(AGENT)
    assert set(server_merge.merged_shas(world.out)) == {world.events("landed")[0]["merge_sha"]}


def test_asking_again_keeps_the_prs_place(world) -> None:
    world.pr(1)
    world.ask(1)
    before = world.entries
    world.minute = 30
    assert world.ask(1).outcome == "queued" and world.entries == before


@pytest.mark.parametrize("off", [{"by_rank": False}, {"enabled": False}, {"repos": ("other",)}])
def test_where_the_queue_doesnt_take_them_the_route_merges_as_before(world, off: dict) -> None:
    world.queue = replace(ON, **off)
    world.pr(1)
    assert world.ask(1).outcome == "merged" and world.hub.dev == ("c1",)
    assert not (world.out / landing_entries.ENTRIES_NAME).exists()


def test_in_a_profile_the_route_never_uses_the_suites_queue(world, monkeypatch) -> None:
    monkeypatch.setattr(profile, "active", lambda: object())
    assert landing_entries.takes("demo") is False


def test_with_the_ceiling_at_pr_and_no_grant_nothing_reaches_the_queue(world) -> None:
    """The setting in use when this was added: the route refuses as before, and the queue lands labelled PRs only."""
    world.policy = replace(world.policy, ceiling="pr")
    world.pr(1)
    world.hub.pr(2)
    got = world.ask(1)
    assert (got.outcome, got.codes) == ("refused", ["decide"]) and world.entries == {}
    assert not (world.out / landing_entries.ENTRIES_NAME).exists()
    world.run(2)
    assert world.hub.dev == ("c2",)
    landed = server_merge.read_log(world.out)[-1]
    assert (landed["unit"], landed["agent"]) == ("landing-queue", None)


def test_the_config_in_use_has_it_on() -> None:
    assert landing_queue.load_config().by_rank is True


def test_another_agent_or_a_refused_pr_gets_no_entry(world) -> None:
    world.pr(1)
    assert world.ask(1, agent=OTHER).outcome == "refused"
    world.pr(2, labels=["needs-human"])
    assert world.ask(2).codes == ["needs_human"]
    assert world.entries == {}


@pytest.mark.parametrize("label", sorted(landing_entries.PARKED | {pr_labels.TEST_FAILING}))
def test_a_parked_pr_isnt_queued(world, label: str) -> None:
    world.pr(1, labels=[label])
    assert world.ask(1).codes == ["parked"] and world.entries == {}


def test_a_live_grant_queues_and_lands_and_its_end_drops_the_entry(world) -> None:
    world.rank("pr")
    g = merge_grants.add(agent=AGENT, repos=["demo"], by="owner", reason="a trial of the queue, said the owner",
                         expires=world.now + timedelta(days=2), output_dir=world.out, now=world.now)
    for n in (1, 2):
        world.pr(n)
    got = world.ask(1)
    assert got.outcome == "queued" and got.grant == g["id"]
    world.run(2)
    assert world.hub.dev == ("c1",) and server_merge.read_log(world.out)[-1]["grant"] == g["id"]
    world.ask(2)
    world.minute = 60 * 72
    world.run()
    assert world.hub.dev == ("c1",) and world.entries == {} and world.events("left")[-1]["code"] == "decide"


def test_a_grant_that_ends_while_the_batch_lands_stops_the_prs_not_merged_yet(world, monkeypatch) -> None:
    world.rank("pr")
    merge_grants.add(agent=AGENT, repos=["demo"], by="owner", reason="a trial of the queue, said the owner",
                     expires=world.now + timedelta(minutes=5), output_dir=world.out, now=world.now)
    for n in (1, 2):
        world.pr(n)
        assert world.ask(n).outcome == "queued"
    world.run()  # three minutes: the grant has two left
    real, waited = landing_queue.time.monotonic, [0.0]
    monkeypatch.setattr(landing_queue.time, "monotonic", lambda: real() + waited[0])
    world.hub.before_merge = lambda number: waited.__setitem__(0, 180.0)
    world.run()
    assert world.hub.dev == ("c1",) and [r["code"] for r in world.events("left")] == ["decide"]


def test_an_entry_the_route_writes_while_a_pass_runs_isnt_lost_and_doesnt_wait_for_it(world) -> None:
    world.pr(1)
    world.pr(2)
    world.ask(1)
    world.run()
    with (world.out / landing_queue.LOCK_NAME).open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        asked = threading.Thread(target=world.ask, args=(2,))
        asked.start()
        asked.join(timeout=20)
        assert not asked.is_alive(), "the route waits for no pass"
    world.run(3)
    assert world.hub.dev == ("c1", "c2")


def test_a_route_that_cant_read_the_queue_refuses(world, monkeypatch) -> None:
    world.pr(1)
    (world.out / landing_entries.ENTRIES_NAME).write_text("{")
    assert world.ask(1).codes == ["internal_error"] and world.hub.dev == ()


# ── asked again before it is tested and before it lands ──────────────────────

def _needs_human(w) -> None:
    w.hub.prs[1]["labels"].append("needs-human")


def _demoted(w) -> None:
    w.rank("pr")


def _lower_ceiling(w) -> None:
    w.policy = replace(w.policy, ceiling="pr")


def _sensitive(w) -> None:
    w.policy = replace(w.policy, sensitive_paths=("src/f1.py",))


def _parked(w) -> None:
    w.hub.prs[1]["labels"].append(pr_labels.WAITING_FOR_PR)


BREAKS = [(_needs_human, "needs_human"), (_demoted, "decide"), (_lower_ceiling, "decide"), (_sensitive, "decide"),
          (lambda w: w.push(1), "pushed_since"), (lambda w: w.hub.prs[1].update(draft=True), "decide"),
          (lambda w: w.hub.prs[1]["reviews"].append("CHANGES_REQUESTED"), "changes_requested"), (_parked, "parked")]


@pytest.mark.parametrize("tested", [False, True], ids=["before-it-is-tested", "before-it-lands"])
@pytest.mark.parametrize(("breaks", "code"), BREAKS, ids=[c + str(i) for i, (_, c) in enumerate(BREAKS)])
def test_an_entry_the_route_would_refuse_now_is_dropped(world, breaks, code: str, tested: bool) -> None:
    world.pr(1)
    world.pr(2)
    world.ask(1)
    world.ask(2)
    if tested:
        world.run()
    breaks(world)
    world.run(4)
    assert "c1" not in world.hub.dev and "1" not in world.entries
    left = [r for r in world.events("left") if r["pr"] == 1]
    assert code in [r["code"] for r in left], left
    if breaks not in (_demoted, _lower_ceiling):
        assert world.hub.dev == ("c2",), "the others go on"


def test_a_suspension_of_the_agent_drops_its_entry(world) -> None:
    world.pr(1)
    world.ask(1)
    suspension.suspend(agent=AGENT, reason="a test of the queue's second look", output_dir=world.out)
    world.run(3)
    assert world.hub.dev == () and world.entries == {}


def test_a_red_dev_keeps_the_entry_until_it_passes(world) -> None:
    world.pr(1)
    world.ask(1)
    world.hub.bad = {"x"}
    world.hub.land_by_hand("x")
    world.run(2)
    state = landing_queue.read_state(world.out)["demo"]
    assert [(q["pr"], q["state"], q["code"]) for q in state["queue"]] == [(1, "waits", "dev_red")] and world.hub.ci_runs == []
    world.hub.bad = set()
    world.run(2)
    assert world.hub.dev == ("x", "c1")


def test_dropping_an_old_commit_keeps_the_entry_for_the_new_one(world, monkeypatch) -> None:
    """The route may queue a newer commit while a pass is judging the one before it."""
    world.pr(1)
    world.ask(1)
    asked = world.hub.holds

    def holds(slug: str, number: int) -> dict:
        monkeypatch.setattr(world.hub, "holds", asked)
        got = asked(slug, number)
        got["labels"]["nodes"].append({"name": "needs-human"})
        world.push(1)
        assert world.ask(1).outcome == "queued"
        return got

    monkeypatch.setattr(world.hub, "holds", holds)
    world.run()
    assert world.events("left")[0]["code"] == "needs_human" and world.entries["1"]["head"] == "new"
    world.run(2)
    assert world.hub.dev == ("c1",)


def test_a_red_dev_or_running_ci_keeps_the_entry_and_a_day_of_it_doesnt(world) -> None:
    world.pr(1)
    world.ask(1)
    world.hub.prs[1]["ci"] = "PENDING"
    world.run(2)
    assert world.hub.ci_runs == [] and "1" in world.entries and world.told == []
    world.hub.prs[1]["ci"] = "SUCCESS"
    world.run(2)
    assert world.hub.dev == ("c1",)
    world.pr(2)
    world.ask(2)
    world.hub.prs[2]["ci"] = "PENDING"
    world.run()
    world.minute += 25 * 60
    world.run()
    assert world.entries == {} and world.told[-1][0] == 2


def test_the_day_counts_from_when_the_wait_began_not_from_when_it_was_queued(world) -> None:
    world.pr(1)
    world.ask(1)
    world.minute = 30 * 60  # queued long ago, behind others
    world.hub.prs[1]["ci"] = "PENDING"
    world.run()
    assert "1" in world.entries and world.told == []
    world.minute += 20 * 60
    world.hub.prs[1]["ci"] = "SUCCESS"
    world.run()  # a batch with it is built: that wait is over
    world.hub.running = True
    world.hub.prs[1]["ci"] = "PENDING"
    world.minute += 10 * 60
    world.run()
    assert "1" in world.entries and world.told == [], "a new wait starts a new day"


def test_a_state_saved_before_waits_were_kept_still_works(world) -> None:
    world.run()
    state = landing_queue.read_state(world.out)
    del state["demo"]["waits"]
    (world.out / landing_queue.STATE_NAME).write_text(json.dumps(state))
    world.pr(1)
    world.ask(1)
    world.run(2)
    assert world.hub.dev == ("c1",)


@pytest.mark.parametrize("tested", [False, True], ids=["before-it-is-tested", "before-it-lands"])
def test_one_failed_read_of_its_change_doesnt_drop_a_pr(world, monkeypatch, tested: bool) -> None:
    world.pr(1)
    world.ask(1)
    if tested:
        world.run()
    real = world.hub.change_at

    def fails_once(*a: object) -> dict:
        monkeypatch.setattr(world.hub, "change_at", real)
        raise OSError("GitHub answered 502")

    monkeypatch.setattr(world.hub, "change_at", fails_once)
    world.run()
    assert "1" in world.entries and world.told == [] and world.hub.dev == ()
    world.run(2)
    assert world.hub.dev == ("c1",) and len(world.hub.ci_runs) == 1, "a tested batch is kept through it"


def test_a_push_is_said_on_the_pr(world) -> None:
    """Its agent is told not to ask again unless a comment says it left."""
    world.pr(1)
    world.ask(1)
    world.push(1)
    world.run()
    assert world.entries == {} and [(n, kw) for n, _, kw in world.told] == [(1, {"by_rank": True})]
    assert "changed after" in world.told[0][1]


def test_a_push_the_route_already_queued_anew_is_not_said_to_have_left(world, monkeypatch) -> None:
    world.pr(1)
    world.ask(1)
    real = world.hub.pull_state

    def pushed_and_asked(slug: str, number: int) -> dict:
        monkeypatch.setattr(world.hub, "pull_state", real)
        world.push(1)
        assert world.ask(1).outcome == "queued"
        return real(slug, number)

    monkeypatch.setattr(world.hub, "pull_state", pushed_and_asked)
    world.run()
    assert world.entries["1"]["head"] == "new" and world.told == []


# ── while a batch lands ──────────────────────────────────────────────────────

def _suspended(w) -> None:
    suspension.suspend(agent=AGENT, reason="a test of a stop while a batch lands", output_dir=w.out)


def _on_two(w, **kw: object) -> None:
    w.hub.prs[2].update(kw)


STOPS = {"needs_human": lambda w: w.hub.prs[2]["labels"].append("needs-human"), "decide": _demoted, "suspended": _suspended,
         "changes_requested": lambda w: w.hub.prs[2]["reviews"].append("CHANGES_REQUESTED"),
         "parked": lambda w: w.hub.prs[2]["labels"].append(pr_labels.WAITING_FOR_PR), "pushed_since": lambda w: w.push(2)}


@pytest.mark.parametrize("name", STOPS)
def test_a_stop_put_on_while_the_batch_lands_holds_the_prs_not_merged_yet(world, name: str) -> None:
    for n in (1, 2, 3):
        world.pr(n)
        world.ask(n)
    world.run()
    world.hub.before_merge = lambda number: STOPS[name](world) if number == 1 else None
    world.run()
    assert world.hub.dev == ("c1",), "the batch stops there: what was tested had that PR in it"
    assert "2" not in world.entries and world.events("batch_stopped")[0]["landed"] == [1]
    assert [r["code"] for r in world.events("left") if r["pr"] == 2] == ["decide" if name == "suspended" else name]
    world.hub.before_merge = lambda number: None
    world.run(3)
    assert "c2" not in world.hub.dev
    assert ("c3" in world.hub.dev) is (name not in ("decide", "suspended")), "the others go on, tested again"


def test_a_stop_after_the_batch_was_read_and_before_its_first_merge_lands_nothing(world, monkeypatch) -> None:
    for n in (1, 2):
        world.pr(n)
        world.ask(n)
    world.run()
    real = world.hub.commit

    def late(slug: str, sha: str) -> tuple[str, list[str]]:  # first asked for once the batch is judged and about to land
        world.hub.prs[1]["labels"].append("needs-human")
        return real(slug, sha)

    monkeypatch.setattr(world.hub, "commit", late)
    world.run()
    assert world.hub.dev == () and world.events("changed")[0]["gone"] == [1] and "1" not in world.entries
    monkeypatch.setattr(world.hub, "commit", real)
    world.run(2)
    assert world.hub.dev == ("c2",)


def test_a_pr_that_cant_be_read_while_the_batch_lands_isnt_merged_and_stays(world, monkeypatch) -> None:
    for n in (1, 2):
        world.pr(n)
        world.ask(n)
    world.run()
    real = world.hub.holds

    def boom(*a: object) -> dict:
        raise OSError("GitHub answered 502")

    world.hub.before_merge = lambda number: monkeypatch.setattr(world.hub, "holds", boom)
    world.run()
    assert world.hub.dev == ("c1",) and "2" in world.entries and world.told == []
    world.hub.before_merge = lambda number: None
    monkeypatch.setattr(world.hub, "holds", real)
    world.run(3)
    assert world.hub.dev == ("c1", "c2")


@pytest.mark.parametrize("moved_at", [1, 2])
def test_a_push_to_dev_while_the_route_is_asked_again_lands_nothing_on_it(world, monkeypatch, moved_at: int) -> None:
    for n in (1, 2):
        world.pr(n)
        world.ask(n)
    world.run()
    landing: list[str] = []
    commit, holds = world.hub.commit, world.hub.holds

    def lands(slug: str, sha: str) -> tuple[str, list[str]]:  # first asked for once the batch is about to land
        landing.append(sha)
        return commit(slug, sha)

    def late(slug: str, number: int) -> dict:  # the last read of a PR before its merge
        if landing and number == moved_at and "x" not in world.hub.dev:
            world.hub.land_by_hand("x")
        return holds(slug, number)

    monkeypatch.setattr(world.hub, "commit", lands)
    monkeypatch.setattr(world.hub, "holds", late)
    world.run()
    before = ("c1", "x") if moved_at == 2 else ("x",)
    assert world.hub.dev == before, "what the next one would land on was never tested"
    assert str(moved_at) in world.entries and world.told == []
    world.run(2)
    assert world.hub.dev == (*before, *(f"c{n}" for n in (1, 2) if n >= moved_at)) and world.entries == {}


def test_github_still_working_out_the_next_merge_doesnt_stop_the_batch(world) -> None:
    """It works mergeability out again after every merge, and the merge call itself waits for it."""
    for n in (1, 2):
        world.pr(n)
        world.ask(n)
    world.run()
    world.hub.before_merge = lambda number: _on_two(world, mergeable=None)
    world.run()
    assert world.hub.dev == ("c1", "c2") and world.events("batch_stopped") == []
    assert [r["codes"] for r in server_merge.read_log(world.out) if r["outcome"] == "merged"] == [[], []]


def test_a_closed_pr_goes_without_a_word(world) -> None:
    world.pr(1)
    world.ask(1)
    world.hub.prs[1]["state"] = "closed"
    world.run()
    assert world.entries == {} and world.told == []


# ── what stays as it was ─────────────────────────────────────────────────────

def test_a_code_owned_file_never_lands_and_the_route_says_so_after(world) -> None:
    world.hub.owners = "/src/f1.py @owner\n"
    world.pr(1)
    world.ask(1)
    world.run(3)
    assert world.hub.dev == () and world.told[0][0] == 1
    got = world.ask(1)
    assert got.codes == ["left_queue"] and "code owner" in got.reasons[0]


def test_one_that_fails_its_batch_leaves_once_and_isnt_queued_again_at_that_commit(world) -> None:
    for n in (1, 2, 3):
        world.pr(n)
        world.ask(n)
    world.hub.bad = {"c2"}
    world.run(12)
    assert set(world.hub.dev) == {"c1", "c3"} and [t[0] for t in world.told] == [2]
    assert world.told[0][2] == {"by_rank": True}
    ran = len(world.hub.ci_runs)
    route = server_merge.preview("demo", 2, output_dir=world.out, now=world.now)
    assert route["would_merge"] is False and route["codes"] == ["left_queue"]
    assert world.ask(2).codes == ["left_queue"]
    world.run(2)
    assert len(world.hub.ci_runs) == ran
    world.hub.bad = set()
    world.push(2)
    assert world.ask(2).outcome == "queued", "a new commit is judged anew"


def test_a_labelled_pr_that_failed_its_test_doesnt_come_back_by_rank(world) -> None:
    world.pr(1, labels=[landing_queue.LABEL], events=[_label(at=-5)])
    world.hub.bad = {"c1"}
    world.run(5)
    assert world.told and "fails CI" in world.told[0][1]
    assert world.ask(1).codes == ["left_queue"]


def test_a_persons_approval_goes_first_and_takes_the_entry_over(world) -> None:
    world.pr(1)
    world.ask(1)
    world.hub.prs[1].update(labels=[landing_queue.LABEL], events=[_label(at=1)])
    world.run(2)
    assert world.hub.dev == ("c1",) and world.entries == {}
    assert server_merge.read_log(world.out)[-1]["unit"] == "landing-queue"


def test_two_prs_on_one_file_never_share_a_batch_when_rank_brings_the_second(world) -> None:
    """The route compares the lines around a change with dev as it is: a PR ahead in the batch would move them unseen."""
    world.pr(1, files=("src/same.py",))
    world.pr(2, files=("src/same.py",))
    world.ask(1)
    world.ask(2)
    world.run()
    assert world.hub.commits[world.hub.ci_runs[0]][0] == ("c1",)
    world.run(3)
    assert world.hub.dev == ("c1", "c2")


def test_the_trial_tells_labelled_from_ranked_landings(world) -> None:
    world.pr(1)
    world.ask(1)
    world.hub.pr(2, events=[_label(at=-10)])
    world.run(2)
    got = landing_queue.summary(landing_queue.read_log(world.out), now=T0 + timedelta(hours=1))
    assert got["landed_prs"] == 2
    assert got["by_label"] == {"landed_prs": 1, "median_minutes": 13.0}
    assert got["by_rank"] == {"landed_prs": 1, "median_minutes": 3.0}


# ── who reads the answer ─────────────────────────────────────────────────────

def test_the_api_answers_queued_with_202_and_decide_says_where_it_goes(world, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "t" * 25)
    monkeypatch.setattr(server_merge, "GitHubMergeHub", lambda token: world.hub)
    world.pr(1)
    client = TestClient(audit_api.app, raise_server_exceptions=False)
    token = agent_tokens.add(AGENT, "work", note="test")
    route = client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 1}).json()["route"]
    assert route["would_merge"] is True and route["lands"] == "queue"
    r = client.post("/audit/autonomy/merge", json={"repo": "demo", "pr": 1}, headers={"X-API-Token": token})
    assert r.status_code == 202 and r.json()["outcome"] == "queued" and r.json()["merged"] is False
    world.queue = replace(ON, by_rank=False)
    route = client.get("/audit/autonomy/decide", params={"repo": "demo", "pr": 1}).json()["route"]
    assert route["lands"] == "merge"


def test_an_agents_token_reaches_the_queue_only_through_the_route(world, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "t" * 25)
    client = TestClient(audit_api.app, raise_server_exceptions=False)
    token = agent_tokens.add(AGENT, "work", note="test")
    assert client.post("/audit/landing/run", headers={"X-API-Token": token}).status_code == 403


def test_the_drop_is_said_on_the_pr_and_no_label_is_touched(world, monkeypatch) -> None:
    from auditor import awaiting_evidence

    calls: list[tuple[str, str]] = []

    class Hub:
        def _call(self, method: str, path: str, body: object = None) -> None:
            calls.append((method, path))

        def comment(self, slug: str, number: int, body: str) -> None:
            calls.append(("comment", body))

    monkeypatch.setattr(awaiting_evidence, "GitHubHub", Hub)
    world.pr(1)
    world.ask(1)
    world.hub.prs[1]["labels"].append("needs-human")
    labels_before = list(world.hub.prs[1]["labels"])
    landing_queue.run(world.out, cfg=ON, hub=world.hub, now=world.now)
    assert len(calls) == 1 and calls[0][0] == "comment" and landing_queue.LABEL not in calls[0][1]
    assert world.hub.prs[1]["labels"] == labels_before  # read from the forge's own PR, not only the calls it saw


def test_two_by_rank_prs_with_hop1_import_overlap_land_in_consecutive_batches_while_hub_sharers_share_a_batch(
    world, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    from auditor import limits

    mirror = tmp_path / "mirror-demo"
    mirror.mkdir()

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(mirror), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
            check=True, capture_output=True, text=True,
        )

    git("init", "-q", "-b", "dev")
    (mirror / "utils.py").write_text("def helper(x: int) -> int:\n    return x\n", encoding="utf-8")
    (mirror / "orders.py").write_text("import utils\n\ndef order(x: int) -> int:\n    return utils.helper(x)\n", encoding="utf-8")
    (mirror / "shipments.py").write_text("import orders\n\ndef ship(x: int) -> int:\n    return orders.order(x)\n", encoding="utf-8")
    for idx in range(4):
        (mirror / f"leaf_{idx}.py").write_text(f"import utils\n\ndef f_{idx}() -> int:\n    return utils.helper({idx})\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "init")

    monkeypatch.setattr(limits, "blast_radius_hub_importers", lambda: 3)

    # PR 1 (orders.py) and PR 2 (shipments.py, 1-hop importer of orders.py) must split across two batches;
    # PR 3 (leaf_1.py) only shares high-fan-in hub utils.py, so it shares Batch 1 with PR 1!
    world.pr(1, files={"orders.py"})
    world.pr(2, files={"shipments.py"})
    world.pr(3, files={"leaf_1.py"})
    for n in (1, 2, 3):
        assert world.ask(n).outcome == "queued"

    # First pass builds Batch 1: PR 1 and PR 3 share Batch 1, while PR 2 waits for Batch 2
    landing_queue.run(world.out, cfg=ON, hub=world.hub, now=world.now, sleep=lambda _s: None, mirror_dirs={"demo": mirror})
    built = world.events("built")
    assert len(built) == 1 and built[0]["prs"] == [1, 3]

    # Second pass lands Batch 1 (PR 1 + PR 3) and builds Batch 2 (PR 2)
    world.minute += 3
    landing_queue.run(world.out, cfg=ON, hub=world.hub, now=world.now, sleep=lambda _s: None, mirror_dirs={"demo": mirror})
    built = world.events("built")
    assert len(built) == 2 and built[1]["prs"] == [2]

    # Third pass lands Batch 2 (PR 2)
    world.minute += 3
    landing_queue.run(world.out, cfg=ON, hub=world.hub, now=world.now, sleep=lambda _s: None, mirror_dirs={"demo": mirror})
    assert world.hub.dev == ("c1", "c3", "c2")
