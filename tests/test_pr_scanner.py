"""The cleanup crew's PR bots (auditor/pr_scanner.py): a session, as its author, for each blocked agent PR, under its own day cap.

A leased PR gets no second session, a person's PR is never read or worked, a pass with nothing to do starts nothing
and spends nothing, and the cap refuses a session that won't fit."""
from __future__ import annotations

import functools
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from auditor import agents_config, opened_prs, pack_loop, pr_fixes, pr_lease, pr_scanner, standing_agents

SLUG = "acme/demo"
HAIKU = "claude-code:claude-haiku-5.5"
OPUS = "claude-code:claude-opus-5.5"
NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)  # inside the standing agent's term


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


RED = {"state": "OPEN", "headRefName": "fix/pack-loop-x",
       "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}]}
GREEN = {"state": "OPEN", "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}]}


def _loop_pr(n: int, model: str) -> dict:
    return {"pack_id": f"p-{n}", "repo": "demo", "checkout": "/x/demo", "branch": f"fix/pack-loop-{n}", "model": model,
            "fixes": 0, "state": "", "needs_human": False}


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")
    (tmp_path / "pack_loop").mkdir()
    return tmp_path


def _follow(out: Path, prs: dict[int, str]) -> None:
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(n): _loop_pr(n, m) for n, m in prs.items()}))


class Forge:
    """``gh pr view`` for the tests: what each PR shows, and every PR it was asked about."""

    def __init__(self, views: dict[int, dict]) -> None:
        self.views, self.asked = views, []

    def __call__(self, url: str) -> dict:
        self.asked.append(url)
        return self.views[int(url.rsplit("/", 1)[1])]


def _never(*_a, **_k):
    raise AssertionError("a pass with nothing to do went past the selection")


RED_CI, CONFLICTS, REVIEWS = (pr_scanner.Bot(n, st) for n, st in (
    ("red_ci_bot", "red"), ("conflict_resolution_bot", "conflict"), ("review_bot", "review")))


def _scan(out: Path, forge: Forge, who: pr_scanner.Bot = RED_CI, **kw) -> pr_scanner.Pass:
    kw = {"spent": lambda _now: 0.0, "month": lambda: 100.0, "preflight": lambda _b: "ok", "now": NOW, **kw}
    return pr_scanner.scan(out, who, binary="claude", day_usd=10, per_session_usd=3, view=forge, **kw)


def _ci(fixer):
    return functools.partial(pack_loop.ci_pass, fixer=fixer, sync=lambda _repo: "")


def test_a_pass_with_nothing_to_do_starts_no_session_and_spends_nothing(out: Path) -> None:
    _follow(out, {7: "claude-opus-5-5"})  # green
    forge = Forge({7: GREEN})
    rep = _scan(out, forge, ci=_never, spent=_never, month=_never, preflight=_never)
    assert rep.todo == [] and rep.ci == [] and rep.spent == 0 and not rep.stopped
    assert forge.asked == [_url(7)]  # one read of the forge, nothing else
    status = json.loads((out / "pack_loop" / pr_fixes.scanner_status(RED_CI.name)).read_text())
    assert status["todo"] == [] and status["spent"] == 0
    # recorded as its standing agent's quiet run, so the watchdog sees the timer is alive; the next quiet pass isn't
    agent = standing_agents.get(RED_CI.agent_id)
    assert [r["outcome"] for r in standing_agents.runs(agent, out)] == ["quiet"]
    _scan(out, Forge({7: GREEN}), ci=_never, spent=_never)
    assert len(standing_agents.runs(agent, out)) == 1


def test_a_persons_pr_is_never_read_or_worked(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    forge = Forge({1: RED, 4: RED})  # 4 is a person's: in neither prs.json nor the registry
    ran: list[str] = []

    def fixer(r, p, v, **kw):
        ran.append(r.url)
        return r

    rep = _scan(out, forge, ci=_ci(fixer))
    assert ran == [_url(1)] and rep.todo == [_url(1)]
    assert _url(4) not in forge.asked


def test_a_leased_pr_gets_no_second_session(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5", 2: "claude-haiku-5-5"})
    # Selection judges the lease at the scan's frozen NOW; the loop reads the real clock, and a later claim
    # drops anything already expired against that clock (LEASE_S after a noon claim). Hold it from whichever is later.
    pr_lease.claim(out, _url(2), HAIKU, now=max(NOW, datetime.now(UTC)))  # an interactive Haiku session holds 2
    ran: list[tuple[str, str, str]] = []

    def fixer(r, p, v, **kw):
        ran.append((r.url, pr_lease.leases(out)[r.url]["agent"], pack_loop.current_lane()))
        r.result_line = "RESULT: pushed"
        return r

    rep = _scan(out, Forge({1: RED, 2: RED}), ci=_ci(fixer))
    assert rep.leased == [_url(2)] and rep.todo == [_url(1)]
    # one session, as its author, holding the PR's lease, its spend in the scanner's own ledger lane
    assert ran == [(_url(1), HAIKU, pr_scanner.LANE)]
    assert pr_lease.leases(out)[_url(2)]["agent"] == HAIKU and _url(1) not in pr_lease.leases(out)
    prs = json.loads((out / "pack_loop" / "prs.json").read_text())
    assert prs[_url(1)]["fixes"] == 1 and prs[_url(2)]["fixes"] == 0
    assert pack_loop.current_lane() == pack_loop.LANE  # the lane is the scanner's only inside its pass


def test_the_cap_refuses_a_session_that_wont_fit(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    rep = _scan(out, Forge({1: RED}), ci=_never, spent=lambda _now: 9.5)  # $0.50 left: under one session's floor
    assert rep.ci == [] and rep.stopped.startswith("budget: $0.50 left")
    caps: list[float] = []

    def fixer(r, p, v, *, budget_usd, **kw):
        caps.append(budget_usd)
        return r

    _scan(out, Forge({1: RED}), ci=_ci(fixer), spent=lambda _now: 8.0)  # $2 left: one session, capped at $2, not $3
    assert caps == [2.0]
    # the month's lane binds too, and an unreadable ledger never reads as $0
    assert _scan(out, Forge({1: RED}), ci=_never, month=lambda: 0.4).stopped.startswith("budget")
    assert "can't be read" in _scan(out, Forge({1: RED}), ci=_never, spent=lambda _now: None).stopped


def test_a_pr_no_harness_runs_as_its_author_is_left_never_given_to_another_model(out: Path) -> None:
    _follow(out, {1: "openai/gpt-5"})  # an outside model whose provider has no budget
    opened_prs.register(out, agent=OPUS, repo="demo", pr=3, head="ab" * 20, pack_backed=False)
    signed = {**RED, "commits": [{"messageHeadline": "fix", "messageBody": "Agent: claude-code:claude-opus-5.5"}]}
    rep = _scan(out, Forge({1: RED, 3: signed}), ci=_never)
    assert rep.todo == [] and set(rep.left) == {_url(1), _url(3)}
    assert "has no budget" in rep.left[_url(1)] and "registered PR" in rep.left[_url(3)]
    assert "left " + _url(1) in pr_scanner.render(rep)


def test_a_stopped_or_suspended_scanner_reads_nothing(out: Path, monkeypatch) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    forge = Forge({1: RED})
    monkeypatch.setattr("auditor.suspension.covering", lambda *a, **k: {"id": "s1", "reason": "kill switch"})
    assert "suspended" in _scan(out, forge, ci=_never).stopped
    monkeypatch.undo()
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG)
    for _ in range(3):
        standing_agents.record(RED_CI.agent_id, out, outcome="failed", note="boom", now=NOW)
    assert "is stopped" in _scan(out, forge, ci=_never).stopped
    assert forge.asked == []


def test_sessions_in_the_scanners_lane_are_recorded_there(monkeypatch) -> None:
    rows: list[tuple[str, str]] = []

    class Ledger:
        def record_manual(self, lane, usd, *, note, key, agent):
            rows.append((lane, key))

    monkeypatch.setattr("auditor.spend_ledger.get_ledger", lambda: Ledger())
    with pack_loop.in_lane(pr_scanner.LANE):
        pack_loop.record_spend({"session_id": "s1", "total_cost_usd": 0.2}, "claude-haiku-5-5", "ci-fix:p-1")
    pack_loop.record_spend({"session_id": "s2", "total_cost_usd": 0.2}, "claude-haiku-5-5", "ci-fix:p-1")
    assert rows == [("pr_scanner", "pr_scanner:s1"), ("pack_loop", "pack_loop:s2")]


REVIEW = {"state": "OPEN", "headRefName": "fix/pack-loop-1", "statusCheckRollup": [
    {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"},
    {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}]}
CONFLICT = {**RED, "mergeable": "CONFLICTING"}


def test_a_prs_sessions_are_spaced_and_a_pass_starts_at_most_its_share(out: Path) -> None:
    """A session that ends without changing the PR (a usage limit, a refused box) must not spend its attempts in
    fifteen minutes, and a pass must end inside its unit's timeout: the rest wait for a later pass."""
    _follow(out, {n: "claude-haiku-5-5" for n in (1, 2, 3, 4)})
    prs_file = out / "pack_loop" / "prs.json"
    prs = json.loads(prs_file.read_text())
    prs[_url(1)]["attempt_at"] = (NOW - timedelta(minutes=10)).isoformat()  # its last session started 10 minutes ago
    prs_file.write_text(json.dumps(prs))
    ran: list[str] = []

    def fixer(r, p, v, **kw):
        ran.append(r.url)
        r.error = "usage limit"
        return r

    rep = _scan(out, Forge({n: RED for n in (1, 2, 3, 4)}), ci=_ci(fixer))
    assert ran == [_url(2), _url(3)] and RED_CI.max_sessions == 2
    assert set(rep.later) == {_url(1), _url(4)} and "later " + _url(4) in pr_scanner.render(rep)
    prs = json.loads(prs_file.read_text())
    assert [prs[_url(n)].get("fixes") for n in (1, 2, 3, 4)] == [0, 1, 1, 0]
    assert all(prs[_url(n)].get("attempt_at") for n in (2, 3))  # the CI pass records when it took the attempt


def test_a_pr_nobody_can_run_as_goes_to_a_person_when_the_budget_is_spent(out: Path, monkeypatch) -> None:
    entry = {**_loop_pr(1, "claude-haiku-5-5"), "author": "fix-loop:gone-1"}  # no harness, and no interactive agent
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(1): entry, _url(2): _loop_pr(2, "claude-haiku-5-5")}))
    labelled: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why, **_k: labelled.append(url))
    rep = _scan(out, Forge({1: RED, 2: RED}), ci=_ci(_never), spent=lambda _now: 10.0, preflight=_never)
    assert rep.stopped.startswith("budget") and rep.todo == [_url(1)] and labelled == [_url(1)]


def test_expired_does_not_record_and_broken_ledger_or_failing_sessions_count_as_failed(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    agent = standing_agents.get(RED_CI.agent_id)

    # An expired standing agent records nothing (does not append quiet rows indefinitely after term.until).
    expired_now = agent.ends + timedelta(hours=1)
    rep_exp = _scan(out, Forge({1: RED}), ci=_never, now=expired_now)
    assert "is expired" in rep_exp.stopped
    assert standing_agents.runs(agent, out) == []

    # An unreadable spend ledger records failed (not quiet), so repeated failures can stop the job.
    rep_led = _scan(out, Forge({1: RED}), ci=_never, spent=lambda _now: None)
    assert "can't be read" in rep_led.stopped
    assert [r["outcome"] for r in standing_agents.runs(agent, out)] == ["failed"]

    # All attempted sessions ending in error records failed too.
    def broken(r, p, v, **kw):
        r.action, r.error = "fix", "agent box refused"
        return r

    _scan(out, Forge({1: RED}), ci=_ci(broken), now=NOW + timedelta(minutes=5))
    assert [r["outcome"] for r in standing_agents.runs(agent, out)] == ["failed", "failed"]


# ── outside models, and a registered PR by the same model in another harness ─────────────────────────

CURSOR_GROK = "cursor:grok-4.7"


@pytest.fixture
def grok(out: Path, monkeypatch) -> Path:
    """The fix loop can run Grok on ``demo``, and the host has a checkout of it."""
    monkeypatch.setattr("auditor.model_scope.check", lambda *a, **k: None)
    monkeypatch.setattr("auditor.providers.api_key", lambda p: "k")
    monkeypatch.setattr("auditor.limits.pack_loop_night_usd", lambda: {"xai": 50.0, "anthropic": 10.0})
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"demo": Path("/x/demo")})
    return out


def _signed(agent: str, view: dict = RED) -> dict:
    return {**view, "headRefName": "feat/thing", "commits": [{"messageHeadline": "x", "messageBody": f"Agent: {agent}"}]}


def test_one_day_cap_covers_every_providers_sessions(grok: Path) -> None:
    _follow(grok, {1: "claude-haiku-5-5", 2: "xai/grok-4.7"})
    caps: list[tuple[str, float]] = []

    def fixer(r, p, v, *, budget_usd, model, **kw):
        caps.append((model, budget_usd))
        r.model, r.cost_usd, r.result_line = model, 2.0, "RESULT: pushed x"
        return r

    rep = _scan(grok, Forge({1: RED, 2: RED}), ci=_ci(fixer), spent=lambda _now: 7.0)  # $3 left for both
    assert caps == [("claude-haiku-5-5", 3.0), ("xai/grok-4.7", 1.0)] and rep.spent == 4.0


def test_a_pass_with_only_outside_sessions_needs_no_claude(grok: Path) -> None:
    _follow(grok, {2: "xai/grok-4.7"})
    rep = _scan(grok, Forge({2: RED}), ci=_ci(lambda r, p, v, **kw: r), preflight=_never)
    assert rep.todo == [_url(2)]


def test_a_provider_at_its_month_cap_costs_a_pr_no_attempt(grok: Path, monkeypatch) -> None:
    _follow(grok, {2: "xai/grok-4.7"})
    monkeypatch.setattr("auditor.spend_ledger.SpendLedger.remaining", lambda self, lane, model=None: 0.0)
    rep = _scan(grok, Forge({2: RED}), ci=_never)
    assert rep.todo == [] and "month cap" in rep.left[_url(2)]


def test_cursor_groks_pr_waits_half_an_hour_then_the_fix_loops_grok_takes_it(grok: Path) -> None:
    opened_prs.register(grok, agent=CURSOR_GROK, repo="demo", pr=5, head="ab" * 20, pack_backed=False)
    forge = Forge({5: _signed(CURSOR_GROK)})
    rep = _scan(grok, forge, ci=_never)  # just seen red: its own agent may be on it
    assert rep.todo == [] and "takes it on at" in rep.left[_url(5)]
    seen: list[tuple[str, dict]] = []

    def fixer(r, p, v, *, model, **kw):
        seen.append((model, dict(p)))
        r.result_line = "RESULT: pushed x"
        return r

    later = NOW + pr_scanner.REGISTERED_AFTER
    assert _scan(grok, forge, ci=_never, now=later, dry_run=True).todo == [_url(5)]
    assert not (grok / "pack_loop" / "prs.json").exists()  # a dry run takes nothing on
    rep = _scan(grok, forge, ci=_ci(fixer), now=later + timedelta(minutes=2))
    assert rep.todo == [_url(5)] and len(seen) == 1
    model, entry = seen[0]
    assert model == "xai/grok-4.7" and entry["branch"] == "feat/thing" and entry["checkout"] == "/x/demo"
    # still its author's PR, its commits still checked, and the attempts now counted
    kept = json.loads((grok / "pack_loop" / "prs.json").read_text())[_url(5)]
    assert (kept["author"], kept["source"], kept["fixes"]) == (CURSOR_GROK, "registered", 1)
    stranger = Forge({5: _signed(OPUS)})
    assert _scan(grok, stranger, ci=_never, now=later + timedelta(hours=2)).looked_at == 0


def test_a_grok_prs_review_runs_on_grok(grok: Path, monkeypatch) -> None:
    entry = {**_loop_pr(5, "xai/grok-4.7"), "author": CURSOR_GROK, "source": "registered"}
    (grok / "pack_loop" / "prs.json").write_text(json.dumps({_url(1): _loop_pr(1, "xai/grok-4.7"), _url(5): entry}))
    monkeypatch.setattr(pack_loop, "needs_human", _never)
    ran: list[tuple[str, str]] = []

    def fixer(r, p, v, *, model, **kw):
        ran.append((r.state, model))
        r.action, r.result_line = "review", "RESULT: reviewed 0 findings"
        return r

    rep = _scan(grok, Forge({1: REVIEW, 5: _signed(CURSOR_GROK, REVIEW)}), REVIEWS, ci=_ci(fixer))
    assert ran == [("review", "xai/grok-4.7")] * 2 and [r.bot for r in rep.ci] == ["review_bot"] * 2


# ── three bots ───────────────────────────────────────────────────────────────

def test_each_bot_works_only_its_own_kind_of_block(out: Path) -> None:
    _follow(out, {n: "claude-haiku-5-5" for n in (1, 2, 3)})
    forge = Forge({1: RED, 2: CONFLICT, 3: REVIEW})
    ran: list[tuple[str, str]] = []

    def fixer(r, p, v, **kw):
        ran.append((r.url, r.state))
        r.result_line = "RESULT: pushed"
        return r

    for who in (CONFLICTS, RED_CI, REVIEWS):
        assert _scan(out, forge, who, ci=_ci(fixer)).looked_at == 1
    assert ran == [(_url(2), "conflict"), (_url(1), "red"), (_url(3), "review")]
    prs = json.loads((out / "pack_loop" / "prs.json").read_text())
    assert (prs[_url(1)]["fixes"], prs[_url(2)]["conflicts"], prs[_url(3)]["reviews"]) == (1, 1, 1)
    assert prs[_url(2)]["fixes"] == 0  # a conflict with a busy dev uses up no CI fix


def test_a_fixed_prs_review_starts_at_once_and_a_second_fix_waits(out: Path) -> None:
    """red_ci_bot hands off to review_bot through the PR itself: its push left only the review red."""
    _follow(out, {1: "claude-haiku-5-5"})
    prs_file = out / "pack_loop" / "prs.json"
    prs = json.loads(prs_file.read_text())
    at = (NOW - timedelta(minutes=6)).isoformat()
    prs[_url(1)] |= {"fixes": 1, "attempt_at": at, "attempts_at": {"fixes": at}}
    prs_file.write_text(json.dumps(prs))
    assert _url(1) in _scan(out, Forge({1: RED}), ci=_never).later
    # its state is kept a minute for the next reader, so the next pass is a little later
    rep = _scan(out, Forge({1: REVIEW}), REVIEWS, ci=_ci(lambda r, p, v, **kw: r), now=NOW + timedelta(minutes=2))
    assert rep.todo == [_url(1)] and rep.later == {}


def test_a_pr_that_changed_its_block_since_the_selection_is_the_other_bots(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})

    class Moves(Forge):
        def __call__(self, url: str) -> dict:
            self.asked.append(url)
            return RED if len(self.asked) == 1 else CONFLICT

    rep = _scan(out, Moves({}), ci=_ci(_never))
    assert [r.action for r in rep.ci] == ["left"] and "another bot" in rep.ci[0].error
    assert json.loads((out / "pack_loop" / "prs.json").read_text())[_url(1)]["fixes"] == 0


def test_bots_running_at_once_cant_each_spend_the_same_day(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5", 2: "claude-haiku-5-5"})
    forge = Forge({1: RED, 2: REVIEW})
    inner: list[pr_scanner.Pass] = []
    caps: list[float] = []

    def fixer(r, p, v, *, budget_usd, **kw):
        caps.append(budget_usd)
        if r.state == "red":  # while this session runs, with its cost not in the ledger yet
            inner.append(_scan(out, forge, REVIEWS, ci=_ci(fixer), spent=lambda _now: 6.0, now=datetime.now(UTC)))
        return r

    agent_term = standing_agents.get("review-bot").ends
    if datetime.now(UTC) >= agent_term:
        pytest.skip("the standing agent's term is over")
    _scan(out, forge, ci=_ci(fixer), spent=lambda _now: 6.0)  # $4 left: $3 held by the first, $1 for the other
    assert caps == [3.0, 1.0] and inner[0].todo == [_url(2)]
    holds = out / "pack_loop" / pr_scanner.HOLDS
    assert json.loads(holds.read_text()) == {}  # both given back
    holds.write_text("not json")
    assert "can't be read" in _scan(out, forge, ci=_never, now=NOW + timedelta(hours=2)).stopped  # never as nothing held


def test_a_bot_turned_away_from_a_pr_never_drops_the_hold_of_the_one_at_work(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    forge, holds = Forge({1: RED}), out / "pack_loop" / pr_scanner.HOLDS

    def held() -> list[float]:
        return sorted(h["usd"] for h in json.loads(holds.read_text()).values())

    seen: list[list[float]] = []

    def second(*_a, **_kw):  # it picked the PR before the first took the lease, so its CI pass starts nothing
        seen.append(held())
        return []

    def first(*_a, **_kw):
        _scan(out, forge, ci=second)
        seen.append(held())
        return []

    _scan(out, forge, ci=first)
    assert seen == [[3.0, 3.0], [3.0]] and held() == []


def test_the_month_is_read_again_before_each_session(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    left = iter([4.0, 1.5])  # another bot spent $2.50 of the month since this pass began
    caps: list[float] = []

    def fixer(r, p, v, *, budget_usd, **kw):
        caps.append(budget_usd)
        return r

    _scan(out, Forge({1: RED}), ci=_ci(fixer), month=lambda: next(left))
    assert caps == [1.5]


def test_one_bad_hold_until_is_skipped_and_a_naive_one_still_counts(out: Path) -> None:
    """pack_loop/cleanup_holds.json is what a running session may still spend. One missing, empty or unparseable
    ``until`` used to raise inside the hold filter and stop the pass; a naive ``until`` raised TypeError against the
    pass's aware clock. The live holds still count, and the pass still runs."""
    _follow(out, {1: "claude-haiku-5-5"})
    # far from the host clock: a new hold is reserved against datetime.now, not the pass's now
    (out / "pack_loop" / pr_scanner.HOLDS).write_text(json.dumps({
        "good": {"usd": 1.25, "until": "2099-01-01T00:00:00+00:00"},
        "naive": {"usd": 2.75, "until": "2099-06-01T00:00:00"},
        "missing": {"usd": 40},
        "empty": {"usd": 40, "until": ""},
        "malformed": {"usd": 40, "until": "not-a-time"},
        "none": {"usd": 40, "until": None},
        "expired": {"usd": 9, "until": "2020-01-01T00:00:00+00:00"},
        "naive_expired": {"usd": 9, "until": "2020-01-01T00:00:00"},
    }))
    caps: list[float] = []

    def fixer(r, p, v, *, budget_usd, **kw):
        caps.append(budget_usd)
        return r

    # $5 spent, $4 still held (the aware hold and the naive one): $1 left, so the session is capped at $1, not stopped
    rep = _scan(out, Forge({1: RED}), ci=_ci(fixer), spent=lambda _now: 5.0)
    assert caps == [1.0] and rep.stopped == "" and rep.todo == [_url(1)], (
        caps, rep.stopped, [(r.action, r.error) for r in rep.ci])


def test_unreadable_holds_count_as_a_failed_pass(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    (out / "pack_loop" / pr_scanner.HOLDS).write_text("not json")
    assert _scan(out, Forge({1: RED}), ci=_never).stopped == pr_scanner.HOLDS_UNREADABLE
    assert [r["outcome"] for r in standing_agents.runs(standing_agents.get(RED_CI.agent_id), out)] == ["failed"]


def test_an_ask_is_used_up_by_the_next_pass_even_when_it_finds_nothing(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    pr_scanner.request(out, "red_ci_bot", OPUS)
    assert _scan(out, Forge({1: GREEN}), ci=_never).requested_by == OPUS
    assert pr_scanner.status(out)[1]["requested_by"] == ""


def test_one_bots_failure_or_a_long_pass_is_contained_when_all_run_in_turn(out: Path, monkeypatch, capsys) -> None:
    import argparse

    import cli

    ran: list[str] = []

    def scan(_out, who, **_kw):
        ran.append(who.name)
        if who.name == "conflict_resolution_bot":
            raise RuntimeError("boom")
        return pr_scanner.Pass(started_at="now", bot=who.name)

    monkeypatch.setattr(pr_scanner, "scan", scan)
    args = argparse.Namespace(bot="", dry_run=True, claude="", json=False)
    with pytest.raises(SystemExit, match="conflict_resolution_bot: RuntimeError: boom"):
        cli._run_pr_scanner(args, str(out))
    assert ran == list(pr_scanner.SESSION_BOTS) and "review_bot" in capsys.readouterr().out
    ran.clear()
    monkeypatch.setattr(pr_scanner, "START_WITHIN_S", -1)  # too late to start any
    cli._run_pr_scanner(args, str(out))
    assert ran == []


def test_a_bot_switched_off_reads_nothing_and_a_bad_switch_is_refused(out: Path, tmp_path: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    forge = Forge({1: RED})
    off = pr_scanner.Bot("red_ci_bot", "red", enabled=False)
    assert "is off (runtime.enabled in config/agents.yaml)" in _scan(out, forge, off, ci=_never).stopped and forge.asked == []
    for name in pr_scanner.SESSION_BOTS:
        assert standing_agents.get(pr_scanner.bot(name).agent_id)  # the shipped settings are whole
    live = yaml.safe_load(agents_config.agents_config_file().read_text(encoding="utf-8"))["agents"]["red-ci-bot"]
    cfg = tmp_path / "agents.yaml"
    for runtime, why in (({"enabled": "no"}, "enabled"), ({"retry_minutes": 0}, "retry_minutes"),
                         ({"max_sessions": 9}, "max_sessions")):
        cfg.write_text(yaml.safe_dump({"agents": {"red-ci-bot": {**live, "runtime": {**live["runtime"], **runtime}}}}))
        with pytest.raises(ValueError, match=why):
            pr_scanner.bot("red_ci_bot", cfg)
    cfg.write_text(yaml.safe_dump({"agents": {"other": {k: v for k, v in live.items() if k != "aliases"}}}))
    with pytest.raises(ValueError, match="missing from"):
        pr_scanner.bot("red_ci_bot", cfg)


def test_a_non_numeric_max_sessions_is_a_value_error_not_a_type_error(tmp_path: Path, monkeypatch) -> None:
    live = yaml.safe_load(agents_config.agents_config_file().read_text(encoding="utf-8"))["agents"]["red-ci-bot"]
    cfg_path = tmp_path / "agents.yaml"
    cfg_path.write_text(yaml.safe_dump({"agents": {"red-ci-bot": live}}))
    assert pr_scanner.bot("red_ci_bot", cfg_path).max_sessions == 2  # the shipped entry is whole

    def raw_cfg(_path=None):
        return agents_config.AgentsConfig(
            agents={"red-ci-bot": agents_config.AgentEntry(
                id="red-ci-bot", archetype="examiner", started=datetime(2026, 1, 1, tzinfo=UTC),
                responsibility="x", look_at="x", ask_first="x", every_hours=1.0, when="x", grace_hours=1.0,
                done_when="x", checked_by="x", engagement="x", until=date(2026, 12, 31), stop_after_failures=1,
                spend_cap_usd=1.0,
                runtime=agents_config.AgentRuntime(enabled=True, retry_minutes=30, max_sessions=max_sessions),
            )},
            aliases={"red_ci_bot": "red-ci-bot"}, canonical_to_legacy={},
        )

    monkeypatch.setattr(agents_config, "load_agents_config", raw_cfg)
    for max_sessions in ("2", 2.0, True):
        with pytest.raises(ValueError, match="max_sessions 1 or 2"):
            pr_scanner.bot("red_ci_bot", cfg_path)


def test_an_asked_for_pass_skips_the_retry_wait_once_and_nothing_else(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5", 2: "claude-haiku-5-5"})
    prs_file = out / "pack_loop" / "prs.json"
    prs = json.loads(prs_file.read_text())
    at = (NOW - timedelta(minutes=5)).isoformat()
    prs[_url(1)] |= {"fixes": 1, "attempts_at": {"fixes": at}}
    prs[_url(2)] |= {"fixes": pack_loop.MAX_CI_FIXES, "needs_human": True}
    prs_file.write_text(json.dumps(prs))
    forge = Forge({1: RED, 2: RED})
    pr_scanner.request(out, "red_ci_bot", OPUS)
    assert pr_scanner.status(out)[1]["requested_by"] == OPUS
    assert _scan(out, forge, ci=_never, spent=lambda _now: 10.0, dry_run=True).requested_by == ""  # a dry run leaves it
    rep = _scan(out, forge, ci=_ci(lambda r, p, v, **kw: r))
    assert rep.requested_by == OPUS and rep.todo == [_url(1)]  # 2 has had its attempts
    prs = json.loads(prs_file.read_text())
    prs[_url(1)]["attempts_at"]["fixes"] = at
    prs_file.write_text(json.dumps(prs))
    assert _url(1) in _scan(out, forge, ci=_never).later  # used up
    with pytest.raises(ValueError):
        pr_scanner.request(out, "../x", OPUS)


def test_a_repo_with_no_checkout_here_gets_a_clone_of_its_own(grok: Path, tmp_path: Path, monkeypatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(pr_scanner, "CLONES", tmp_path / "clones")
    monkeypatch.setattr(pack_loop, "GIT_LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(pr_scanner.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    assert pr_scanner.checkout_for("demo", _url(5)) == Path("/x/demo") and ran == []
    assert pr_scanner.checkout_for("other", "https://github.com/acme/other/pull/9") == tmp_path / "clones" / "other"
    assert ran[0][-2:] == ["https://github.com/acme/other.git", str(tmp_path / "clones" / "other")]
    with pytest.raises(ValueError):
        pr_scanner.checkout_for("../x", _url(5))


def test_a_clone_killed_part_way_is_not_taken_for_a_whole_one(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(pr_scanner, "CLONES", tmp_path / "clones")
    monkeypatch.setattr(pack_loop, "GIT_LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(pack_loop, "checkouts", dict)

    def killed(cmd, **kw):
        (Path(cmd[-1]) / ".git").mkdir(parents=True)
        raise subprocess.TimeoutExpired(cmd, 600)

    monkeypatch.setattr(pr_scanner.subprocess, "run", killed)
    with pytest.raises(subprocess.TimeoutExpired):
        pr_scanner.checkout_for("other", "https://github.com/acme/other/pull/9")
    assert not (tmp_path / "clones" / "other").exists()


def test_every_change_of_state_the_scanner_sees_is_logged_once(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    # a cache from before the log, already showing it red: its first entry is still written
    (out / "pack_loop" / "unblock.json").write_text(json.dumps({"_meta": {"at": "2026-12-01T00:00:00+00:00"},
                                                                _url(1): {"state": "red"}}))
    views = [RED, RED, GREEN]
    for i, v in enumerate(views):
        _scan(out, Forge({1: v}), ci=_ci(lambda r, p, v, **kw: r), now=NOW + timedelta(minutes=5 * i))
    assert [s for _, s in pr_fixes.timelines(out)[_url(1)]] == ["red", "green"]


@pytest.mark.parametrize("why", ["refused", "box_refused"])
@pytest.mark.parametrize("refused, cost, failed", [(True, 0.0, False), (True, 0.2, True), (False, 0.0, True)])
def test_a_provider_turning_sessions_away_never_stops_the_bot(grok: Path, why, refused, cost, failed, monkeypatch) -> None:
    """A session its provider (or the agent box) turned away before it cost anything is not a failed pass, so it never stops the bot:
    the standing agent stays runnable for every other provider's PRs. A pass that really failed counts, and only
    three of those in a row stop the bot for every provider's PRs, until a person restarts it."""
    _follow(grok, {2: "claude-opus-5-5"})

    def fixer(r, p, v, **kw):
        r.action, r.cost_usd, r.error = "fix", cost, "session ended on error: HTTPError: 402"
        setattr(r, why, refused)
        return r

    agent = standing_agents.get(RED_CI.agent_id)
    for i in range(3):
        if i:  # the host clock, not the pass's now, is what spaces a PR's sessions
            pr_scanner.request(grok, RED_CI.name, "person")
        now = NOW + timedelta(minutes=i)
        assert _scan(grok, Forge({2: RED}), ci=_ci(fixer), now=now).todo == [_url(2)]
        st = standing_agents.state(agent, grok, now=now)
        # one or two failed passes leave it runnable; only the third stops it
        if failed and i == 2:
            assert st.status == "stopped" and "3 failed" in st.why
        else:
            assert st.runnable and st.status != "stopped"
    assert [(r["outcome"] == "failed") for r in standing_agents.runs(agent, grok)] == [failed] * 3

    _follow(grok, {3: "xai/grok-4.7"})
    ran: list[str] = []

    def other(r, p, v, **kw):
        ran.append(r.url)
        r.action, r.result_line = "fix", "RESULT: pushed"
        return r

    later = NOW + timedelta(minutes=10)
    if failed:
        forge = Forge({3: RED})
        stopped = _scan(grok, forge, ci=_ci(other), now=later)
        assert "is stopped" in stopped.stopped and forge.asked == [] and ran == []
        # a person restarts it by moving started to after the runs that stopped it
        text = Path(standing_agents.config_file()).read_text(encoding="utf-8")
        restarted = text.replace("  red-ci-bot:\n    started: 2026-12-19\n",
                                 "  red-ci-bot:\n    started: 2026-12-20T12:05:00+00:00\n", 1)
        assert restarted != text
        cfg = grok / "agents.yaml"
        cfg.write_text(restarted, encoding="utf-8")
        monkeypatch.setattr(standing_agents, "CONFIG_PATH", cfg)
        later = NOW + timedelta(minutes=11)
    rep = _scan(grok, Forge({3: RED}), ci=_ci(other), now=later)
    assert rep.todo == [_url(3)] and ran == [_url(3)], (rep.stopped, rep.left, rep.todo, ran)
    assert standing_agents.state(standing_agents.get(RED_CI.agent_id), grok, now=later).runnable


def test_a_green_pr_the_merge_route_refused_for_dev_moving_is_the_conflict_bots_until_its_head_moves(out: Path) -> None:
    from auditor import dev_moved

    _follow(out, {1: "claude-haiku-5-5"})
    dev_moved.mark(out, _url(1), "h1", "dev_moved_here", now=NOW)
    ran: list[str] = []

    def fixer(r, p, v, **kw):
        ran.append(r.state)
        r.result_line = "RESULT: pushed"
        return r

    rep = _scan(out, Forge({1: {**GREEN, "headRefOid": "h1"}}), CONFLICTS, ci=_ci(fixer))
    assert ran == ["conflict"] and rep.todo == [_url(1)]
    later = NOW + timedelta(hours=1)  # past the cached view of the PR
    assert _scan(out, Forge({1: {**GREEN, "headRefOid": "h2"}}), CONFLICTS, ci=_never, spent=_never, now=later).todo == []


def test_a_second_session_is_skipped_when_the_first_leaves_term_cap_below_minimum(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5", 2: "claude-haiku-5-5"})
    agent = standing_agents.get(RED_CI.agent_id)
    # Leave $3.50 on the standing agent's term cap: enough for the first $3 session, not a second ($0.50 < $1 min).
    standing_agents.record(RED_CI.agent_id, out, outcome="quiet", note="prior",
                           cost_usd=agent.spend_cap_usd - 3.50, now=NOW - timedelta(hours=1))
    seen: list[tuple[list[str], float]] = []

    def ci_spy(_out, *, urls, budget_left, **_kw):
        seen.append((list(urls), budget_left()))
        return [pack_loop.CiResult(url=urls[0], repo="demo", pack_id="p-1", state="red",
                                   action="fix", model="claude-haiku-5-5", cost_usd=3.0)]

    rep = _scan(out, Forge({1: RED, 2: RED}), ci=ci_spy)
    assert seen == [([_url(1)], 3.0)]
    assert rep.spent == 3.0

