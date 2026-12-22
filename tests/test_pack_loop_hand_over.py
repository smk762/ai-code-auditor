"""The pack loop hands the packs of a model that is out to the others of its tier (auditor/pack_loop.py). Real runs on
fake sessions: only the provider's side of a session, the worktree and the audit API are stood in for."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from itertools import count, islice
from pathlib import Path
from typing import Any

import pytest
import requests

from auditor import (
    comparison_report,
    comparisons,
    fix_loop,
    model_outage,
    pack_loop,
    watchdog,
)
from tests.test_pack_loop import _checkout, _e, _index

GROK, NEON = "xai/grok-4.7", "gemini/gemini-4-neon"
OPUS, SONNET, HAIKU = pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU
OPUS_AGENT = pack_loop.session_agent(OPUS)
PLAIN = "Off-by-one in the page count"
SPLIT = f"""comparisons:
  - name: split-medium
    tier: MEDIUM
    arms:
      - {{agent: "fix-loop:grok-4.7", model: {GROK}, share_pct: 40}}
      - {{agent: "fix-loop:gemini-4-neon", model: {NEON}, share_pct: 30}}
      - {{agent: "{OPUS_AGENT}", model: {OPUS}, share_pct: 20}}
  - name: split-high
    tier: HIGH
    arms:
      - {{agent: "fix-loop:gemini-4-neon", model: {NEON}, share_pct: 50}}
"""
NO_CREDIT = {"is_error": True, "refused": True, "total_cost_usd": 0, "result": "HTTPError: 402",
             "outage": {"reason": "exhausted", "scope": "provider"}}
CLAUDE_NO_CREDIT = {"is_error": True, "api_error_status": 400, "total_cost_usd": 0, "result": "Credit balance is too low"}
UNCLEAR = {"is_error": True, "total_cost_usd": 0.01, "result": "HTTPError: 500",
           "outage": {"reason": "unclear", "scope": "provider"}}


class Night:
    """One output dir, and what each model's sessions answer (*says*: by model or provider; else a finished one)."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.tmp, self.out, self.says, self.ran = tmp_path, tmp_path / "out", {}, []
        import auditor.agent_pack as ap

        def answer(model: str, pack: str) -> dict[str, Any]:
            self.ran.append((pack, model))
            said = self.says.get(model) or self.says.get(pack_loop.provider_of(model))
            return dict(said or {"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: blocked"})

        monkeypatch.setattr(pack_loop, "checkouts", lambda: _checkout(tmp_path))
        monkeypatch.setattr(pack_loop, "make_worktree", lambda _c, pid: (tmp_path / pid, "fix/pack-loop-x"))
        monkeypatch.setattr(pack_loop, "session_metrics", lambda _p: ({}, []))
        monkeypatch.setattr(pack_loop, "pr_for", lambda _w, _b: "")
        monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
        monkeypatch.setattr(pack_loop, "premint", lambda _a: None)
        monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "open"})
        monkeypatch.setattr(pack_loop, "run_session", lambda _b, _p, cwd, *, model, **_k: answer(model, Path(cwd).name))
        monkeypatch.setattr(fix_loop, "run_pack", lambda *, model, pack_id, **_k: answer(model, pack_id))

    def run(self, entries: list[dict[str, Any]] | None = None, **kw: Any) -> pack_loop.Report:
        """One run over *entries* (else the last run's), which are in work order as given within a severity band."""
        if entries is not None:
            _index(self.out, [{**e, "score": 1 - i / 1000} for i, e in enumerate(entries)])

        class Api:
            base = "http://x"

            def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
                return {"ids": [pid], "prompt": "do it"}

        args: dict[str, Any] = {
            "limit": None, "budget_usd": 100, "per_pack_usd": 3, "provider_budgets": {"xai": 50, "gemini": 50},
            "ci": lambda *_a, **_k: [], "holds": lambda *_a: "", "sync": lambda _r: "", "recover_map": {},
            "month_left": lambda: 100.0, "outside_month": lambda _m: 100.0} | kw
        self.ran = []
        return pack_loop.run(self.out, api=Api(), binary="claude", **args)

    def lines(self) -> dict[str, dict[str, Any]]:
        rows = [json.loads(x) for f in sorted((self.out / "pack_loop").glob("2*.jsonl")) for x in f.read_text().splitlines()]
        return {r["pick"]["id"]: r for r in rows}

    def skipped(self) -> dict[tuple[str, str], int]:
        got: Counter[tuple[str, str]] = Counter()
        for f in (self.out / "pack_loop").glob("skips-*.jsonl"):
            for line in f.read_text().splitlines():
                for g in json.loads(line)["skips"]:
                    got[(g["model"], g["reason"])] += g["n"]
        return dict(got)


@pytest.fixture
def night(tmp_path, monkeypatch, set_limits, set_comparisons, outside_models_allowed) -> Night:
    monkeypatch.setenv("XAI_API_KEY", "xk")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.delenv(pack_loop.BILLING_VAR, raising=False)
    set_limits({"spend.pack_loop_night_usd.xai": 50, "spend.pack_loop_night_usd.gemini": 50})
    set_comparisons(SPLIT)
    return Night(tmp_path, monkeypatch)


def _pick(pid: str, severity: str = "MEDIUM", **kw: Any) -> pack_loop.Pick:
    return pack_loop.Pick(pid, "r", severity, 0.5, "open", "/x/r", title=PLAIN, **kw)


def _dealt(model: str, n: int, severity: str = "MEDIUM", prefix: str = "p") -> list[str]:
    """The first *n* ids of *severity* whose own model is *model*."""
    ids = (f"{prefix}{i}" for i in count())
    return list(islice((pid for pid in ids if pack_loop.route(_pick(pid, severity)).model == model), n))


def _packs(ids: list[str], severity: str = "MEDIUM", **kw: Any) -> list[dict[str, Any]]:
    return [_e(pid, severity=severity, title=PLAIN, file_path=f"/host/r/pkg/{pid}.py", **kw) for pid in ids]


# ── who takes a pack ─────────────────────────────────────────────────────────

def test_the_first_refusal_for_credit_hands_the_rest_over_and_the_refused_pack_waits(night):
    ids = _dealt(GROK, 12)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids))
    refused = ids[0]
    assert [p for p, m in night.ran if m == GROK] == [refused]  # one refusal says it all
    assert {p for p, m in night.ran if m != GROK} == set(ids) - {refused}  # a session started on it: it waits
    assert {m for _p, m in night.ran} == {GROK, NEON, OPUS, SONNET}  # the tier's other arms and its own model
    assert "credit is spent" in rep.stopped


def test_who_takes_a_pack_is_its_hash_by_the_others_relative_shares(night):
    left = {NEON, OPUS, SONNET}  # 30, 20 and what no comparison deals, 10
    got = {f"p{i}": pack_loop.next_model(_pick(f"p{i}"), "MEDIUM", left.__contains__)[0] for i in range(1500)}
    share = {m: n / 1500 for m, n in Counter(got.values()).items()}
    assert share == pytest.approx({NEON: 3 / 6, OPUS: 2 / 6, SONNET: 1 / 6}, abs=0.05)
    # nothing about the pack but its id: not its score, its file, its title or its status
    other = pack_loop.Pick("p1", "elsewhere", "MEDIUM", 9.0, "unverified", "/y", title="Other", file_path="z.py")
    assert pack_loop.next_model(other, "MEDIUM", left.__contains__)[0] == got["p1"]
    # and independent of the deal that gave it its own model
    mine = Counter(got[p] for p in got if pack_loop.route(_pick(p)).model == GROK)
    assert mine[NEON] / mine.total() == pytest.approx(0.5, abs=0.08)


def test_the_tiers_shares_leave_out_what_isnt_running_and_a_fixed_sample(set_comparisons):
    set_comparisons(f"""comparisons:
  - {{name: later, tier: MEDIUM, start: 2099-01-01, arms: [{{agent: "{OPUS_AGENT}", model: {OPUS}, share_pct: 90}}]}}
  - name: first
    tier: MEDIUM
    arms:
      - {{agent: "fix-loop:grok-4.7", model: {GROK}, share_pct: 20}}
      - {{agent: "fix-loop:gemini-4-neon", model: {NEON}, share_pct: 30, stop: 2026-01-01}}
  - name: second
    tier: MEDIUM
    arms:
      - {{agent: "{OPUS_AGENT}", model: {OPUS}, share_pct: 50}}
""")
    mix = comparisons.tier_mix("MEDIUM", SONNET)
    assert {a.model: a.share_pct for a in mix.arms} == {GROK: 20, OPUS: 40, SONNET: 40}
    trial = [replace(c, sample="fixed.json") for c in comparisons.for_tier("MEDIUM")]
    assert comparisons.tier_mix("MEDIUM", SONNET, comparisons=trial).models == (SONNET,)  # they share the sample only
    checked_in = comparisons.load(Path(__file__).resolve().parents[1] / "config" / "comparisons.yaml")
    for tier, model in pack_loop.TIER_MODEL.items():
        mix = comparisons.tier_mix(tier, model, comparisons=checked_in)
        assert sum(a.share_pct for a in mix.arms) == pytest.approx(100), tier


def test_every_model_does_its_own_packs_first_and_urgent_ones_come_before_the_rest(night):
    """A hand-over takes what the others have to spare: never the session of a pack that is theirs."""
    mine, grok = _dealt(NEON, 3), _dealt(GROK, 30)
    high = _dealt(NEON, 2, "HIGH", "h")
    night.says["xai"] = NO_CREDIT
    night.run(_packs(grok) + _packs(mine), per_severity={"anthropic": 0, "xai": 20, "gemini": 5})
    assert [p for p, m in night.ran if m == NEON][:3] == mine  # though every Grok pack came before them
    assert len([p for p, m in night.ran if m == NEON]) == 5  # then two of Grok's, up to its cap
    # Gemini's HIGH packs go to Claude after Claude's own HIGH one, before its MEDIUM ones
    night.says = {"gemini": NO_CREDIT}
    own_high, own = _dealt(OPUS, 1, "HIGH", "h"), _dealt(SONNET, 2)
    night.run(_packs(high, "HIGH") + _packs(own_high, "HIGH") + _packs(own))
    assert night.ran == [(high[0], NEON), (own_high[0], OPUS), (high[1], OPUS), (own[0], SONNET), (own[1], SONNET)]


def test_critical_and_security_packs_wait_for_claude(night):
    night.says["anthropic"] = CLAUDE_NO_CREDIT
    plain = _dealt(OPUS, 3)
    rep = night.run([_e("crit0", severity="CRITICAL"), _e("crit1", severity="CRITICAL"),
                     _e("sec", title="Token check skipped"), _e("path", file_path="/host/r/pkg/auth/x.py"),
                     *_packs(plain)])
    assert night.ran[0] == ("crit0", OPUS)
    assert {p for p, _m in night.ran[1:]} == set(plain)  # the plain ones move, and no other
    assert all(pack_loop.is_outside(m) for _p, m in night.ran[1:])
    assert not {"crit1", "sec", "path"} & {o.pick.id for o in rep.outcomes}


def test_a_repo_that_hasnt_opted_in_is_never_handed_outside(night, monkeypatch):
    from auditor import model_scope

    monkeypatch.setattr(model_scope, "opted_in", lambda repo, **_k: False)
    ids = [f"p{i}" for i in range(12)]
    night.says["anthropic"] = CLAUDE_NO_CREDIT
    night.run(_packs(ids))
    assert len(night.ran) == 1  # Claude's refusal; nobody else may see the repo


def test_a_taker_stays_inside_its_own_budgets_and_with_nobody_left_the_pack_waits(night):
    ids = _dealt(GROK, 14)
    night.says["xai"] = NO_CREDIT
    # Gemini has $0.45: two $0.10 sessions, then less than a session needs. Claude: $3.15, so two $3-capped ones
    rep = night.run(_packs(ids), budget_usd=3.15, provider_budgets={"xai": 50, "gemini": 0.45})
    spent = Counter(pack_loop.provider_of(m) for _p, m in night.ran)
    assert spent == {"xai": 1, "gemini": 3, "anthropic": 2}
    assert len(rep.outcomes) == 6 and night.skipped()[(GROK, "no_credit")] == 14 - 6
    # its per-severity cap, and the month's money, bind a taker too
    night.run(per_severity={"anthropic": 1, "xai": 20, "gemini": 2}, outside_month=lambda _m: 100.0)
    assert Counter(pack_loop.provider_of(m) for _p, m in night.ran) == {"xai": 1, "gemini": 2, "anthropic": 1}
    night.run(month_left=lambda: 1.0, outside_month=lambda m: 0.1 if m == NEON else 100.0)
    assert [m for _p, m in night.ran] == [GROK]


# ── what counts as out ───────────────────────────────────────────────────────

def test_a_used_up_night_or_month_budget_hands_over_without_a_session(night):
    ids = _dealt(GROK, 8)
    night.run(_packs(ids), provider_budgets={"xai": 0.3, "gemini": 50})
    assert Counter(m == GROK for _p, m in night.ran) == {True: 1, False: 7}  # $0.10 of $0.30, then no room for $0.25
    ids = _dealt(GROK, 8, prefix="q")
    night.run(_packs(ids), outside_month=lambda m: 0.1 if m == GROK else 100.0)
    assert GROK not in {m for _p, m in night.ran} and len(night.ran) == 8


def test_a_session_the_ledger_refused_to_start_hands_its_pack_over(night):
    ids = _dealt(OPUS, 3)

    def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, **kw: Any) -> pack_loop.Outcome:
        if handed is None:
            raise pack_loop.NotStarted("month_budget", "the cap doesn't fit")
        return pack_loop.work_one(pick, handed=handed, **kw)

    night.run(_packs(ids), worker=worker)
    assert {p for p, _m in night.ran} == set(ids) and all(pack_loop.is_outside(m) for _p, m in night.ran)


def test_three_provider_errors_in_a_row_are_an_outage_and_three_other_misses_are_not(night):
    ids = _dealt(GROK, 8)
    night.says["xai"] = UNCLEAR
    night.run(_packs(ids))
    assert [p for p, m in night.ran if m == GROK] == ids[:3]  # sessions that started and failed stay Grok's
    assert {p for p, m in night.ran if m != GROK} == set(ids[3:])
    night.says["xai"] = {"is_error": True, "total_cost_usd": 0.2, "result": "session ended on turns"}
    ids = _dealt(GROK, 8, prefix="q")
    night.run(_packs(ids))
    assert night.ran == [(p, GROK) for p in ids[:3]]  # the packs' fault or ours: the rest wait


def test_one_model_that_answers_nothing_is_out_alone(night, set_comparisons):
    flash = "gemini/gemini-3.8-flash"
    set_comparisons(SPLIT.replace('"fix-loop:grok-4.7", model: ' + GROK, f'"fix-loop:gemini-3.8-flash", model: {flash}'))
    ids, neon = _dealt(flash, 4), _dealt(NEON, 2)
    night.says[flash] = {"is_error": True, "total_cost_usd": 0, "result": "404",
                         "outage": {"reason": "offline", "scope": "model"}}
    night.run(_packs(ids) + _packs(neon))
    assert [p for p, m in night.ran if m == flash] == ids[:1]
    assert {(p, NEON) for p in neon} <= set(night.ran) and len(night.ran) == 6


def test_a_plans_refusal_hands_nothing_over_and_no_plan_pack_goes_to_claude_after_it(night, monkeypatch):
    monkeypatch.setenv(pack_loop.BILLING_VAR, "plan")
    ids = _dealt(OPUS, 4)
    night.says["anthropic"] = {"is_error": True, "result": "You've hit your usage limit", "total_cost_usd": 0}
    rep = night.run(_packs(ids))
    assert night.ran == [(ids[0], OPUS)] and rep.outcomes[0].limited  # they wait for the plan, at no cost
    assert night.skipped() == {(OPUS, "plan_limited"): 3}
    # a dead login is the plan's too: after three misses the packs wait, and none goes to a paid model
    night.says["anthropic"] = {"is_error": True, "api_error_status": 401, "result": "bad login", "total_cost_usd": 0}
    night.run()
    assert night.ran == [(p, OPUS) for p in ids[:3]]
    # and Grok's packs don't go to a plan that refused tonight
    night.says = {"xai": NO_CREDIT, "anthropic": {"is_error": True, "result": "usage limit", "total_cost_usd": 0}}
    grok = _dealt(GROK, 10, prefix="g")
    night.run(_packs(ids[:1]) + _packs(grok))
    assert Counter(m for _p, m in night.ran) == {OPUS: 1, GROK: 1, NEON: 9}


def test_a_plan_session_the_box_rules_out_hands_nothing_over_and_a_taker_ruled_out_so_is_passed(night, monkeypatch):
    """Plan billing can't run boxed (#1143): Claude's own packs wait, and Grok's go to a model that can start."""
    monkeypatch.setenv(pack_loop.BILLING_VAR, "plan")
    monkeypatch.setattr(pack_loop.agent_box, "wanted", lambda *_a, **_k: True)
    monkeypatch.setattr(pack_loop.agent_box, "sweep", lambda *_a, **_k: [])
    night.run(_packs(_dealt(OPUS, 3)))
    assert night.ran == [] and set(night.skipped()) == {(OPUS, "plan_unboxed")}
    night.says["xai"] = NO_CREDIT
    night.run(_packs(_dealt(GROK, 10, prefix="g")))
    assert Counter(m for _p, m in night.ran) == {GROK: 1, NEON: 9}


@pytest.mark.parametrize(("res", "billing", "want"), [
    (CLAUDE_NO_CREDIT, "api", ("exhausted", "provider")),
    ({"is_error": True, "result": "Credit balance is too low"}, "api", ("exhausted", "provider")),
    ({"is_error": True, "api_error_status": 401, "result": "bad key"}, "api", ("offline", "provider")),
    ({"is_error": True, "api_error_status": 529, "result": "overloaded"}, "api", ("offline", "model")),
    ({"is_error": True, "api_error_status": 500, "result": "server error"}, "api", ("unclear", "provider")),
    ({"is_error": True, "api_error_status": 400, "result": "prompt too long"}, "api", None),
    ({"is_error": True, "result": "push failed"}, "api", None),
    ({"is_error": False, "api_error_status": 429, "result": "RESULT: resolved"}, "api", None),
    (CLAUDE_NO_CREDIT, "plan", None),
])
def test_what_a_claude_sessions_end_says_of_its_model(res, billing, want):
    assert pack_loop.session_outage(res, billing) == (dict(zip(("reason", "scope"), want, strict=True)) if want else {})


def _http(status: int, text: str = "") -> requests.Response:
    resp = requests.Response()
    resp.status_code, resp.url = status, "https://x"
    resp._content = text.encode()
    return resp


@pytest.mark.parametrize(("status", "text", "want"), [
    (402, "", {"reason": "exhausted", "scope": "provider"}),
    (400, '{"error":"Incorrect API key provided."}', {"reason": "offline", "scope": "provider"}),
    (404, "no such model", {"reason": "offline", "scope": "model"}),
    (400, "bad request", {}),
])
def test_a_fix_loop_session_says_what_ended_it(monkeypatch, status, text, want):
    monkeypatch.setenv("XAI_API_KEY", "xk")
    chat = fix_loop.Chat(model=GROK, agent="fix-loop:grok-4.7", session="s", budget_usd=1, lane="pack_loop", note="n",
                         post=lambda *_a, **_k: _http(status, text), messages=[{"role": "user", "content": "x"}])
    assert fix_loop.converse(chat, [], {}).outcome == "error" and chat.outage == want
    chat.budget_usd = 0.0  # its own cap: nothing about the model
    assert fix_loop.converse(chat, [], {}).outcome == "budget" and chat.outage == {}


def test_our_own_budget_is_a_scope_of_its_own():
    from auditor.spend_ledger import BudgetExceeded

    assert model_outage.of_error(BudgetExceeded("lane")) == {"reason": "exhausted", "scope": "budget"}
    assert model_outage.of_error(requests.ReadTimeout()) == {"reason": "unclear", "scope": "provider"}
    assert model_outage.of_error(ValueError("ours")) == {}


# ── what never moves ─────────────────────────────────────────────────────────

def test_a_pack_somebody_worked_is_never_handed_over(night):
    """Tonight or before: a hand-over takes only packs nobody has started on, so each moves once at most."""
    ids = _dealt(SONNET, 6)
    night.run(_packs(ids[:3]))  # Sonnet works three, none resolved
    night.says["anthropic"] = CLAUDE_NO_CREDIT
    night.run(_packs(ids))
    assert night.ran[0] == (ids[0], SONNET) and {p for p, _m in night.ran[1:]} == set(ids[3:])
    night.run()  # the next night, Claude still out: the three handed over yesterday have had their session
    assert night.ran == [(ids[0], SONNET)]


def test_a_fixed_samples_packs_wait_for_their_arm(night, tmp_path, set_comparisons):
    trial = comparisons.parse({"comparisons": [{"name": "fixed", "tier": "MEDIUM", "arms": [
        {"agent": "fix-loop:grok-4.7", "model": GROK}, {"agent": "fix-loop:gemini-4-neon", "model": NEON}]}]})[0]
    grok = [p for p in (f"s{i}" for i in range(40)) if comparisons.deal(trial, p).model == GROK][:5]
    sample = tmp_path / "fixed.json"
    sample.write_text(json.dumps({"comparison": "fixed", "arms": {"fix-loop:grok-4.7": grok}}))
    set_comparisons(SPLIT.replace("comparisons:\n", f"""comparisons:
  - name: fixed
    tier: MEDIUM
    sample: {sample}
    arms:
      - {{agent: "fix-loop:grok-4.7", model: {GROK}}}
      - {{agent: "fix-loop:gemini-4-neon", model: {NEON}}}
"""))
    night.says["xai"] = NO_CREDIT
    night.run(_packs(grok))
    assert night.ran == [(grok[0], GROK)] and night.skipped() == {(GROK, "no_credit"): 4}


def test_a_forced_run_hands_nothing_over(night):
    night.says["xai"] = NO_CREDIT
    night.run(_packs(["a", "b"]), model=GROK)
    assert night.ran == [("a", GROK)]


# ── the records ──────────────────────────────────────────────────────────────

def test_a_handed_over_session_keeps_its_first_model_and_counts_for_no_arm(night):
    ids = _dealt(GROK, 7)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids))
    line = night.lines()[ids[1]]
    assert line["comparison"] == "" and line["tier"] == "handed" and line["model"] != GROK
    assert line["agent"] == pack_loop.session_agent(line["model"])
    h = line["handed"]
    assert (h["from"], h["comparison"], h["code"], h["reason"]) == (GROK, "split-medium", "no_credit", "exhausted")
    assert h["among"] == [NEON, OPUS, SONNET] and line["deal"]["steps"][-1]["model"] == GROK
    assert f"handed over from {GROK}" in pack_loop.render(rep)

    def arms() -> dict[str, dict[str, Any]]:
        built = comparison_report.build(night.out, trust={}, labels={})
        assert "handed over, not counted: 6 packs" in comparison_report.render(built)
        return {a["model"]: a for c in built["comparisons"] if c["name"] == "split-medium" for a in c["arms"]}

    got = arms()
    assert {m: a["attempted"] for m, a in got.items()} == {GROK: 1, NEON: 0, OPUS: 0}  # the refused one alone
    assert (got[GROK]["handed_over"]["packs"], got[GROK]["handed_over"]["reasons"]) == (6, {"exhausted": 6})
    assert sum(got[GROK]["handed_over"]["to"].values()) == 6 and got[NEON]["handed_over"]["packs"] == 0

    night.says = {}
    night.run()  # Grok is back and works its own again: what another model had first says nothing about it
    assert {m for _p, m in night.ran} == {GROK, SONNET}  # Sonnet: a pack Neon had, since the fix loop tries one once
    assert arms()[GROK]["attempted"] == 1
    again = [x for x in night.lines().values() if x["model"] == GROK and x["pick"]["id"] != ids[0]]
    assert again and all(x["comparison"] == "" and "not counted" in x["route_why"] for x in again)


def test_a_pr_from_a_handed_over_pack_is_followed_as_the_model_that_opened_it(night, monkeypatch):
    ids = _dealt(GROK, 3)
    night.says["xai"] = NO_CREDIT
    monkeypatch.setattr(pack_loop, "pr_for", lambda wt, _b: "" if Path(wt).name == ids[0] else f"https://x/{Path(wt).name}")
    night.run(_packs(ids), provider_budgets={"xai": 50, "gemini": 50}, budget_usd=0)
    assert night.ran[1:] == [(p, NEON) for p in ids[1:]]
    fixed: list[str] = []

    def fix(r: pack_loop.CiResult, _p: Any, _v: Any, *, model: str, **_k: Any) -> pack_loop.CiResult:
        fixed.append(model)
        return r

    view = {"state": "OPEN", "mergeable": "CONFLICTING", "statusCheckRollup": [], "headRefName": "fix/x", "labels": []}
    pack_loop.ci_pass(night.out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: view,
                      fixer=fix, sync=lambda _r: "")
    assert fixed == [NEON, NEON]


def test_sessions_side_by_side_hand_over_inside_every_cap(night):
    ids = _dealt(GROK, 20) + _dealt(NEON, 4)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids), parallel=3, per_provider=2, per_severity={"anthropic": 5, "xai": 20, "gemini": 6},
                    worker=pack_loop.work_one)
    got = Counter(pack_loop.provider_of(m) for _p, m in night.ran)
    assert got["xai"] <= 2 and (got["gemini"], got["anthropic"]) == (6, 5)
    assert len({o.pick.id for o in rep.outcomes}) == len(rep.outcomes)  # nobody works a pack twice


def test_one_refusal_that_ended_a_night_is_an_alert(tmp_path):
    """The loop stops at the first, so the watchdog can't wait for a second."""
    d = tmp_path / "pack_loop"
    d.mkdir()
    now = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    row = {"started_at": "2026-12-22T05:00:00+00:00", "model": GROK, "refused": True, "cost_usd": 0, "error": "402"}
    (d / "2026-12-22.jsonl").write_text(json.dumps(row) + "\n")
    assert [c.status for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if c.name == "refusals:xai"] == []
    (d / "2026-12-22.jsonl").write_text(json.dumps({**row, "outage": NO_CREDIT["outage"]}) + "\n")
    assert [c.status for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if c.name == "refusals:xai"] == ["fail"]
