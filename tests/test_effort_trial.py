"""The fix loop's thinking trial (auditor/effort_trial.py): who gets the lower effort, what is sent, what is counted."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from auditor import comparison_report, effort_report, effort_trial, fix_loop, pack_loop
from auditor.model_registry import EffortTrial

HELIUM = "gemini/gemini-helium"
AGENT = "fix-loop:gemini-helium"
TRIAL = EffortTrial("s", "low", 50, ("gemini-helium",))


def _on(arm: str, trial: EffortTrial = TRIAL) -> str:
    """A pack id dealt to side *arm*."""
    return next(p for p in (f"pack-r-{i}" for i in range(200)) if effort_trial.deal(HELIUM, p, trial) == arm)


@pytest.fixture
def trial(monkeypatch):
    import dataclasses

    monkeypatch.setattr(effort_trial, "REGISTRY", dataclasses.replace(effort_trial.REGISTRY, fix_loop_effort=TRIAL))


def test_the_deal_is_the_salt_and_the_pack_id_alone():
    ids = [f"pack-r-{i}" for i in range(1000)]
    got = [effort_trial.deal(HELIUM, p, TRIAL) for p in ids]
    want = ["low" if int(hashlib.sha256(f"s:{p}".encode()).hexdigest(), 16) % 10000 / 100 < 50 else "default"
            for p in ids]
    assert got == want and 430 < got.count("low") < 570
    for other in ("gemini/gemini-3.5-flash-lite", "xai/grok-4.7", "claude-opus-5-6", "openrouter/google/gemini-helium"):
        assert effort_trial.deal(other, ids[0], TRIAL) == ""


@pytest.mark.parametrize("effort", ["low", ""])
def test_the_effort_reaches_every_turn_and_the_default_side_sends_none(monkeypatch, tmp_path, effort):
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    bodies = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "x"}}], "usage": {"prompt_tokens": 9, "completion_tokens": 1}}

    chat = fix_loop.Chat(model=HELIUM, agent=AGENT, session="s", budget_usd=5, lane="pack_loop", note="n",
                         effort=effort, messages=[{"role": "user", "content": "x"}],
                         post=lambda url, *, json, headers, timeout: bodies.append(json) or Resp())
    chat.turn([])
    chat.turn([])
    assert [b.get("reasoning_effort", "") for b in bodies] == [effort, effort]
    assert effort or all("reasoning_effort" not in b for b in bodies)


@pytest.mark.parametrize("arm", ["low", "default"])
def test_a_ci_fix_runs_at_its_packs_effort_and_a_review_at_the_default(monkeypatch, tmp_path, trial, arm):
    pid, sent = _on(arm), {}

    def ran(kind):
        return lambda **kw: sent.setdefault(kind, kw) and {"result": "RESULT: blocked", "total_cost_usd": 0.1}

    class Api:
        base = "http://x"

        def handoff(self, _repo, pack):
            return {"ids": [pack], "prompt": "do it"}

    for name in ("run_pack", "run_ci_fix", "run_review"):
        monkeypatch.setattr(fix_loop, name, ran(name))
    monkeypatch.setattr(pack_loop, "make_worktree", lambda _c, p: (tmp_path / p, "fix/x"))
    monkeypatch.setattr(pack_loop, "branch_worktree", lambda *_a, **_k: tmp_path)
    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a: "")
    monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
    pick = pack_loop.Pick(id=pid, repo="r", severity="MEDIUM", score=1.0, status="open", checkout=str(tmp_path),
                          title="Off by one")
    o = pack_loop.work_one(pick, api=Api(), output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7,
                           model=HELIUM)
    assert o.effort_arm == arm and o.effort == sent["run_pack"]["effort"] == effort_trial.sent(arm)
    for state, kind in (("conflict", "run_ci_fix"), ("review", "run_review")):
        r = pack_loop.fix_pr(pack_loop.CiResult(url="u", pack_id=pid, repo="r", state=state),
                             {"branch": "fix/x", "checkout": str(tmp_path), "fixes": 1, "reviews": 1},
                             {"headRefName": "fix/x"}, binary="claude", budget_usd=1, model=HELIUM, max_fixes=3)
        assert kind in sent, r.error
        assert (r.effort_arm, r.effort) == ((arm, effort_trial.sent(arm)) if state == "conflict" else ("", ""))
    assert sent["run_ci_fix"]["effort"] == effort_trial.sent(arm) and "effort" not in sent["run_review"]


def _row(pid: str, arm: str, **kw) -> dict:
    return {"pick": {"id": pid}, "model": HELIUM, "agent": AGENT, "effort_arm": arm, "cost_usd": 0.2,
            "started_at": "2026-12-25T01:00:00+00:00", "tokens": {"out": 100}, "tier": "MEDIUM", **kw}


def test_the_report_counts_only_the_trials_own_sessions_and_credited_resolves(monkeypatch, trial, tmp_path: Path):
    sessions = [_row("a", "low"), _row("a", "low", cost_usd=0.1), _row("b", "default"), _row("c", "low"),
                _row("old", ""), _row("forced", "low", tier="forced"), _row("refused", "low", cost_usd=0.0)]
    ci = [{"pack_id": "a", "model": HELIUM, "effort_arm": "low", "cost_usd": 0.3, "tokens": {"out": 50}},
          {"pack_id": "a", "model": HELIUM, "effort_arm": "", "cost_usd": 9.0}]  # its review: at the default
    late, early = "2026-12-25T02:00:00+00:00", "2026-12-24T02:00:00+00:00"
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: (sessions, ci, []))
    monkeypatch.setattr(comparison_report, "load_credits", lambda _o: {
        "a": [(late, AGENT)], "b": [(late, "claude-code:claude-opus-5.6")], "c": [(early, AGENT)]})
    rep = effort_report.report(tmp_path)
    low, default = (next(r for r in rep["rows"] if r["model"] == "all" and r["effort"] == e) for e in ("low", "default"))
    assert (low["packs"], low["resolved"], low["usd"], low["output_tokens_per_pack"]) == (2, 1, 0.8, 175)
    assert (default["packs"], default["resolved"]) == (1, 0)
    assert not rep["enough"] and rep["rate_gap"] is None and "Not enough data" in effort_report.render(rep)
    many = [_row(f"{arm}{i}", arm) for arm in ("low", "default") for i in range(10)]
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: (many, [], []))
    monkeypatch.setattr(comparison_report, "load_credits", lambda _o: {f"low{i}": [(late, AGENT)] for i in range(5)})
    rep = effort_report.report(tmp_path)
    assert rep["rate_gap"] == 0.5 and "+50 points" in effort_report.render(rep) and json.dumps(rep)
