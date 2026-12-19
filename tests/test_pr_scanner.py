"""The PR scanner (auditor/pr_scanner.py): a session, as its author, for each blocked agent PR, under its own day cap.

A leased PR gets no second session, a person's PR is never read or worked, a pass with nothing to do starts nothing
and spends nothing, and the cap refuses a session that won't fit."""
from __future__ import annotations

import functools
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import opened_prs, pack_loop, pr_fixes, pr_lease, pr_scanner, standing_agents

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


def _scan(out: Path, forge: Forge, **kw) -> pr_scanner.Pass:
    kw = {"spent": lambda _now: 0.0, "month": lambda: 100.0, "preflight": lambda _b: "ok", "now": NOW, **kw}
    return pr_scanner.scan(out, binary="claude", day_usd=10, per_session_usd=3, view=forge, **kw)


def _ci(fixer):
    return functools.partial(pack_loop.ci_pass, fixer=fixer, sync=lambda _repo: "")


def test_a_pass_with_nothing_to_do_starts_no_session_and_spends_nothing(out: Path) -> None:
    _follow(out, {7: "claude-opus-5-5"})  # green
    forge = Forge({7: GREEN})
    rep = _scan(out, forge, ci=_never, spent=_never, month=_never, preflight=_never)
    assert rep.todo == [] and rep.ci == [] and rep.spent == 0 and not rep.stopped
    assert forge.asked == [_url(7)]  # one read of the forge, nothing else
    status = json.loads((out / "pack_loop" / pr_scanner.STATUS_NAME).read_text())
    assert status["todo"] == [] and status["spent"] == 0
    # recorded as its standing agent's quiet run, so the watchdog sees the timer is alive; the next quiet pass isn't
    agent = standing_agents.get(pr_scanner.AGENT_ID)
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
    pr_lease.claim(out, _url(2), HAIKU, now=NOW)  # an interactive Haiku session holds 2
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
        standing_agents.record(pr_scanner.AGENT_ID, out, outcome="failed", note="boom", now=NOW)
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


def test_a_fix_loop_prs_review_goes_to_a_person_not_left_waiting(out: Path, monkeypatch) -> None:
    """No interactive agent is a fix-loop agent, so a review no unattended harness runs is labelled needs-human by
    the CI pass the scanner hands it to, with no session; never given to another model."""
    _follow(out, {1: "xai/grok-4.7"})
    review = {"state": "OPEN", "headRefName": "fix/pack-loop-1", "statusCheckRollup": [
        {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}]}
    labelled: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why: labelled.append(url))
    rep = _scan(out, Forge({1: review}), ci=_ci(_never))
    assert labelled == [_url(1)] and [r.action for r in rep.ci] == ["needs_human"] and rep.spent == 0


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
    assert ran == [_url(2), _url(3)] and pr_scanner.MAX_SESSIONS == 2
    assert set(rep.later) == {_url(1), _url(4)} and "later " + _url(4) in pr_scanner.render(rep)
    prs = json.loads(prs_file.read_text())
    assert [prs[_url(n)].get("fixes") for n in (1, 2, 3, 4)] == [0, 1, 1, 0]
    assert all(prs[_url(n)].get("attempt_at") for n in (2, 3))  # the CI pass records when it took the attempt


def test_a_pr_that_needs_no_session_goes_to_a_person_when_the_budget_is_spent(out: Path, monkeypatch) -> None:
    _follow(out, {1: "xai/grok-4.7", 2: "claude-haiku-5-5"})
    review = {"state": "OPEN", "headRefName": "fix/pack-loop-1", "statusCheckRollup": [
        {"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"},
        {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}]}
    labelled: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why: labelled.append(url))
    rep = _scan(out, Forge({1: review, 2: RED}), ci=_ci(_never), spent=lambda _now: 10.0, preflight=_never)
    assert rep.stopped.startswith("budget") and rep.todo == [_url(1)] and labelled == [_url(1)]


def test_expired_does_not_record_and_broken_ledger_or_failing_sessions_count_as_failed(out: Path) -> None:
    _follow(out, {1: "claude-haiku-5-5"})
    agent = standing_agents.get(pr_scanner.AGENT_ID)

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


def test_a_review_of_cursor_groks_pr_stays_its_own_and_is_never_labelled(grok: Path, monkeypatch) -> None:
    review = {"state": "OPEN", "statusCheckRollup": [
        {"__typename": "StatusContext", "context": "pre-merge review", "state": "FAILURE"}]}
    entry = {**_loop_pr(5, "xai/grok-4.7"), "author": CURSOR_GROK, "source": "registered"}
    (grok / "pack_loop" / "prs.json").write_text(json.dumps({_url(5): entry}))
    monkeypatch.setattr(pack_loop, "needs_human", _never)
    rep = _scan(grok, Forge({5: _signed(CURSOR_GROK, review)}), ci=_never)
    assert "review waits for " + CURSOR_GROK in rep.left[_url(5)]
    got = pack_loop.ci_pass(grok, binary="claude", per_pack_usd=3, budget_left=lambda *_: 9.0, fixer=_never,
                            view=Forge({5: review}), sync=lambda _r: "")  # the nightly loop's pass follows it too
    assert [r.action for r in got] == ["left"]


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
