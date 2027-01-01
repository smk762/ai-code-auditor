"""Several models' pack sessions at once: ``pack-loop --assign`` and the lanes of ``compare run`` (``pack_loop.run``'s
*assign* and *by_lane*). Fakes stand in for every model; the git test uses real repos and worktrees. Threads meet at
barriers and events, never after a sleep."""
from __future__ import annotations

import fcntl
import json
import subprocess
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import requests

import cli
from auditor import agent_tokens, comparison_sample, comparisons, fix_loop, pack_loop
from auditor.spend_ledger import get_ledger
from tests import test_openrouter_packs
from tests.test_fix_loop import RESOLVED, Api, _call, _git
from tests.test_pack_loop import _e, _index
from tests.test_pack_loop_hand_over import NO_CREDIT, PLAIN, Night

checkout, keys = test_openrouter_packs.checkout, test_openrouter_packs.keys  # its fixtures
GROK, HAIKU = "xai/grok-4.7", pack_loop.HAIKU
LUNA, KIMI, GLM = "openrouter/openai/gpt-5.6-luna", "openrouter/moonshotai/kimi-k3.1-pro", "openrouter/z-ai/glm-5.3"
ROUTED = (LUNA, KIMI, GLM)
MISS = {"is_error": True, "total_cost_usd": 0.01, "num_turns": 3, "result": "session ended on silent"}
NAME = "low-router-1"
WAIT_S = 20  # the longest a test waits for another thread before it calls the run broken


@pytest.fixture
def night(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keys) -> Night:
    return Night(tmp_path, monkeypatch)


def _packs(n: int, **kw: Any) -> list[dict[str, Any]]:
    return [_e(f"p{i}", severity="LOW", title=PLAIN, **{"file_path": f"pkg/m{i}.py", **kw}) for i in range(n)]


class Seats:
    """Wraps a fake session: what ran beside what, each one's cap, and (*meet*) a barrier the first sessions share.
    *peak* is the most the run had started and not booked when it stopped to wait for one: no thread's timing is in it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, meet: int = 0):
        self.now: dict[str, str] = {}
        self.peak, self.caps, self.by_model = 0, {}, Counter()
        self.lock, self.meet, self.left = threading.Lock(), threading.Barrier(meet) if meet else None, meet
        real, wait = pack_loop.work_one, pack_loop.wait

        def waiting(running: Any, **kw: Any) -> Any:
            self.peak = max(self.peak, len(running))
            return wait(running, **kw)

        monkeypatch.setattr(pack_loop, "wait", waiting)

        def work(pick: pack_loop.Pick, *, budget_usd: float, model: str | None = None, **kw: Any) -> pack_loop.Outcome:
            on = model or pack_loop.route(pick).model
            with self.lock:
                self.now[pick.id], self.caps[pick.id] = on, budget_usd
                self.by_model |= Counter(self.now.values())
                first, self.left = self.left > 0, self.left - 1
            try:
                if first and self.meet:
                    self.meet.wait(WAIT_S)  # passes only once this many sessions are in at once
                return real(pick, budget_usd=budget_usd, model=model, **kw)
            finally:
                with self.lock:
                    del self.now[pick.id]

        self.work = work


def _assigned(night: Night, assign: dict[str, str], seats: Seats | None = None, **kw: Any) -> pack_loop.Report:
    args: dict[str, Any] = {"assign": assign, "budget_usd": 0, "parallel": 3, "per_provider": 3,
                            "provider_budgets": {"openrouter": 3, "xai": 50}} | kw
    if seats:
        args["worker"] = seats.work
    return night.run(_packs(len(assign)), **args)


# ── by hand: one run, each pack on the model named ───────────────────────────

def test_one_run_works_each_pack_on_its_named_model_three_at_once_under_one_lock_and_ci_pass(night, monkeypatch) -> None:
    assign = {f"p{i}": m for i, m in enumerate((LUNA, KIMI, GLM, GROK, LUNA))}
    seats, passes = Seats(monkeypatch, meet=3), []

    def ci(out: Path, **_kw: Any) -> list[Any]:
        with pack_loop.run_lock(out) as free:
            passes.append((free, len(seats.caps)))
        return []

    monkeypatch.setattr(pack_loop, "pr_for", lambda _w, _b, **_k: "https://github.com/o/r/pull/1")
    rep = _assigned(night, assign, seats, ci=ci)
    assert seats.peak == 3 and dict(night.ran) == assign and len(night.ran) == 5
    assert passes == [(False, 0), (False, 5)]  # before the first and after the last, in the lock another run can't get
    assert {(r["pick"]["id"], r["agent"], r["tier"]) for r in night.rows()} == {
        (p, pack_loop.session_agent(m), "forced") for p, m in assign.items()}
    assert rep.stopped == "no packs left to try"


def test_a_routers_sessions_share_its_night_budget_and_never_pass_it(night, monkeypatch) -> None:
    """$3 for the night and a $3 session cap: the first session can't reserve it all. Every session spends its whole
    cap here, so a cap given out twice would show as money past the $3."""
    assign = {f"p{i}": ROUTED[i % 3] for i in range(6)}
    seats = Seats(monkeypatch, meet=3)
    monkeypatch.setattr(fix_loop, "run_pack", lambda *, budget_usd, **_k: {
        "total_cost_usd": budget_usd, "num_turns": 2, "result": "RESULT: blocked"})
    rep = _assigned(night, assign, seats)
    assert [seats.caps[p] for p in ("p0", "p1", "p2")] == [1, 1, 1] and rep.spent == 3 and len(rep.outcomes) == 3
    assert "openrouter: budget: $3.00 spent" in rep.stopped
    assert {s["id"] for s in rep.skipped} == {"p3", "p4", "p5"}  # named by a person: each says why it had no session
    text = pack_loop.render(rep, assign=assign)
    assert f"no session for p3 [{LUNA}]: budget: $3.00 spent" in text


def test_a_named_pack_never_gets_more_than_the_session_cap_and_the_last_ones_share_what_is_left(night, monkeypatch) -> None:
    seats = Seats(monkeypatch, meet=3)
    _assigned(night, {f"p{i}": GROK for i in range(3)}, seats)  # $50 left between three
    assert set(seats.caps.values()) == {3}
    seats = Seats(monkeypatch, meet=2)
    rep = _assigned(night, {f"p{i}": ROUTED[i] for i in range(3)}, seats, provider_budgets={"openrouter": 0.6})
    assert min(seats.caps.values()) >= pack_loop.OUTSIDE_MIN_SESSION_USD  # a third of $0.60 covers no session
    assert seats.peak == 2 and len(rep.outcomes) == 3


def test_the_months_cap_is_held_across_the_sessions_running_together(tmp_path: Path, checkout: Path, monkeypatch, keys,
                                                                    set_limits) -> None:
    """Real fix-loop sessions: while one waits for its reply its turn is reserved in the ledger, so another whose turn
    would pass the provider's month is refused before it asks."""
    asked, held, others = [], [], threading.Barrier(2)
    monkeypatch.setattr(agent_tokens, "session_token", lambda _a: "tok")
    monkeypatch.setattr(fix_loop, "AgentApi", lambda *_a: Api())

    def run(assign: dict[str, str], post: Any, **kw: Any) -> pack_loop.Report:
        monkeypatch.setattr(requests, "post", post)
        _index(tmp_path / "out", _packs(2))
        monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
        return pack_loop.run(tmp_path / "out", api=Hand(), binary="claude", limit=None, budget_usd=0, per_pack_usd=1,
                             provider_budgets={"openrouter": 3}, assign=assign, parallel=2, per_provider=2,
                             holds=lambda *_a: "", sync=lambda _r: "", recover_map={}, ci=lambda *_a, **_k: [], **kw)

    def reply(_url: str, *, json: dict[str, Any], **_kw: Any) -> Any:
        asked.append(json["model"])
        held.append(get_ledger().reserved(provider="openrouter"))
        if len(held) > 1:
            others.wait(WAIT_S)  # the other session's end
        return _answer([_call("give_up", category="false_positive", message="the page count is right as it is")])

    run({"p0": GLM}, reply)
    set_limits({"spend.providers.openrouter_usd": held[0] * 1.5})  # room for one turn, not for two at once

    def worker(pick: pack_loop.Pick, **kw: Any) -> pack_loop.Outcome:
        o = pack_loop.work_one(pick, **kw)
        if "BudgetExceeded" in o.error or "our_budget" in o.outage:
            others.wait(WAIT_S)
        return o

    rep = run({"p0": GLM, "p1": GLM}, reply, worker=worker)
    assert len(asked) == 2 and sorted(bool(o.error) for o in rep.outcomes) == [False, True]


def test_two_named_packs_on_one_file_take_turns(night, monkeypatch) -> None:
    seats = Seats(monkeypatch)
    night.run(_packs(2, file_path="pkg/m.py"), assign={"p0": LUNA, "p1": KIMI}, parallel=3, per_provider=3, budget_usd=0,
              provider_budgets={"openrouter": 3}, worker=seats.work)
    assert seats.peak == 1 and len(night.ran) == 2


# ── three in a row, a refusal, an error: what ends, and what goes on ─────────

def _count(night: Night) -> Counter[str]:
    return Counter(m for _, m in night.ran)


def test_a_failing_model_of_a_router_ends_alone_though_the_others_decide_between_its_misses(night) -> None:
    night.says[LUNA] = MISS
    rep = _assigned(night, {f"p{i}": ROUTED[i % 3] for i in range(15)}, parallel=1)
    assert _count(night) == {LUNA: 3, KIMI: 5, GLM: 5}
    assert set(rep.ended) == {LUNA} and "3 sessions in a row ended without a decision" in rep.ended[LUNA]
    assert "ended early" in rep.stopped and "down" not in rep.stopped


def test_a_router_ends_when_every_model_of_it_misses_in_a_row(night) -> None:
    night.says["openrouter"] = MISS
    rep = _assigned(night, {f"p{i}": (*ROUTED, GROK)[i % 4] for i in range(20)}, parallel=1)
    assert _count(night) == {LUNA: 1, KIMI: 1, GLM: 1, GROK: 5} and set(rep.ended) == {"openrouter"}


def test_two_misses_of_one_model_and_one_of_another_end_neither(night) -> None:
    night.says[LUNA], night.says[KIMI] = [MISS, MISS], [MISS]
    rep = _assigned(night, dict(zip([f"p{i}" for i in range(7)], (LUNA, LUNA, KIMI, GLM, LUNA, KIMI, GLM), strict=True)),
                    parallel=1)
    assert len(night.ran) == 7 and not rep.ended


def test_a_model_that_ended_leaves_no_misses_on_the_routers_count(night) -> None:
    night.says[LUNA], night.says[KIMI] = MISS, [MISS]
    rep = _assigned(night, dict(zip([f"p{i}" for i in range(6)], (LUNA, LUNA, LUNA, KIMI, KIMI, KIMI), strict=True)),
                    parallel=1)
    assert _count(night) == {LUNA: 3, KIMI: 3} and set(rep.ended) == {LUNA}


def test_a_refused_provider_ends_at_once_and_every_other_goes_on(night) -> None:
    night.says[LUNA] = NO_CREDIT  # the account's, so every model behind it
    rep = _assigned(night, {f"p{i}": (LUNA, KIMI, GROK)[i % 3] for i in range(9)}, parallel=1)
    assert _count(night) == {LUNA: 1, GROK: 3} and set(rep.ended) == {"openrouter"}


def test_a_makers_own_models_still_end_together(night) -> None:
    """Not a router: three in a row say its API is failing, as in the night."""
    night.says["gemini"] = MISS
    models = ("gemini/gemini-4-neon", "gemini/gemini-helium")
    rep = _assigned(night, {f"p{i}": models[i // 3] for i in range(6)}, parallel=1, provider_budgets={"gemini": 50})
    assert len(night.ran) == 3 and set(rep.ended) == {"gemini"}


def test_a_session_that_raises_ends_its_model_and_the_rest_finish_before_the_error_is_raised(night, monkeypatch) -> None:
    done = []

    def worker(pick: pack_loop.Pick, *, model: str, **kw: Any) -> pack_loop.Outcome:
        if model == LUNA:
            raise RuntimeError("session went away")
        done.append(pick.id)
        return pack_loop.work_one(pick, model=model, **kw)

    with pytest.raises(RuntimeError, match="session went away"):
        _assigned(night, {f"p{i}": ROUTED[i % 3] for i in range(9)}, worker=worker)
    assert sorted(done) == ["p1", "p2", "p4", "p5", "p7", "p8"]
    latest = json.loads((night.out / "pack_loop" / "LATEST.json").read_text())
    assert latest["ended"][LUNA] == "raised RuntimeError: session went away"


# ── a compare run: a lane per arm of a router ────────────────────────────────

@pytest.fixture
def sampled(night, set_comparisons, set_limits, monkeypatch):
    """A drawn sample of *per_arm* LOW packs of one repo for each of Haiku and three OpenRouter arms."""
    monkeypatch.setattr("auditor.model_scope.public", lambda _repo, **_k: True)
    set_limits({"spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.openrouter": 3,
                "pack_loop.night_sessions": 3})
    arms = "".join(f'      - {{agent: "{pack_loop.session_agent(m)}", model: {m}}}\n' for m in (HAIKU, *ROUTED))
    head = f"comparisons:\n  - name: {NAME}\n    tier: LOW\n"

    def make(per_arm: int = 3, **pack: Any) -> dict[str, list[str]]:
        set_comparisons(f"{head}    arms:\n{arms}")
        _index(night.out, _packs(120, **pack))
        doc = comparison_sample.draw(night.out, NAME, per_arm)
        samples = comparisons.config_file().parent / "samples"
        samples.mkdir(exist_ok=True)
        (samples / f"{NAME}.json").write_text(json.dumps(doc))
        set_comparisons(f"{head}    sample: samples/{NAME}.json\n    arms:\n{arms}")
        by_agent = {pack_loop.session_agent(m): m for m in (HAIKU, *ROUTED)}
        return {by_agent[a]: ids for a, ids in doc["arms"].items()}

    return make


class Hand:
    base = "http://audit.invalid"

    def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
        return {"ids": [pid], "prompt": ""}


def _compare(night: Night, **kw: Any) -> dict[str, Any]:
    return comparison_sample.run(night.out, NAME, **{
        "budget_usd": 10, "api": Hand(), "binary": "claude", "recover_map": {}, "ci": lambda *_a, **_k: [],
        "holds": lambda *_a: "", "sync": lambda _r: "", "month_left": lambda: 100.0} | kw)


def test_a_routers_arms_have_a_lane_each_and_say_their_shared_budget(night, sampled) -> None:
    dealt = sampled()
    by_lane = comparison_sample.lanes(comparisons.by_name(NAME), comparison_sample.plan(night.out, NAME))
    assert {k: v["ids"] for k, v in by_lane.items()} == {"anthropic": dealt[HAIKU], **{m: dealt[m] for m in ROUTED}}
    text = comparison_sample.render_lanes(by_lane, {"anthropic": 5.0, "openrouter": 3.0}, at_once=3)
    assert "at most 3 at once in all" in text
    assert f"{LUNA}: fix-loop:gpt-5.6-luna · 3 packs in this order · night budget $3.00, one for all 3 openrouter lanes" in text


@pytest.mark.parametrize("pack", [{}, {"file_path": "pkg/m.py"}], ids=["files apart", "all on one file"])
def test_lanes_share_a_repo_three_at_once_one_an_arm_each_arm_in_the_samples_order(night, sampled, monkeypatch, pack) -> None:
    dealt = sampled(**pack)
    seats = Seats(monkeypatch, meet=0 if pack else 3)  # all 12 packs are one repo's
    got = _compare(night, worker=seats.work)
    assert seats.peak == (1 if pack else 3) and set(seats.by_model.values()) == {1}
    assert {m: [p for p, on in night.ran if on == m] for m in dealt} == dealt  # each its own packs, in order
    assert {k: v["sessions"] for k, v in got["lanes"].items()} == {"anthropic": 3, LUNA: 3, KIMI: 3, GLM: 3}
    assert {(r["agent"], r["comparison"]) for r in night.rows()} == {(pack_loop.session_agent(m), NAME) for m in dealt}


def test_an_arm_whose_next_pack_waits_for_a_file_doesnt_skip_ahead(night, monkeypatch) -> None:
    on = {"p0": LUNA, "p1": KIMI, "p2": KIMI}
    monkeypatch.setattr(pack_loop, "route", lambda p, **_k: pack_loop.Route(on[p.id], "compare", ""))
    entries = [{**e, "file_path": f} for e, f in zip(_packs(3), ("pkg/m.py", "pkg/m.py", "pkg/n.py"), strict=True)]
    night.run(entries, ids=list(on), by_lane=True, parallel=3, per_provider=3, provider_budgets={"openrouter": 3})
    assert [p for p, _ in night.ran] == ["p0", "p1", "p2"]


def test_the_severity_cap_counts_a_providers_lanes_together(night, sampled, set_limits) -> None:
    sampled()
    set_limits({"pack_loop.night_packs_per_severity.openrouter": 4})
    got = _compare(night)
    assert len(night.by("openrouter")) == 4 and len(night.by("anthropic")) == 3
    assert got["lanes"][LUNA]["stopped"] == "per-severity limit reached (openrouter LOW)"


def test_the_night_budget_counts_a_providers_lanes_together(night, sampled, monkeypatch) -> None:
    sampled()
    monkeypatch.setattr(fix_loop, "run_pack", lambda *, budget_usd, **_k: {
        "total_cost_usd": budget_usd, "num_turns": 2, "result": "RESULT: blocked"})
    got = _compare(night)
    assert 2.5 < got["spent"]["openrouter"] <= 3  # all but what is under the least a session may have
    assert got["lanes"]["anthropic"]["sessions"] == 3


def test_a_failing_arm_ends_alone_and_its_packs_wait_for_the_next_run(night, sampled) -> None:
    dealt = sampled(per_arm=5)
    night.says[KIMI] = MISS
    got = _compare(night)
    assert _count(night) == {HAIKU: 5, LUNA: 5, KIMI: 3, GLM: 5}
    assert "in a row" in got["lanes"][KIMI]["stopped"] and got["lanes"][GLM]["stopped"] == "no packs left to try"
    assert night.skipped() == {(KIMI, "model_undecided"): 2}
    assert comparison_sample.plan(night.out, NAME)["runnable"] == dealt[KIMI][3:]


# ── several sessions in one repo: real git ───────────────────────────────────

def _answer(calls: list[dict[str, Any]]) -> Any:
    class Reply:
        status_code = 200

        def raise_for_status(self) -> None: ...

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 200}}
    return Reply()


def test_a_worktree_is_tried_again_when_another_git_step_held_the_checkouts_config(checkout: Path, monkeypatch) -> None:
    """Why the lock covers the push: ``push -u`` and ``worktree add`` both write ``.git/config``, and git doesn't wait
    for it. A push that isn't the loop's takes no lock of ours, so the add is tried once more."""
    held, waits, real = checkout / ".git" / "config.lock", [], pack_loop.time.sleep
    lets_go = False

    def sleep(s: float) -> None:
        if s != pack_loop.CONFIG_LOCK_WAIT_S:  # subprocess sleeps too, while it waits for git
            return real(s)
        waits.append(s)
        if lets_go:
            held.unlink()

    monkeypatch.setattr(pack_loop, "CONFIG_LOCK_WAIT_S", 0.4321)
    monkeypatch.setattr(pack_loop.time, "sleep", sleep)
    held.touch()
    with pytest.raises(subprocess.CalledProcessError):  # held for good: git's own refusal, twice
        pack_loop.make_worktree(checkout, "pack-x")
    assert len(waits) == 1
    lets_go = True
    wt, branch = pack_loop.make_worktree(checkout, "pack-x")
    assert len(waits) == 2 and wt.is_dir() and _git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip() == branch


def test_three_sessions_fetch_commit_push_and_clean_up_in_one_checkout_at_once(tmp_path: Path, checkout: Path, monkeypatch, keys) -> None:
    """Real worktrees, commits and pushes of one checkout, three rounds of three. All three sessions have their worktree
    before any goes on, and all three commit and push together; beside them, worktrees come and go. Every step that
    writes what the worktrees share is done under the repo's git lock, and every pack's branch lands with its own change."""
    monkeypatch.setattr(pack_loop, "GIT_LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(agent_tokens, "session_token", lambda a: a)
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    out, prs, unlocked, steps = tmp_path / "out", {}, [], Counter()
    _index(out, _packs(12))
    inside, pushing, turn, seen = threading.Barrier(3), threading.Barrier(3), threading.local(), threading.Lock()

    def shared(args: tuple[str, ...]) -> str:
        return next((s for s in ("fetch", "worktree add", "worktree remove", "push", "update-ref")
                     if " ".join(args).startswith(s)), "")

    @contextmanager
    def owned(key: Any, *, real: Any = pack_loop.repo_git_lock) -> Iterator[None]:
        """The real lock, noting which thread holds it: a flock tried from outside says only that some thread does."""
        with real(key):
            turn.holds = True
            try:
                yield
            finally:
                turn.holds = False

    def watched(real: Any) -> Any:
        def git(cwd: Any, *args: str, **kw: Any) -> str:
            if step := shared(args):
                [path] = (tmp_path / "locks").iterdir()
                with path.open("a") as fh, seen:
                    steps[step] += 1
                    # this thread is inside the lock until git returns, and the lock keeps everyone else out
                    if not getattr(turn, "holds", False):
                        unlocked.append(step)
                    else:
                        with pytest.raises(BlockingIOError):
                            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return real(cwd, *args, **kw)
        return git

    class Server(Api):
        def pr_summary(self, pack_id: str, evidence: str, agent: str) -> dict[str, Any]:
            pushing.wait(WAIT_S)  # the commit and the push come next
            return super().pr_summary(pack_id, evidence, agent)

    def post(_url: str, *, json: dict[str, Any], **_kw: Any) -> Any:
        turn.n = getattr(turn, "n", 0) + 1
        if turn.n % 2:  # each session's first turn: its worktree is there
            inside.wait(WAIT_S)
            return _answer([_call("write_file", path=f"pkg/{json['model'].split('/')[-1]}_{turn.n}.py", content="x = 1\n")])
        return _answer([_call("validate", summary="Add it.", pack_tests=["tests/test_m.py::test_x"])])

    def open_pr(_wt: Path, branch: str, *_a: Any, **_k: Any) -> str:
        with seen:
            return prs.setdefault(branch, f"https://github.com/o/r/pull/{len(prs) + 1}")

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(fix_loop, "AgentApi", lambda *_a: Server(RESOLVED))
    monkeypatch.setattr(fix_loop, "run_pack", partial(fix_loop.run_pack, pr=open_pr))
    monkeypatch.setattr(pack_loop, "pr_for", lambda _wt, branch, **_k: prs.get(branch, ""))
    monkeypatch.setattr(pack_loop, "repo_git_lock", owned)
    monkeypatch.setattr(pack_loop, "_git", watched(pack_loop._git))
    monkeypatch.setattr(fix_loop, "_git", watched(fix_loop._git))

    def worker(pick: pack_loop.Pick, **kw: Any) -> pack_loop.Outcome:
        wt, branch = pack_loop.make_worktree(checkout, f"{pick.id}-empty")
        assert pack_loop.remove_if_empty(checkout, wt, branch)
        return pack_loop.work_one(pick, **kw)

    assign = {f"p{i}": ROUTED[i % 3] for i in range(9)}
    rep = pack_loop.run(out, api=Hand(), binary="claude", limit=None, budget_usd=0, per_pack_usd=1, assign=assign,
                        provider_budgets={"openrouter": 3}, parallel=3, per_provider=3, worker=worker,
                        holds=lambda *_a: "", sync=lambda _r: "", recover_map={}, ci=lambda *_a, **_k: [])
    assert [(o.error, bool(o.pr_url)) for o in rep.outcomes] == [("", True)] * 9
    assert steps == {"fetch": 18, "worktree add": 18, "worktree remove": 9, "update-ref": 9, "push": 9} and not unlocked
    assert {o.pick.id: o.agent for o in rep.outcomes} == {p: pack_loop.session_agent(m) for p, m in assign.items()}
    for o in rep.outcomes:
        log = _git(checkout, "log", "--format=%B", f"origin/dev..origin/{o.branch}")
        assert log.count("Pack: ") == 1 and f"Pack: {o.pick.id}\n" in log and f"Agent: {o.agent}" in log
        [added] = _git(checkout, "diff", "--name-only", "origin/dev", f"origin/{o.branch}").split()
        assert o.model.split("/")[-1] in added
    _git(checkout, "fsck", "--strict")


# ── the command line ─────────────────────────────────────────────────────────

@pytest.fixture
def command(monkeypatch, set_limits, tmp_path):
    set_limits({"pack_loop.night_sessions": 3, "pack_loop.night_sessions_per_provider": 2,
                "spend.pack_loop_night_usd.anthropic": 10, "spend.pack_loop_night_usd.openrouter": 3})
    monkeypatch.setattr("conductor.publish.public_base_url", lambda: "https://audit.invalid")
    monkeypatch.setattr(agent_tokens, "job_token", lambda: "t")
    monkeypatch.setattr(pack_loop, "preflight", lambda _b: "1")
    monkeypatch.setattr("auditor.night_start.mark_worked", lambda _o: None)
    seen: dict[str, Any] = {}
    monkeypatch.setattr(pack_loop, "run", lambda *_a, **kw: seen.update(kw) or pack_loop.Report(started_at=""))

    def go(*argv: str) -> dict[str, Any]:
        seen.clear()
        cli._run_pack_loop(cli._build_parser().parse_args(["pack-loop", *argv]), str(tmp_path))
        return seen

    return go


def test_only_assign_and_the_night_run_sessions_at_once(command) -> None:
    def shape(kw: dict[str, Any]) -> tuple[Any, ...]:
        assert (kw["stopping"] is not None) == (kw["parallel"] > 1)  # Ctrl-C can't reach a session in a thread
        return kw["assign"], kw["model"], kw["parallel"], kw["per_provider"], kw["limit"], bool(kw.get("by_lane"))

    assert shape(command("--assign", f"{LUNA}=p1", "--assign", f"{KIMI}=p2", *(
        x for i in range(3, 6) for x in ("--assign", f"{GLM}=p{i}")))) == (
        {"p1": LUNA, "p2": KIMI, "p3": GLM, "p4": GLM, "p5": GLM}, None, 3, 3, 5, False)
    assert shape(command("--model", LUNA, "--budget-usd", "1")) == (None, LUNA, 1, 1, 3, False)
    assert shape(command("--nightly")) == (None, None, 3, 2, None, False)


@pytest.mark.parametrize(("argv", "says"), [
    (["--assign", f"{LUNA}=p1", "--assign", f"{KIMI}=p1"], "names a pack twice: p1"),
    (["--assign", f"{LUNA}=p1", "--model", KIMI], "neither --model"),
    (["--assign", f"{LUNA}=p1", "--nightly"], "neither --nightly"),
    (["--assign", f"{LUNA}:free=p1"], ":free"),
    (["--assign", "openai/gpt-5.6=p1"], "no night budget for openai"),
    (["--assign", f"{HAIKU}=p1"], "--budget-usd is required")])
def test_an_assignment_that_couldnt_run_is_refused_before_any_session(command, argv, says) -> None:
    with pytest.raises(SystemExit, match=says):
        command(*argv)


def test_a_named_pack_that_isnt_in_the_queue_says_so(night) -> None:
    rep = _assigned(night, {"p0": LUNA, "typo": KIMI})  # the queue holds p0 and p1
    assert night.ran == [("p0", LUNA)] and [s["id"] for s in rep.skipped] == ["typo"]
