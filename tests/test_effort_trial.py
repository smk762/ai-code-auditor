"""The fix loop's thinking trial (auditor/effort_trial.py): who gets the lower effort, what is sent, what is counted."""
from __future__ import annotations

import dataclasses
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


def _followed(out: Path, line: dict, saved: dict | None = None) -> dict:
    """The entry the CI pass hands a red PR's fixer, given the run-log *line* that opened it and what was *saved*."""
    logs = out / pack_loop.REPORT_DIR
    logs.mkdir()
    (logs / "2026-12-25.jsonl").write_text(json.dumps(line) + "\n")
    if saved:
        (logs / pack_loop.PRS_NAME).write_text(json.dumps({line["pr_url"]: saved}))
    got: list[dict] = []
    red = {"state": "OPEN", "statusCheckRollup": [{"name": "t", "status": "COMPLETED", "conclusion": "FAILURE"}]}
    res = pack_loop.ci_pass(out, binary="c", per_pack_usd=1, budget_left=lambda *_a: 10, view=lambda _u: red,
                      sync=lambda _r: "", fixer=lambda r, p, *_a, **_k: got.append(dict(p)) or r)
    assert got, res
    return got[0]


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "gk")  # without it no session on a Gemini PR starts


@pytest.fixture
def trial(monkeypatch):
    for mod in (effort_trial, effort_report):
        monkeypatch.setattr(mod, "REGISTRY", dataclasses.replace(mod.REGISTRY, fix_loop_effort=TRIAL))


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
    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a, **_k: "")
    monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
    pick = pack_loop.Pick(id=pid, repo="r", severity="MEDIUM", score=1.0, status="open", checkout=str(tmp_path),
                          title="Off by one")
    o = pack_loop.work_one(pick, api=Api(), output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7,
                           model=HELIUM)
    assert o.effort_arm == arm and o.effort == sent["run_pack"]["effort"] == effort_trial.sent(arm)
    # the PR's entry says how its session ran, as the run log has it
    o.pr_url = "u"
    entry = _followed(tmp_path, dataclasses.asdict(o))
    for state, kind in (("conflict", "run_ci_fix"), ("review", "run_review")):
        r = pack_loop.fix_pr(pack_loop.CiResult(url="u", pack_id=pid, repo="r", state=state),
                             {**entry, "checkout": str(tmp_path), "fixes": 1, "reviews": 1},
                             {"headRefName": "fix/x"}, binary="claude", budget_usd=1, model=HELIUM, max_fixes=3)
        assert kind in sent, r.error
        assert (r.effort_arm, r.effort) == ((arm, effort_trial.sent(arm)) if state == "conflict" else ("", ""))
        assert r.effort_salt == ("s" if state == "conflict" else "")
    assert o.effort_salt == "s"
    assert sent["run_ci_fix"]["effort"] == effort_trial.sent(arm) and "effort" not in sent["run_review"]


@pytest.mark.parametrize("entry", [{"source": "registered"}, {}, {"effort_arm": "low", "effort_salt": "s"}])
def test_a_ci_fix_is_at_the_default_when_its_pr_was_dealt_no_effort_or_the_trial_ended(monkeypatch, tmp_path, trial, entry):
    """A registered PR, one opened before the trial, and one the trial dealt ``low`` before its block was removed."""
    if entry.get("effort_arm"):
        monkeypatch.setattr(pack_loop, "REGISTRY", dataclasses.replace(pack_loop.REGISTRY, fix_loop_effort=None))
    sent = {}
    monkeypatch.setattr(fix_loop, "run_ci_fix", lambda **kw: sent.update(kw) or {"result": "RESULT: blocked"})
    monkeypatch.setattr(pack_loop, "branch_worktree", lambda *_a, **_k: tmp_path)
    r = pack_loop.fix_pr(pack_loop.CiResult(url="u", pack_id=_on("low"), repo="r", state="conflict"),
                         {"branch": "fix/x", "checkout": str(tmp_path), **entry},
                         {"headRefName": "fix/x"}, binary="claude", budget_usd=1, model=HELIUM, max_fixes=3)
    assert sent["effort"] == r.effort == r.effort_arm == r.effort_salt == "", r.error


def _row(pid: str, arm: str, **kw) -> dict:
    return {"pick": {"id": pid}, "model": HELIUM, "agent": AGENT, "effort_arm": arm, "effort_salt": "s", "cost_usd": 0.2,
            "started_at": "2026-12-25T01:00:00+00:00", "tokens": {"out": 100}, "tier": "MEDIUM", **kw}


def test_the_report_counts_only_the_trials_own_sessions_and_credited_resolves(monkeypatch, trial, tmp_path: Path):
    sessions = [_row("a", "low"), _row("a", "low", cost_usd=0.1), _row("b", "default"), _row("c", "low"),
                _row("old", ""), _row("forced", "low", tier="forced"), _row("refused", "low", cost_usd=0.0),
                _row("a", "default", effort_salt="earlier")]  # another trial dealt it the other side
    ci = [{"pack_id": "a", "model": HELIUM, "effort_arm": "low", "effort_salt": "s", "cost_usd": 0.3,
           "started_at": "2026-12-25T03:00:00+00:00", "tokens": {"out": 50}},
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
    # a person's forced session on the pack after the trial's: its resolve and its PR's CI fix are not the trial's
    later = "2026-12-25T01:30:00+00:00"
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: (
        [*sessions, _row("a", "low", tier="forced", started_at=later)], ci, []))
    row = next(r for r in effort_report.report(tmp_path)["rows"] if r["model"] == "all" and r["effort"] == "low")
    assert (row["packs"], row["resolved"], row["usd"]) == (2, 0, 0.5)
    many = [_row(f"{arm}{i}", arm) for arm in ("low", "default") for i in range(10)]
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: (many, [], []))
    monkeypatch.setattr(comparison_report, "load_credits", lambda _o: {f"low{i}": [(late, AGENT)] for i in range(5)})
    rep = effort_report.report(tmp_path)
    # once the block is gone, the last trial is still read
    monkeypatch.setattr(effort_report, "REGISTRY", dataclasses.replace(effort_report.REGISTRY, fix_loop_effort=None))
    ended = effort_report.report(tmp_path)
    assert (ended["salt"], ended["running"], ended["rows"]) == ("s", False, rep["rows"])
    assert rep["rate_gap"] == 0.5 and "+50 points" in effort_report.render(rep) and json.dumps(rep)


def test_a_session_no_turn_of_which_was_answered_is_on_no_side(monkeypatch, trial, tmp_path: Path):
    monkeypatch.setattr(comparison_report, "load_credits", lambda _o: {})
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: ([_row("a", "low"), _row("b", "low", unanswered=True)], [], []))
    assert sum(r["packs"] for r in effort_report.report(tmp_path)["rows"] if r["model"] == "all") == 1


def test_the_trials_first_lines_and_prs_which_name_no_salt_are_still_the_first_trials(monkeypatch, tmp_path: Path):
    first = dataclasses.replace(TRIAL, salt="fix-effort-1")
    monkeypatch.setattr(effort_report, "REGISTRY", dataclasses.replace(effort_report.REGISTRY, fix_loop_effort=first))
    row = {**_row("a", "low"), "pr_url": "u"}
    del row["effort_salt"]
    monkeypatch.setattr(comparison_report, "load_runs", lambda _o: ([row, _row("old", "", effort_salt="")], [], []))
    monkeypatch.setattr(comparison_report, "load_credits", lambda _o: {})
    assert sum(r["packs"] for r in effort_report.report(tmp_path)["rows"] if r["model"] == "all") == 1
    entry = _followed(tmp_path, row, saved={"pack_id": "a", "repo": "r", "checkout": str(tmp_path), "model": HELIUM})
    assert (entry["effort_arm"], entry["effort_salt"]) == ("low", "")
