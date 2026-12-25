"""`ai-audit compare run` in lanes (auditor/comparison_sample.py): one lane per provider, side by side, each one
session at a time on its own budget; never two sessions in one repo at once; a Claude session's cap reserved in
the month's ledger lane the fix-loop lanes share; the sampled packs that can never run named, so each arm's n is
honest. Fake sessions only: nothing here calls a model."""
from __future__ import annotations

import contextlib
import json
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import comparison_report, comparison_sample, comparisons, pack_loop
from auditor.spend_ledger import BudgetExceeded
from tests.test_refused_attempts import AT_LIMIT, HTTP, PAID, _row

NOW = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
NAME = "low-lanes-1"
HAIKU, SONNET = "claude-code:claude-haiku-5.5", "claude-code:claude-sonnet-5.5"
GROK, GEMINI = "fix-loop:grok-4.7", "fix-loop:gemini-4-neon"
ARMS = f"""    arms:
      - {{agent: "{HAIKU}", model: claude-haiku-5-5}}
      - {{agent: "{SONNET}", model: claude-sonnet-5-5}}
      - {{agent: "{GROK}", model: xai/grok-4.7}}
      - {{agent: "{GEMINI}", model: gemini/gemini-4-neon}}
"""
OPEN = f"comparisons:\n  - name: {NAME}\n    tier: LOW\n{ARMS}"
SAMPLED = f"comparisons:\n  - name: {NAME}\n    tier: LOW\n    sample: samples/{NAME}.json\n{ARMS}"
LOOSE = {"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.xai": 5,
         "spend.pack_loop_night_usd.gemini": 5}
WAIT_S = 20  # the longest a test waits for another thread before it calls the run broken


@pytest.fixture
def four_way(tmp_path, monkeypatch, set_comparisons, set_limits, outside_models_allowed):
    """A drawn sample of 3 per arm over repos big/mid/small (one pack of each per arm), every arm able to run."""
    monkeypatch.setattr("auditor.providers.key_set", lambda provider: True)
    set_limits(LOOSE)

    def make(repos=("big", "mid", "small"), per_arm=3, sample_edit=None):
        set_comparisons(OPEN)
        entries = [{"id": f"pack-{r}-{i:03d}", "repo": r, "kind": "nightly", "status": "open", "severity": "LOW",
                    "score": 0.5, "title": "Off-by-one in the page count", "file_path": f"/host/{r}/m.py"}
                   for r in repos for i in range(60)]
        (tmp_path / "agent_packs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
        picks = {e["id"]: pack_loop.Pick(id=e["id"], repo=e["repo"], severity="LOW", score=0.5, status="open",
                                         checkout=f"/x/{e['repo']}", title=e["title"]) for e in entries}

        def select(out, *, now=None, severities=None, ids=None, **kw):
            got = [p for p in picks.values() if ids is None or p.id in ids]
            if ids:
                got.sort(key=lambda p: ids.index(p.id))
            return got, []

        monkeypatch.setattr(pack_loop, "select", select)
        doc = comparison_sample.draw(tmp_path, NAME, per_arm, now=NOW)
        if sample_edit:
            sample_edit(doc)
        d = comparisons.config_file().parent / "samples"
        d.mkdir(exist_ok=True)
        (d / f"{NAME}.json").write_text(json.dumps(doc))
        set_comparisons(SAMPLED)
        return doc, picks, entries

    return make


class FakeSessions:
    """``pack_loop.run``'s *worker*: records each session (its lane's thread, its repo, what overlapped it) and
    returns a decided outcome at *cost*. *gate*, if set, is entered by the first session of each lane."""

    def __init__(self, cost: float = 0.1, gate: threading.Barrier | None = None):
        self.cost, self.gate = cost, gate
        self.lock = threading.Lock()
        self.done: list[tuple[str, str]] = []  # (agent, pack id)
        self.in_repo: Counter[str] = Counter()
        self.most_in_a_repo = 0
        self.first: set[str] = set()

    def __call__(self, pick, *, api, output_dir, binary, budget_usd, stale_days, model=None):
        r = pack_loop.route(pick)
        lane = pack_loop.provider_of(r.model)
        with self.lock:
            self.in_repo[pick.repo] += 1
            self.most_in_a_repo = max(self.most_in_a_repo, self.in_repo[pick.repo])
            gate = self.gate if lane not in self.first else None
            self.first.add(lane)
        try:
            if gate is not None:
                gate.wait(WAIT_S)  # every lane's first session in at once, or BrokenBarrierError
        finally:
            with self.lock:
                self.in_repo[pick.repo] -= 1
                self.done.append((pack_loop.agent_for(r.model), pick.id))
        now = datetime.now(UTC).isoformat(timespec="seconds")
        return pack_loop.Outcome(pick=pick, started_at=now, ended_at=now, model=r.model, tier=r.tier,
                                 comparison=r.comparison, cost_usd=self.cost, status_after="resolved",
                                 result_line="RESULT: resolved")


def _run(tmp_path, sessions, **kw):
    kw.setdefault("budget_usd", 10.0)
    return comparison_sample.run(tmp_path, NAME, now=NOW, recover_map={}, ci=lambda *a, **k: [],
                                 worker=sessions, holds=lambda *a: "", month_left=lambda: 1000.0, **kw)


def test_lanes_are_one_per_provider_and_alternate_a_providers_arms(four_way, tmp_path):
    doc, _, _ = four_way()
    c = comparisons.by_name(NAME)
    by_lane = comparison_sample.lanes(c, comparison_sample.plan(tmp_path, NAME, now=NOW))
    assert list(by_lane) == ["anthropic", "xai", "gemini"]
    assert by_lane["anthropic"]["arms"] == [HAIKU, SONNET]
    h, s = doc["arms"][HAIKU], doc["arms"][SONNET]
    assert by_lane["anthropic"]["ids"] == [h[0], s[0], h[1], s[1], h[2], s[2]]  # each arm in the sample's order
    assert by_lane["xai"]["ids"] == doc["arms"][GROK] and by_lane["gemini"]["ids"] == doc["arms"][GEMINI]
    text = comparison_sample.render_lanes({k: v for k, v in by_lane.items() if v["ids"]},
                                          {"anthropic": 5.0, "xai": 5.0, "gemini": None}, deadline="04:30")
    assert "anthropic: claude-code:claude-haiku-5.5 + claude-code:claude-sonnet-5.5 · 6 packs" in text
    assert "gemini" in text and "none (runs no session)" in text and "04:30" in text


def test_every_arm_progresses_in_one_run_with_the_lanes_side_by_side(four_way, tmp_path):
    """The three lanes' first sessions are in at once (a barrier only all three together can pass), in three
    different repos; every arm works its packs, each once, and a second run has nothing left."""
    doc, _, _ = four_way()
    gate = threading.Barrier(3)
    sessions = FakeSessions(gate=gate)
    got = _run(tmp_path, sessions)
    assert not gate.broken
    by_arm = Counter(agent for agent, _ in sessions.done)
    assert by_arm == {HAIKU: 3, SONNET: 3, GROK: 3, GEMINI: 3}
    assert sorted(pid for _, pid in sessions.done) == sorted(p for ids in doc["arms"].values() for p in ids)
    assert sessions.most_in_a_repo == 1
    assert got["lanes"]["anthropic"]["arms"] == {HAIKU: 3, SONNET: 3}
    assert all(lane["stopped"] == "no packs left to try" for lane in got["lanes"].values())
    assert "lane xai: 3 sessions" in comparison_sample.render_plan(got)
    row = json.loads((tmp_path / "pack_loop" / comparison_sample.RUNS_NAME).read_text().splitlines()[-1])
    assert row["spent"] == {"anthropic": 0.6, "xai": 0.3, "gemini": 0.3} and set(row["lanes"]) == {"anthropic", "xai", "gemini"}
    # each pack once: the next run finds the sample done and starts nothing
    again = _run(tmp_path, FakeSessions())
    assert again["complete"] and "the sample is done" in again["stopped"]


def test_budgets_the_severity_cap_and_the_deadline_still_stop_each_lane(four_way, tmp_path, set_limits):
    """xAI's night budget ends its lane after one session; Anthropic's per-severity cap of 2 ends its lane after
    two; Gemini, with neither, works all three. A deadline already past starts no session in any lane."""
    four_way()
    set_limits({"spend.pack_loop_night_usd.xai": 0.6, "pack_loop.night_packs_per_severity.anthropic": 2})
    sessions = FakeSessions(cost=0.5)
    got = _run(tmp_path, sessions)
    by_arm = Counter(agent for agent, _ in sessions.done)
    assert by_arm[GROK] == 1 and by_arm[HAIKU] + by_arm[SONNET] == 2 and by_arm[GEMINI] == 3
    assert by_arm[HAIKU] == by_arm[SONNET] == 1  # the cap still leaves both Claude arms a session
    assert "budget" in got["lanes"]["xai"]["stopped"]
    assert "per-severity limit" in got["lanes"]["anthropic"]["stopped"]
    assert got["lanes"]["gemini"]["stopped"] == "no packs left to try"
    # a deadline already past, on a fresh output dir so this phase's spend and caps can't mask it
    fresh = tmp_path / "past-deadline"
    (fresh / "agent_packs").mkdir(parents=True)
    (fresh / "agent_packs" / "INDEX.json").write_text(
        (tmp_path / "agent_packs" / "INDEX.json").read_text(encoding="utf-8"))
    late = FakeSessions()
    stopped = _run(fresh, late, deadline=datetime.now(UTC) - timedelta(minutes=1))
    assert late.done == []
    assert stopped["lanes"] and all("deadline" in lane["stopped"] for lane in stopped["lanes"].values())


def test_a_deadline_already_past_starts_no_session_in_any_lane(four_way, tmp_path):
    four_way()
    sessions = FakeSessions()
    got = _run(tmp_path, sessions, deadline=datetime.now(UTC) - timedelta(minutes=1))
    assert sessions.done == []
    assert all(lane["stopped"] == "deadline" for lane in got["lanes"].values())


def test_the_anthropic_budget_binds_the_claude_lane_alone(four_way, tmp_path):
    """--budget-usd 3.5 with a $3 session cap: the Claude lane starts one session, spends 1, and stops on budget,
    while the outside lanes run on."""
    four_way()
    sessions = FakeSessions(cost=1.0)
    got = _run(tmp_path, sessions, budget_usd=3.5)
    by_arm = Counter(agent for agent, _ in sessions.done)
    assert by_arm[HAIKU] + by_arm[SONNET] == 1 and by_arm[GROK] == 3 and by_arm[GEMINI] == 3
    assert got["lanes"]["anthropic"]["stopped"].startswith("budget")


def test_one_repo_is_worked_by_one_lane_at_a_time(four_way, tmp_path):
    """Every sampled pack in one repo: the lanes take turns in it (the guard), and every arm still progresses."""
    four_way(repos=("only",), per_arm=2)
    sessions = FakeSessions()
    _run(tmp_path, sessions)
    assert sessions.most_in_a_repo == 1
    assert Counter(agent for agent, _ in sessions.done) == {HAIKU: 2, SONNET: 2, GROK: 2, GEMINI: 2}


def test_the_repo_guard_skips_ahead_to_a_free_repo_and_waits_when_none_is():
    guard = comparison_sample.RepoGuard(poll_s=0.05)

    def pick(pid, repo):
        return pack_loop.Pick(id=pid, repo=repo, severity="LOW", score=0, status="open", checkout="")

    a = guard.order("a")([pick("a1", "r"), pick("a2", "s")])
    b = guard.order("b")([pick("b1", "r"), pick("b2", "s")])
    assert next(a).id == "a1" and guard.busy == {"r": "a"}
    assert next(b).id == "b2"  # r is a's: b takes its next pack, in s
    assert guard.busy == {"r": "a", "s": "b"}
    got: list[str] = []
    waiting = threading.Thread(target=lambda: got.append(next(a).id))  # a's a2 is in s, b's
    waiting.start()
    with guard._cv:
        assert guard._cv.wait_for(lambda: guard.waits["a"] == 1, WAIT_S)
    assert got == [] and guard.busy == {"s": "b"}  # a let r go while it waits
    assert next(b).id == "b1"  # b lets s go and takes r; a wakes and takes s
    waiting.join(WAIT_S)
    assert got == ["a2"] and guard.busy == {"r": "b", "s": "a"}
    a.close()
    b.close()
    assert guard.busy == {}


def test_the_repo_guard_hands_a_repo_to_the_lane_waiting_for_it():
    """a has two packs in r, b one: once a's first is done, b (waiting for r) gets r before a's second."""
    guard = comparison_sample.RepoGuard(poll_s=0.05)

    def pick(pid, repo):
        return pack_loop.Pick(id=pid, repo=repo, severity="LOW", score=0, status="open", checkout="")

    a = guard.order("a")([pick("a1", "r"), pick("a2", "r")])
    b = guard.order("b")([pick("b1", "r")])
    assert next(a).id == "a1"
    got: list[str] = []
    waiting = threading.Thread(target=lambda: got.append(next(b).id))
    waiting.start()
    with guard._cv:
        assert guard._cv.wait_for(lambda: guard.waits["b"] == 1, WAIT_S)
    second: list[str] = []
    again = threading.Thread(target=lambda: second.append(next(a).id))
    again.start()  # a lets r go and, b waiting for it, waits itself
    waiting.join(WAIT_S)
    assert got == ["b1"] and guard.busy == {"r": "b"}
    b.close()
    again.join(WAIT_S)
    assert second == ["a2"] and guard.busy == {"r": "a"}
    a.close()
    assert guard.busy == {}


def test_a_session_that_raises_lets_its_repo_go_so_the_other_lanes_finish(four_way, tmp_path):
    """Every pack in one repo, no deadline: the Claude lane's first session raises; the other lanes still get the
    repo, and the run raises once they are done instead of waiting for ever."""
    four_way(repos=("only",), per_arm=2)
    sessions = FakeSessions()

    def worker(pick, **kw):
        if pack_loop.provider_of(pack_loop.route(pick).model) == "anthropic":
            raise RuntimeError("session went away")
        return sessions(pick, **kw)

    raised: list[BaseException] = []

    def go():
        try:
            _run(tmp_path, worker)
        except BaseException as exc:  # noqa: BLE001 — the thread hands whatever the run raised to the test
            raised.append(exc)

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(WAIT_S)
    assert not t.is_alive(), "a lane waited for ever on the repo a raised session held"
    assert raised and "session went away" in str(raised[0])
    assert Counter(agent for agent, _ in sessions.done) == {GROK: 2, GEMINI: 2}


def test_what_the_ci_pass_before_the_lanes_spent_comes_off_the_lanes_budget(four_way, tmp_path):
    """--budget-usd 3.5 with a $3 session cap: last night's PR fix spent $1 of Claude's, so no Claude session fits."""
    four_way()
    sessions = FakeSessions(cost=1.0)
    fixes = [[pack_loop.CiResult(url="https://x/pr/1", pack_id="p", repo="big", state="red", action="fix",
                                 model=pack_loop.MODEL, cost_usd=1.0)]]
    got = comparison_sample.run(tmp_path, NAME, now=NOW, budget_usd=3.5, recover_map={},
                                ci=lambda *a, **k: fixes.pop() if fixes else [], worker=sessions,
                                holds=lambda *a: "", month_left=lambda: 1000.0)
    by_arm = Counter(agent for agent, _ in sessions.done)
    assert by_arm[HAIKU] + by_arm[SONNET] == 0 and by_arm[GROK] == 3
    assert got["lanes"]["anthropic"]["stopped"].startswith("budget")
    assert got["spent"]["anthropic"] == 1.0


def test_the_ci_passes_get_the_runs_deadline_and_what_they_left_is_recorded(four_way, tmp_path):
    four_way()
    end = datetime.now(UTC) + timedelta(hours=1)
    given = []

    def ci(*_a, **kw):
        given.append(kw.get("deadline"))
        return [pack_loop.CiResult(url="https://x/pr/1", pack_id="p", repo="big", state="red", action="left",
                                   error=pack_loop.PAST_DEADLINE)]

    sessions = FakeSessions()

    def worker(pick, **kw):
        o = sessions(pick, **kw)
        o.pr_url = "https://x/pr/2"
        return o

    got = comparison_sample.run(tmp_path, NAME, now=NOW, budget_usd=10.0, recover_map={}, ci=ci, worker=worker,
                                holds=lambda *a: "", month_left=lambda: 1000.0, deadline=end)
    assert given == [end, end]
    row = json.loads((tmp_path / pack_loop.REPORT_DIR / comparison_sample.RUNS_NAME).read_text().splitlines()[-1])
    assert row["ci_left_past_deadline"] == got["ci_left_past_deadline"] == 1
    assert pack_loop.past_deadline_line(1) in comparison_sample.render_plan(got)


def test_a_claude_session_holds_its_cap_in_the_ledger_and_one_that_wont_fit_ends_the_lane(four_way, tmp_path):
    """The fix-loop lanes spend in the same ledger lane: a Claude session reserves its cap while it runs, and one
    whose cap doesn't fit what the month has left isn't started, isn't counted as worked, and ends only the Claude
    lane's night."""
    four_way()
    held: list[float] = []
    active = threading.local()  # the hold is the Claude lane's thread's own
    inside: list[bool] = []

    @contextlib.contextmanager
    def hold(usd):
        held.append(usd)
        active.on = True
        try:
            yield
        finally:
            active.on = False

    sessions = FakeSessions()

    def worker(pick, **kw):
        if pack_loop.provider_of(pack_loop.route(pick).model) == "anthropic":
            inside.append(getattr(active, "on", False))
        return sessions(pick, **kw)

    _run(tmp_path, worker, hold=hold)
    assert held == [3.0] * 6 and inside == [True] * 6  # the six Claude sessions, each inside its hold

    def refuse(usd):
        raise BudgetExceeded("pack_loop: $3.00 to reserve, but $1.00 is left")

    later = FakeSessions()
    tmp2 = tmp_path / "again"
    tmp2.mkdir()
    (tmp2 / "agent_packs").mkdir()
    (tmp2 / "agent_packs" / "INDEX.json").write_text((tmp_path / "agent_packs" / "INDEX.json").read_text())
    got = comparison_sample.run(tmp2, NAME, now=NOW, budget_usd=10.0, recover_map={}, ci=lambda *a, **k: [],
                                worker=later, holds=lambda *a: "", month_left=lambda: 1000.0, hold=refuse)
    by_arm = Counter(agent for agent, _ in later.done)
    assert by_arm[HAIKU] == by_arm[SONNET] == 0 and by_arm[GROK] == 3 and by_arm[GEMINI] == 3
    assert "doesn't fit what the month has left" in got["lanes"]["anthropic"]["stopped"]
    assert comparison_sample.plan(tmp2, NAME, now=NOW)["arms"][HAIKU]["left"] == 3  # not spent on the refusal


def test_another_pack_loop_running_starts_no_lane(four_way, tmp_path):
    four_way()
    sessions = FakeSessions()
    with pack_loop.run_lock(tmp_path) as got_it:
        assert got_it
        got = _run(tmp_path, sessions)
    assert sessions.done == [] and got["stopped"] == "another pack loop is running"


def test_sampled_packs_that_can_never_run_are_named_and_taken_off_the_arms_n(four_way, tmp_path):
    """Since the draw: one sampled pack was classified a security class (Opus by the tiers rule), one re-tiered
    MEDIUM, one resolved elsewhere, one claimed. The first three never run in this test; the claim may come back."""
    doc, picks, entries = four_way()
    sec, medium, done, claimed = doc["arms"][HAIKU][0], doc["arms"][HAIKU][1], doc["arms"][SONNET][0], \
        doc["arms"][GROK][0]
    picks[sec].finding_class = "path_traversal"
    picks[medium].severity = "MEDIUM"
    del picks[done]
    del picks[claimed]
    for e in entries:
        if e["id"] == done:
            e["status"] = "resolved"
        if e["id"] == claimed:
            e["status"], e["status_updated_at"] = "claimed", NOW.isoformat()
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    h, s, g = pl["arms"][HAIKU], pl["arms"][SONNET], pl["arms"][GROK]
    assert h["n_at_most"] == 1 and s["n_at_most"] == 2 and g["n_at_most"] == 3
    assert any(w.startswith("reclassified as a security or sensitive pack") for w in h["never"])
    assert any(w.startswith("re-tiered MEDIUM") for w in h["never"])
    assert any(w.startswith("it is resolved now") for w in s["never"])
    assert g["never"] == {} and any(w.startswith("claimed by an agent") for w in g["blocked"])
    text = comparison_sample.render_plan(pl)
    assert "NEVER RUNS" in text and "this arm's n is at most 1 of 3" in text


def test_lane_logs_from_threads_stay_whole_lines(tmp_path):
    """The run log's appends from several lanes at once: every line is one whole JSON row."""
    pick = pack_loop.Pick(id="pack-x", repo="r", severity="LOW", score=0, status="open", checkout="",
                          title="t" * 20_000)  # far past one buffered write
    start = threading.Barrier(4)

    def write():
        start.wait(WAIT_S)
        for _ in range(25):
            pack_loop._append(tmp_path, pack_loop.Outcome(pick=pick, started_at="2026-12-10T00:00:00+00:00"))

    threads = [threading.Thread(target=write) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT_S)
    lines = (Path(tmp_path) / "pack_loop" / "2026-12-10.jsonl").read_text().splitlines()
    assert len(lines) == 100 and all(json.loads(x)["pick"]["id"] == "pack-x" for x in lines)


# ── a session the provider refused outright (pack_loop.refused_outright) ─────

class Refusing(FakeSessions):
    """FakeSessions whose Claude sessions are refused at the workspace's usage limit."""
    on = True

    def __call__(self, pick, **kw):
        o = super().__call__(pick, **kw)
        if self.on and o.model.startswith("claude"):
            o.cost_usd, o.turns, o.is_error, o.error, o.status_after, o.result_line = 0.0, 1, True, AT_LIMIT, "open", ""
        return o


def test_a_refused_arm_stops_for_the_night_and_works_its_packs_on_a_later_one(four_way, tmp_path):
    four_way()
    sessions = Refusing()
    _run(tmp_path, sessions)
    refused = [pid for agent, pid in sessions.done if agent.startswith("claude")]
    # two Claude arms of three packs: the lane ends after three misses in a row, each pack asked once
    assert len(refused) == len(set(refused)) == pack_loop.MAX_CONSECUTIVE_MISSES == 3
    pl = comparison_sample.plan(tmp_path, NAME, now=NOW)
    assert not pl["complete"] and set(refused) <= set(pl["runnable"])
    assert pl["arms"][HAIKU]["attempted"] == 0 and pl["arms"][HAIKU]["left"] == 3
    assert (pl["arms"][GEMINI]["attempted"], pl["arms"][GEMINI]["left"]) == (3, 0)  # an arm that was answered
    priced = {a["agent"]: a["packs"] for a in comparison_report.sample(tmp_path, NAME, 3, now=NOW)["arms"]}
    assert len(priced[HAIKU]) == 3 and priced[GEMINI] == []

    later = Refusing()
    later.on = False
    comparison_sample.run(tmp_path, NAME, now=NOW + timedelta(days=1), recover_map={}, ci=lambda *a, **k: [],
                          worker=later, holds=lambda *a: "", month_left=lambda: 1000.0, budget_usd=10.0)
    assert len(later.done) == 6 and {a.split(":")[0] for a, _ in later.done} == {"claude-code"}
    assert comparison_sample.plan(tmp_path, NAME, now=NOW)["complete"]


def test_a_refused_session_is_shown_and_in_no_figure_of_a_samples_arm(four_way, tmp_path):
    doc, _, _ = four_way()
    a, b, c = doc["arms"][GEMINI]

    def session(pid: str, **kw) -> dict:
        return _row(**{"error": HTTP + PAID, "outage": "no_credit", "refused": True, "model": "gemini/gemini-4-neon", **kw,
                                    "pick": {"id": pid, "repo": "big", "severity": "LOW"}})

    worked = {"is_error": False, "error": "", "outage": "", "refused": False, "cost_usd": 0.1, "status_after": "wontfix"}
    rows = [session(a), session(b), session(b, **worked, started_at="2026-12-10T00:40:00+00:00"),
            session(c, cost_usd=0.2, turns=9)]  # refused after nine turns: it counts
    (tmp_path / "pack_loop").mkdir()
    (tmp_path / "pack_loop" / "2026-12-10.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    arm = next(x for x in rep["comparisons"][0]["arms"] if x["agent"] == GEMINI)
    assert (arm["attempted"], arm["sessions"], arm["cost"]["priced_packs"]) == (2, 2, 2)
    assert arm["outcomes"]["error"] == arm["outcomes"]["wontfix"] == 1
    assert arm["refused_not_counted"] == {"packs": 2, "sessions": 2}
    assert "refused by the provider before any work, not counted: 2 packs" in comparison_report.render(rep)


def test_the_cost_reports_pair_leaves_a_samples_refused_session_out(four_way, tmp_path):
    from auditor import cost_efficiency
    from tests.test_cost_efficiency import _rec

    pid = four_way()[0]["arms"][HAIKU][0]

    def in_the_pair(**kw) -> int:
        row = _row(AT_LIMIT, **{"session_id": "s1", **kw, "pick": {"id": pid}})
        work, _ = cost_efficiency.collect([_rec(session_id="s1", pack_id=pid, model=pack_loop.HAIKU, tier="LOW")],
                                          loop_runs=[row], index={}, feedback={})
        (cell, *_) = [c for c in cost_efficiency.cheaper_model_cells(work) if c["tier"] == "LOW"
                      and c["cheaper"] == pack_loop.HAIKU and NAME in c["design"]]
        return cell["cheaper_side"]["n"]

    assert in_the_pair() == 0
    assert in_the_pair(cost_usd=0.2, turns=9) == 1
