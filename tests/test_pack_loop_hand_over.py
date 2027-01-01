"""The pack loop hands the packs of a model that is down to the others of its tier (auditor/pack_loop.py). Real runs on
fake sessions: only the provider's side of a session, the worktree and the audit API are stood in for."""
from __future__ import annotations

import json
import shutil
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
             "outage": "no_credit"}
CLAUDE_NO_CREDIT = {"is_error": True, "api_error_status": 400, "total_cost_usd": 0, "result": "Credit balance is too low"}
DEAD_KEY = {**NO_CREDIT, "result": "HTTPError: 401", "outage": "key_refused"}
FAILING = {"is_error": True, "total_cost_usd": 0, "result": "HTTPError: 503", "outage": "unavailable"}
SILENT = {**FAILING, "result": "ConnectionError", "outage": "no_answer"}
TOO_FAST = {**NO_CREDIT, "result": "HTTPError: 429", "outage": "rate_limited"}
CAPPED = {**TOO_FAST, "outage": "spending_cap"}
OUR_LEDGER = {**FAILING, "result": "BudgetExceeded", "outage": "our_budget"}
OUT = {"no_credit": "credit is spent", "key_refused": "refused the key"}
CAPS = {"anthropic": 0, "xai": 20, "gemini": 2}


class Night:
    """One output dir, and what each model's sessions answer (*says*: by model or provider; else a finished one)."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        self.tmp, self.out, self.says, self.ran = tmp_path, tmp_path / "out", {}, []
        self.taken: dict[str, list[dict[str, str]]] = {}  # what the hand-off lists as skipped, by the pack it refuses
        import auditor.agent_pack as ap

        def answer(model: str, pack: str) -> dict[str, Any]:
            self.ran.append((pack, model))
            said = self.says[model] if model in self.says else self.says.get(pack_loop.provider_of(model))
            if isinstance(said, list):  # one answer a session, then finished ones
                said = said.pop(0) if said else None
            return dict(said or {"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: blocked"})

        monkeypatch.setattr(pack_loop, "checkouts", lambda: _checkout(tmp_path))
        monkeypatch.setattr(pack_loop, "make_worktree", lambda _c, pid: (tmp_path / pid, "fix/pack-loop-x"))
        monkeypatch.setattr(pack_loop, "session_metrics", lambda _p: ({}, []))
        monkeypatch.setattr(pack_loop, "pr_for", lambda _w, _b, **_k: "")
        monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a: True)
        monkeypatch.setattr(pack_loop, "premint", lambda _a: None)
        monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "open"})
        monkeypatch.setattr(pack_loop, "run_session", lambda _b, _p, cwd, *, model, **_k: answer(model, Path(cwd).name))
        monkeypatch.setattr(fix_loop, "run_pack", lambda *, model, pack_id, **_k: answer(model, pack_id))

    def run(self, entries: list[dict[str, Any]] | None = None, **kw: Any) -> pack_loop.Report:
        """One run over *entries* (else the last run's), which are in work order as given within a severity band."""
        if entries is not None:
            _index(self.out, [{**e, "score": 1 - i / 1000} for i, e in enumerate(entries)])

        taken = self.taken

        class Api:
            base = "http://x"

            def handoff(self, _repo: str, pid: str) -> dict[str, Any]:
                if pid in taken:
                    return {"ids": [], "skipped": taken[pid], "prompt": ""}
                return {"ids": [pid], "prompt": "do it"}

        args: dict[str, Any] = {
            "limit": None, "budget_usd": 100, "per_pack_usd": 3, "provider_budgets": {"xai": 50, "gemini": 50},
            "ci": lambda *_a, **_k: [], "holds": lambda *_a: "", "sync": lambda _r: "", "recover_map": {},
            "month_left": lambda: 100.0} | kw
        self.ran = []
        return pack_loop.run(self.out, api=Api(), binary="claude", **args)

    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(x) for f in sorted((self.out / "pack_loop").glob("2*.jsonl")) for x in f.read_text().splitlines()]

    def lines(self) -> dict[str, dict[str, Any]]:
        return {r["pick"]["id"]: r for r in self.rows()}

    def by(self, provider: str) -> list[str]:
        return [p for p, m in self.ran if pack_loop.provider_of(m) == provider]

    def room(self) -> list[dict[str, Any]]:
        """What the skips log says of the extra room, over every run."""
        return [r for f in sorted((self.out / "pack_loop").glob("skips-*.jsonl")) for x in f.read_text().splitlines()
                for r in json.loads(x).get("room") or []]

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


# ── the work only one provider may do goes first ─────────────────────────────

def _mixed_high() -> tuple[list[dict[str, Any]], list[str], list[str], list[str]]:
    """A HIGH queue with Gemini's packs between Claude's, whose exclusive ones (security) come last."""
    shared, neon = _dealt(OPUS, 4, "HIGH", "h"), _dealt(NEON, 3, "HIGH", "h")
    sec = [f"sec{i}" for i in range(3)]
    entries = [e for pair in zip(_packs(shared, "HIGH"), _packs([*neon, "crit"], "HIGH"), strict=True) for e in pair]
    entries[-1]["severity"] = "CRITICAL"
    return [*entries, *[_e(s, severity="HIGH", title="Token check skipped", file_path=f"/host/r/pkg/{s}.py") for s in sec]], \
        shared, neon, sec


def test_claude_works_what_only_it_may_do_before_what_gemini_could_also_take(night):
    entries, shared, neon, sec = _mixed_high()
    night.run(entries, budget_usd=3.35)  # Claude has the money of four sessions
    assert night.by("anthropic") == ["crit", *sec]  # none left for the shared ones, which others can cover
    assert night.by("gemini") == neon
    shutil.rmtree(night.out / "pack_loop")  # another first night: else Gemini's three are only Claude's now
    night.run(budget_usd=100)
    assert night.by("anthropic") == ["crit", *sec, *shared]  # each part in work order


@pytest.mark.parametrize("pct, shared_places", [
    (0, []), (20, [5, 10, 15, 20]), (25, [4, 8, 12, 16, 20]), (50, [2, 4, 6, 8, 10, 12, 14, 16, 18, 20]),
    (100, [*range(1, 21)]), (None, [])])  # None: a config that doesn't name it
def test_below_high_the_reviewed_share_of_places_goes_to_shared_packs(night, set_limits, pct, shared_places):
    """Counted for MEDIUM and LOW apart, HIGH untouched, and true of every first n places, so of a night that stops early."""
    from auditor import limits

    if pct is not None:
        set_limits({"pack_loop.shared_share_below_high_pct": pct})
    mine = {"HIGH": _dealt(OPUS, 22, "HIGH", "h"), "MEDIUM": _dealt(SONNET, 22)}
    entries = []
    for sev, own in mine.items():
        entries += _packs(own, sev) + [_e(f"{sev}{i}", severity=sev, title="Token check skipped") for i in range(22)]
    picks = night.run(entries, dry_run=True).picks
    order = {sev: [p.id for p in picks if p.severity == sev] for sev in mine}
    assert order["HIGH"] == [*[f"HIGH{i}" for i in range(22)], *mine["HIGH"]]
    first = order["MEDIUM"][:20]
    assert [n for n, pid in enumerate(first, 1) if pid in mine["MEDIUM"]] == shared_places
    # each side in work order, and when one runs out the other has the rest
    for side in (mine["MEDIUM"], [f"MEDIUM{i}" for i in range(22)]):
        assert [pid for pid in order["MEDIUM"] if pid in side] == side
    # no drift, at any whole percent: of the first n places, as many as the percent of n, rounded down
    for share in range(101):
        set_limits({"pack_loop.shared_share_below_high_pct": share})
        got = [p.id in mine["MEDIUM"] for p in pack_loop.exclusive_first([p for p in picks if p.severity == "MEDIUM"])]
        assert all(sum(got[:n]) == n * share // 100 for n in range(1, 23)), share
    for bad in (-1, 101, 12.5):
        set_limits({"pack_loop.shared_share_below_high_pct": bad})
        with pytest.raises(limits.LimitsError):
            limits.shared_share_below_high_pct()


def test_a_night_that_stops_early_has_its_share_of_medium_and_low_apart(night, set_limits, set_comparisons):
    set_comparisons(SPLIT + f"""  - name: split-low
    tier: LOW
    arms:
      - {{agent: "fix-loop:grok-4.7", model: {GROK}, share_pct: 50}}
""")
    set_limits({"pack_loop.shared_share_below_high_pct": 20})
    medium, low, grok = _dealt(SONNET, 6), _dealt(HAIKU, 6, "LOW", "l"), _dealt(GROK, 6)
    # with nothing only Claude may do, its queue is as it was
    assert [p.id for p in night.run([*_packs(medium), *_packs(grok)], dry_run=True).picks] == [*medium, *grok]
    entries = [*_packs(medium), *_packs(low, "LOW"), *_packs(grok)]
    entries += [_e(f"{s}{i}", severity=s, title="Token check skipped") for s in ("MEDIUM", "LOW") for i in range(6)]
    night.run(entries, budget_usd=100, per_severity={"anthropic": 5, "xai": 20, "gemini": 20})
    ran = night.by("anthropic")
    assert [p for p in ran if p in medium or p.startswith("MEDIUM")] == [*[f"MEDIUM{i}" for i in range(4)], medium[0]]
    assert [p for p in ran if p in low or p.startswith("LOW")] == [*[f"LOW{i}" for i in range(4)], low[0]]
    assert night.by("xai") == grok


def test_nothing_but_claudes_own_packs_trades_places(night, monkeypatch):
    """Another provider's packs keep their places in the queue, not only their order: a run that stops early, or a
    limit on its sessions, gives them what it did before. No pack changes model."""
    entries, *_ = _mixed_high()
    entries += _packs([f"p{i}" for i in range(40)]) + [_e("msec", title="Token check skipped")]
    after = night.run(entries, dry_run=True).picks
    monkeypatch.setattr(pack_loop, "exclusive_first", lambda picks: picks)
    before = night.run(dry_run=True).picks
    assert before != after
    who = [[pack_loop.provider_of(pack_loop.route(p).model) for p in picks] for picks in (before, after)]
    assert who[0] == who[1] and set(who[0]) == {"anthropic", "gemini", "xai"}
    assert [p for p, w in zip(before, who[0], strict=True) if w != "anthropic"] == \
        [p for p, w in zip(after, who[1], strict=True) if w != "anthropic"]
    assert sorted(p.id for p in before) == sorted(p.id for p in after)


def test_an_exclusive_low_pack_never_takes_a_medium_packs_place(night, set_comparisons):
    """Below HIGH the work order goes by recency, not severity: an exclusive pack moves only among the places of its own."""
    set_comparisons(SPLIT + f"""  - name: split-low
    tier: LOW
    arms:
      - {{agent: "fix-loop:grok-4.7", model: {GROK}, share_pct: 50}}
""")
    own = _dealt(SONNET, 2)
    low = _dealt(HAIKU, 1, "LOW", "l")
    entries = [*_packs(low, "LOW"), *_packs(own), _e("msec", title="Token check skipped"),
               _e("lsec", severity="LOW", title="Token check skipped")]
    night.run([{**e, "detected_at": f"2026-12-20T00:00:{59 - i}+00:00"} for i, e in enumerate(entries)])
    assert [p for p, _m in night.ran] == ["lsec", "msec", *own, *low]


def test_a_pack_is_exclusive_by_the_rules_for_who_may_work_it(night, monkeypatch):
    from auditor import model_scope

    def alone(pick: pack_loop.Pick) -> bool:
        return pack_loop.exclusive(pick, pack_loop.route(pick))

    [high], [neon], [grok] = _dealt(OPUS, 1, "HIGH", "h"), _dealt(NEON, 1, "HIGH", "h"), _dealt(GROK, 1)
    assert alone(_pick("x", "CRITICAL")) and alone(replace(_pick(high, "HIGH"), title="Token check skipped"))
    assert not alone(_pick(high, "HIGH")) and not alone(_pick(neon, "HIGH")) and not alone(_pick(grok))
    assert alone(_pick(neon, "HIGH", outside_failed=1))  # an outside model failed it: only Claude is left
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert alone(_pick(high, "HIGH")) and not alone(_pick(grok))  # MEDIUM still has Grok
    monkeypatch.setattr(model_scope, "opted_in", lambda _repo, **_kw: False)
    assert alone(_pick(grok))


def test_a_chosen_sample_a_forced_run_and_a_lane_keep_their_order(night):
    entries, shared, _neon, sec = _mixed_high()
    ids = [shared[0], *sec, shared[1]]
    for kw in ({"ids": ids}, {"ids": ids, "order": iter}):
        assert [p.id for p in night.run(entries, dry_run=True, **kw).picks] == ids
    queue = ["crit", *[e["id"] for e in entries if e["id"] != "crit"]]
    for kw in ({"model": OPUS}, {"order": iter}):
        assert [p.id for p in night.run(dry_run=True, **kw).picks] == queue


def test_a_broken_comparisons_config_still_lets_the_first_ci_pass_run(night, monkeypatch, caplog):
    entries, *_ = _mixed_high()
    ci: list[int] = []

    def broken(*_a: Any, **_k: Any) -> Any:
        raise comparisons.ComparisonsError("no such arm")

    monkeypatch.setattr(comparisons, "walk", broken)
    queue = ["crit", *[e["id"] for e in entries if e["id"] != "crit"]]
    assert [p.id for p in night.run(entries, dry_run=True).picks] == queue
    assert "the queue stays in work order" in caplog.text
    with pytest.raises(comparisons.ComparisonsError):  # where it always failed: at the first pack to route
        night.run(ci=lambda *_a, **_k: ci.append(1) or [])
    assert ci == [1]


# ── who takes a pack ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("said", [NO_CREDIT, DEAD_KEY])
def test_the_first_refusal_for_credit_or_key_hands_every_pack_over(night, said):
    ids = _dealt(GROK, 12)
    night.says["xai"] = said
    rep = night.run(_packs(ids))
    assert night.by("xai") == ids[:1]  # one refusal says it all
    assert sorted(p for p, m in night.ran if m != GROK) == sorted(ids)  # that pack too: nothing was done for it
    assert {m for _p, m in night.ran} == {GROK, NEON, OPUS, SONNET}  # the tier's other arms and its own model
    assert OUT[said["outage"]] in rep.stopped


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
    assert night.ran == [(high[0], NEON), (own_high[0], OPUS), (high[0], OPUS), (high[1], OPUS),
                         (own[0], SONNET), (own[1], SONNET)]


def test_the_runs_own_security_packs_go_before_every_handed_over_one(night):
    """Gemini's HIGH packs must not take the money of a MEDIUM or LOW security pack further down the queue."""
    night.says["gemini"] = NO_CREDIT
    high, own = _dealt(NEON, 5, "HIGH", "h"), _dealt(SONNET, 2)
    sec = [_e("sec1", title="Token check skipped"), _e("sec2", title="Token check skipped", severity="LOW")]
    entries = [*_packs(high, "HIGH"), *_packs(own), *sec]
    night.run(entries, budget_usd=3.25)  # Claude has the money of three sessions
    assert night.ran == [(high[0], NEON), ("sec1", OPUS), ("sec2", OPUS), (high[0], OPUS)]
    night.run(budget_usd=100)  # and each is worked once, in its place or ahead of it (high[0] had its session)
    assert Counter(p for p, m in night.ran if m != NEON) == Counter([*high[1:], *own, "sec1", "sec2"])
    night.says = {}
    night.run(budget_usd=100)  # with nobody down: the queue's order, the pack only Claude may do before its shared ones
    assert [p for p, _m in night.ran] == [*high, "sec1", *own, "sec2"]


def test_a_security_pack_that_came_up_in_its_place_gets_no_second_session(night):
    """In an order a person gave, a HIGH security pack can follow a MEDIUM one: it was listed to go ahead of Gemini's
    packs, came up by itself first, and was then worked again ahead of them."""
    night.says["gemini"] = NO_CREDIT
    (high,), (own,) = _dealt(NEON, 1, "HIGH", "h"), _dealt(SONNET, 1)
    sec = [_e("sec1", title="Token check skipped"), _e("sec2", title="Token check skipped", severity="HIGH")]
    night.run([*_packs([high], "HIGH"), *sec, *_packs([own])], ids=[high, "sec1", "sec2", own])
    assert Counter(p for p, m in night.ran if m != NEON) == Counter(["sec1", "sec2", high, own])


def test_a_security_pack_waiting_for_a_file_keeps_its_session(night):
    """Grok holds its file; Claude has money for one session, and must not give it to Gemini's packs meanwhile."""
    high, grok = _dealt(NEON, 2, "HIGH", "h"), _dealt(GROK, 1)
    entries = _packs(high, "HIGH") + _packs(grok) + [_e("sec", title="Token check skipped")]
    entries[2]["file_path"] = entries[3]["file_path"] = "/host/r/pkg/same.py"

    def what(_pid: str, model: str) -> tuple[float, dict[str, Any]]:
        if model == NEON:
            return 0.01, {"outage": "no_credit", "is_error": True}
        return (0.3 if model == GROK else 0.01), {"cost_usd": 0.1 if model == GROK else 1.0}

    # Gemini's packs are looked at once Grok's session runs and the security pack waits for it
    _side_by_side(night, entries, what, budget_usd=3.5)
    assert night.by("anthropic") == ["sec"]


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
    # Gemini has $0.45. The fake charges $0.10 a session, but an outside one starts only while
    # OUTSIDE_MIN_SESSION_USD ($0.25) remains, so three fit (left 0.45, 0.35, 0.25) and $0.15 after
    # the third is under a session — not two, and not the four $0.10 alone would buy. Claude has
    # $3.15, so two $3-capped ones (each spends $0.10; the third's $3 cap would pass $3.15).
    gemini_usd, claude_usd, session_usd, cap_usd = 0.45, 3.15, 0.10, 3.0
    floor = pack_loop.OUTSIDE_MIN_SESSION_USD
    gemini_fits, left = 0, gemini_usd
    while left + 1e-9 >= floor:  # admit() refuses an outside session under this floor
        gemini_fits += 1
        left = round(left - session_usd, 4)
    claude_fits, claude_spent = 0, 0.0
    while claude_spent + cap_usd <= claude_usd + 1e-9:  # a Claude session reserves its whole cap
        claude_fits += 1
        claude_spent = round(claude_spent + session_usd, 4)
    assert floor == 0.25 and session_usd == 0.10
    assert int(gemini_usd // session_usd) == 4  # dollars alone cover four $0.10 sessions
    assert gemini_fits == 3 and round(gemini_usd - 2 * session_usd, 2) >= floor
    assert round(gemini_usd - gemini_fits * session_usd, 2) == 0.15 < floor
    assert claude_fits == 2 and claude_spent + cap_usd > claude_usd
    rep = night.run(_packs(ids), budget_usd=claude_usd, provider_budgets={"xai": 50, "gemini": gemini_usd})
    spent = Counter(pack_loop.provider_of(m) for _p, m in night.ran)
    assert spent == {"xai": 1, "gemini": gemini_fits, "anthropic": claude_fits}
    gemini_paid = [o.cost_usd for o in rep.outcomes if pack_loop.provider_of(o.model) == "gemini"]
    assert gemini_paid == [session_usd] * gemini_fits  # the fake's price, which the floor, not the dollars, caps at 3
    assert len(rep.outcomes) == 6 and night.skipped()[(GROK, "no_credit")] == 14 - 5  # all but what the takers had
    # its per-severity cap, and the month's money, bind a taker too
    night.run(per_severity={"anthropic": 1, "xai": 20, "gemini": 2})
    assert Counter(pack_loop.provider_of(m) for _p, m in night.ran) == {"xai": 1, "gemini": 2, "anthropic": 1}
    night.run(month_left=lambda: 1.0, provider_budgets={"xai": 50})
    assert [m for _p, m in night.ran] == [GROK]


# ── what counts as down ──────────────────────────────────────────────────────

def _as_dev(picks: list[pack_loop.Pick], caps: dict[str, int], budgets: dict[str, float], usd: float) -> list[tuple[str, str]]:
    """Who works what with every provider up, by the rules from before any hand-over: each pick by its own model, in
    order, while its provider has the money and is under its cap for the severity."""
    spent, n, done, ran = Counter[str](), Counter[tuple[str, str]](), set[str](), []
    for pick in picks:
        model = pack_loop.route(pick).model
        p = pack_loop.provider_of(model)
        if p in done or n[(p, pick.severity)] >= caps[p]:
            continue
        left = budgets[p] - spent[p]
        if left < (3 if p == "anthropic" else pack_loop.OUTSIDE_MIN_SESSION_USD) - 1e-9:
            done.add(p)
            continue
        spent[p] += usd
        n[(p, pick.severity)] += 1
        ran.append((pick.id, model))
    return ran


@pytest.mark.parametrize("n", [10, 60, 150])
@pytest.mark.parametrize("claude", [3.35, 5.05, 100])
def test_with_every_provider_up_a_backlog_of_any_size_runs_as_it_did_before(night, n, claude):
    """Claude's night budget used up on an ordinary night must cost nothing more: its packs wait."""
    entries = _packs([f"h{i}" for i in range(n // 5)], "HIGH") + _packs([f"p{i}" for i in range(n)]) \
        + _packs([f"l{i}" for i in range(n // 2)], "LOW") + [_e("sec", title="Token check skipped", severity="LOW")]
    caps, budgets = {"anthropic": 20, "xai": 20, "gemini": 20}, {"anthropic": claude, "xai": 1.0, "gemini": 50}
    rep = night.run(entries, budget_usd=claude, provider_budgets={k: v for k, v in budgets.items() if k != "anthropic"},
                    per_severity=caps, hand_over_room=10)
    assert night.ran == _as_dev(rep.picks, caps, budgets, 0.1)
    assert not any(o.handed or o.ended_night for o in rep.outcomes) and not rep.room


@pytest.mark.parametrize("kw", [
    {"provider_budgets": {"xai": 0.3, "gemini": 50}},  # our night budget
    {"provider_budgets": {"gemini": 50}},  # none for it in this run
    {"per_severity": {**CAPS, "xai": 1}},  # our cap
])
def test_our_own_limits_hand_nothing_over(night, kw):
    rep = night.run(_packs(_dealt(GROK, 12)), **{"per_severity": CAPS, "hand_over_room": 3} | kw)
    assert {m for _p, m in night.ran} <= {GROK} and rep.room == [] == night.room()


def test_our_own_months_budget_hands_nothing_over(night):
    ids = _dealt(OPUS, 5)
    night.run(_packs(ids), month_left=lambda: 1.0)
    assert night.ran == [] and night.skipped() == {(OPUS, "month_budget"): 5}


def test_a_spending_cap_set_at_the_provider_ends_its_night_at_once_and_hands_nothing_over(night):
    """2026-12-27: Google's 429 for the project's monthly cap read as a rate limit, so sessions kept starting."""
    ids = _dealt(GROK, 8)
    night.says["xai"] = CAPPED
    rep = night.run(_packs(ids), per_severity={**CAPS, "gemini": 20}, hand_over_room=3)
    assert night.ran == [(ids[0], GROK)] and not rep.room
    assert night.skipped() == {(GROK, "spending_cap"): 7}
    (row,) = [r for r in night.rows() if r["model"] == GROK]
    assert row["ended_night"] == "spending_cap" and "monthly spending cap" in rep.stopped
    assert pack_loop.refused_outright(row)  # nobody tried the pack: its session is left


@pytest.mark.parametrize("usd", [0, 0.3])
def test_our_ledgers_refusals_are_never_the_providers_failing(night, usd):
    ids = _dealt(GROK, 8)
    night.says["xai"] = {**OUR_LEDGER, "total_cost_usd": usd}
    rep = night.run(_packs(ids), hand_over_room=3, per_severity={**CAPS, "gemini": 20})
    assert night.ran == [(p, GROK) for p in ids[:3]] and not rep.room
    assert night.skipped() == {(GROK, "month_budget"): 5}
    night.says["xai"] = [FAILING, FAILING, OUR_LEDGER]  # one of ours in the row: not the provider's either
    night.run(_packs(_dealt(GROK, 8, prefix="q")))
    assert len(night.ran) == 3


@pytest.mark.parametrize("said", [FAILING, TOO_FAST, SILENT, {**FAILING, "result": "HTTPError: 404", "outage": "unknown_model"},
                                  {**FAILING, "result": "HTTPError: 403", "refused": True, "outage": ""}])
def test_one_refused_session_costs_its_model_nothing_else(night, said):
    """A 503, 429, 404, one request's 403 or a lost connection: the next pack is tried, a CRITICAL one of Claude's too."""
    ids = _dealt(GROK, 5)
    night.says["xai"] = [said]
    night.run(_packs(ids))
    assert night.ran == [(p, GROK) for p in ids]
    night.says = {"anthropic": [{"is_error": True, "api_error_status": 529, "total_cost_usd": 0, "result": "overloaded"}]}
    crit = [f"c{i}" for i in range(4)]
    night.run([_e(c, severity="CRITICAL") for c in crit])
    assert night.ran == [(c, OPUS) for c in crit]


@pytest.mark.parametrize("said", [TOO_FAST, {**TOO_FAST, "total_cost_usd": 0.4}, {**FAILING, "outage": "unknown_model"}])
def test_three_rate_limits_or_unknown_models_end_the_night_and_hand_nothing_over(night, said):
    ids = _dealt(GROK, 8)
    night.says["xai"] = said
    rep = night.run(_packs(ids), per_severity={**CAPS, "gemini": 20}, hand_over_room=3)
    assert night.ran == [(p, GROK) for p in ids[:3]] and not rep.room
    assert night.skipped() == {(GROK, "provider_failing"): 5}


def test_sessions_that_got_no_answer_end_the_night_and_hand_nothing_over(night):
    """Our own network down looks the same from here, whoever is answered before, meanwhile or after."""
    ids, neon = _dealt(GROK, 9), _dealt(NEON, 4)
    kw = {"hand_over_room": 3, "per_severity": {"anthropic": 20, "xai": 20, "gemini": 20}}
    night.says = {"xai": SILENT}
    rep = night.run(_packs([neon[0], ids[0], neon[1], *ids[1:], *neon[2:]]), **kw)
    assert night.by("xai") == ids[:3] and night.by("gemini") == neon and not rep.room
    assert night.skipped() == {(GROK, "provider_failing"): 6} and not any(o.handed for o in rep.outcomes)
    night.says = {"xai": [SILENT] * 3}  # a short drop: it would answer again
    assert not night.run(_packs(_dealt(GROK, 9, prefix="q")), **kw).room and len(night.ran) == 3
    night.says = {"xai": [FAILING, SILENT, FAILING]}  # one in the row is enough to doubt it
    assert not night.run(_packs(_dealt(GROK, 9, prefix="r")), **kw).room and len(night.ran) == 3


def _side_by_side(night: Night, entries: list[dict[str, Any]], what: Any, **kw: Any) -> pack_loop.Report:
    """A run of three sessions at once. *what* says of (pack, model) how long a session takes and how it ends."""
    import threading

    def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, **_k: Any) -> pack_loop.Outcome:
        r = handed or pack_loop.route(pick)
        night.ran.append((pick.id, r.model))
        wait_s, ends = what(pick.id, r.model)
        threading.Event().wait(wait_s)
        return replace(pack_loop.Outcome(pick, "2026-12-22T01:00:00+00:00", model=r.model, handed=r.handed,
                                         comparison=r.comparison, status_after="open"), **ends)

    return night.run(entries, worker=worker, **{"parallel": 3, "per_provider": 2} | kw)


def test_our_network_failing_beside_a_session_that_had_paid_turns_opens_no_room(night):
    """Claude Code ends such a session with a cost, an error and no status."""
    ids, own = _dealt(GROK, 7), _dealt(SONNET, 1)
    rep = _side_by_side(night, _packs(own + ids), lambda pid, m: (
        (0.15, {"cost_usd": 0.4, "is_error": True}) if pid == own[0] else (0.05, {"outage": "no_answer", "is_error": True})),
        per_severity={"anthropic": 20, "xai": 20, "gemini": 20}, hand_over_room=3)
    assert not rep.room and not any(o.handed for o in rep.outcomes)


def test_an_explicit_refusal_that_lands_after_silence_ended_the_night_is_the_reason(night):
    ids = _dealt(GROK, 9)

    def what(pid: str, model: str) -> tuple[float, dict[str, Any]]:
        if model != GROK:
            return 0.01, {"cost_usd": 0.1}
        return (0.4, {"outage": "no_credit", "is_error": True}) if pid == ids[0] else (0.01, {"outage": "no_answer", "is_error": True})

    rep = _side_by_side(night, _packs(ids), what)
    silent = {o.pick.id for o in rep.outcomes if o.outage == "no_answer"}
    assert len(silent) == 3 and "credit is spent" in rep.stopped
    assert {o.pick.id for o in rep.outcomes if o.handed} == set(ids) - silent  # those keep their packs
    assert [o.ended_night for o in rep.outcomes if o.model == GROK] == ["", "", "provider_failing", "no_credit"]


def test_a_model_name_the_provider_doesnt_know_is_logged_as_our_config_error(night, caplog):
    night.says["xai"] = [{**FAILING, "result": "HTTPError: 404", "outage": "unknown_model"}]
    night.run(_packs(_dealt(GROK, 1)))
    assert night.rows()[0]["error"].startswith(f"config error: xai knows no model {GROK}") and "config error" in caplog.text


def test_a_session_the_ledger_refused_to_start_waits_and_a_handed_over_one_goes_on(night):
    ids = _dealt(OPUS, 3)

    def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, **kw: Any) -> pack_loop.Outcome:
        if pack_loop.provider_of((handed or pack_loop.route(pick)).model) == "anthropic":
            raise pack_loop.NotStarted("month_budget", "the cap doesn't fit")
        return pack_loop.work_one(pick, handed=handed, **kw)

    night.run(_packs(ids), worker=worker)
    assert night.ran == [] and night.skipped() == {(OPUS, "month_budget"): 3}
    night.says["xai"] = NO_CREDIT
    grok = _dealt(GROK, 8)
    night.run(_packs(grok), worker=worker)
    assert sorted(night.by("gemini")) == sorted(grok)  # those Claude was to take, too


@pytest.mark.parametrize("usd", [0, 0.01])
def test_three_provider_errors_in_a_row_are_an_outage_and_three_other_misses_are_not(night, usd):
    ids = _dealt(GROK, 8)
    night.says["xai"] = {**FAILING, "total_cost_usd": usd}
    night.run(_packs(ids))
    assert night.by("xai") == ids[:3]  # sessions that started and failed stay Grok's
    assert {p for p, m in night.ran if m != GROK} == set(ids[3:])
    night.says["xai"] = {"is_error": True, "total_cost_usd": 0.2, "result": "session ended on turns"}
    ids = _dealt(GROK, 8, prefix="q")
    night.run(_packs(ids))
    assert night.ran == [(p, GROK) for p in ids[:3]]  # the packs' fault or ours: the rest wait
    night.says["xai"] = [FAILING, FAILING, {"is_error": True, "total_cost_usd": 0.2, "result": "turns"}]
    ids = _dealt(GROK, 8, prefix="r")
    night.run(_packs(ids))
    assert night.ran == [(p, GROK) for p in ids[:3]]


def test_one_model_that_keeps_failing_is_down_alone(night, set_comparisons):
    flash = "gemini/gemini-3.8-flash"
    set_comparisons(SPLIT.replace('"fix-loop:grok-4.7", model: ' + GROK, f'"fix-loop:gemini-3.8-flash", model: {flash}'))
    ids, neon = _dealt(flash, 6), _dealt(NEON, 5)
    night.says[flash] = FAILING
    entries = [e for pair in zip(_packs(ids[:4]), _packs(neon[:4]), strict=True) for e in pair]  # Neon is answered between
    rep = night.run([*entries, *_packs(ids[4:]), *_packs(neon[4:])])
    assert [p for p, m in night.ran if m == flash] == ids[:3]
    assert {(p, NEON) for p in neon} <= set(night.ran) and {p for p, m in night.ran if m != flash} == {*neon, *ids[3:]}
    assert rep.outcomes[4].ended_night == "model_failing"
    assert rep.stopped.startswith("no packs left to try; down meanwhile: ") and rep.stopped.count(flash) == 1
    # four failures, but one of its sessions was answered in between: it isn't down
    ids, neon = _dealt(flash, 6, prefix="q"), _dealt(NEON, 6, prefix="q")
    night.says[flash] = [FAILING, FAILING, {"total_cost_usd": 0.1, "result": "RESULT: blocked"}, FAILING, FAILING]
    night.run([e for pair in zip(_packs(ids), _packs(neon), strict=True) for e in pair])
    assert [p for p, m in night.ran if m == flash] == ids


def test_a_models_spent_answers_are_finished_ones_not_its_providers(night, set_comparisons):
    """A model whose scripted answers ran out answers as a finished one, even where its provider has a say of its own."""
    flash = "gemini/gemini-3.8-flash"
    set_comparisons(SPLIT.replace('"fix-loop:grok-4.7", model: ' + GROK, f'"fix-loop:gemini-3.8-flash", model: {flash}'))
    ids = _dealt(flash, 6)
    night.says = {flash: [{"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: blocked"}], "gemini": NO_CREDIT}
    night.run(_packs(ids))
    assert night.ran == [(p, flash) for p in ids]  # an empty list is spent answers, not its provider's no-credit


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
    assert Counter(m for _p, m in night.ran) == {OPUS: 1, GROK: 1, NEON: 10}


def test_a_plan_session_the_box_rules_out_hands_nothing_over_and_a_taker_ruled_out_so_is_passed(night, monkeypatch):
    """Plan billing can't run boxed (#1143): Claude's own packs wait, and Grok's go to a model that can start."""
    monkeypatch.setenv(pack_loop.BILLING_VAR, "plan")
    monkeypatch.setattr(pack_loop.agent_box, "wanted", lambda *_a, **_k: True)
    monkeypatch.setattr(pack_loop.agent_box, "sweep", lambda *_a, **_k: [])
    night.run(_packs(_dealt(OPUS, 3)))
    assert night.ran == [] and set(night.skipped()) == {(OPUS, "plan_unboxed")}
    night.says["xai"] = NO_CREDIT
    night.run(_packs(_dealt(GROK, 10, prefix="g")))
    assert Counter(m for _p, m in night.ran) == {GROK: 1, NEON: 10}


def test_a_pack_the_plan_would_pay_for_never_becomes_a_paid_session(night, monkeypatch):
    """Even with Claude's API credit gone: some of its sessions are the plan's, by the billing split."""
    ids = _dealt(OPUS, 6)
    plan = set(ids[2:4])
    monkeypatch.setattr(pack_loop, "billing_for", lambda pid, *_a, **_k: "plan" if pid in plan else "api")
    night.says["anthropic"] = CLAUDE_NO_CREDIT
    night.run(_packs(ids))
    assert {p for p, m in night.ran if pack_loop.is_outside(m)} == set(ids) - plan
    monkeypatch.setattr(pack_loop, "billing_for", lambda *_a, **_k: "plan")
    night.says = {"anthropic": {"total_cost_usd": 2.0, "num_turns": 2, "result": "RESULT: blocked"}}
    night.run(budget_usd=4.0)  # nor when the night's budget is used up
    assert {m for _p, m in night.ran} == {OPUS}


@pytest.mark.parametrize(("res", "billing", "want"), [
    (CLAUDE_NO_CREDIT, "api", "no_credit"),
    ({"is_error": True, "result": "Credit balance is too low"}, "api", "no_credit"),
    ({"is_error": True, "api_error_status": 401, "result": "bad key"}, "api", "key_refused"),
    ({"is_error": True, "api_error_status": 529, "result": "overloaded"}, "api", "unavailable"),
    ({"is_error": True, "api_error_status": 500, "result": "server error"}, "api", "unavailable"),
    ({"is_error": True, "api_error_status": 429, "result": "exceeds your rate limit; see the billing page"}, "api", "rate_limited"),
    ({"is_error": True, "api_error_status": 404, "result": "model not found"}, "api", "unknown_model"),
    ({"is_error": True, "api_error_status": 400, "result": "prompt too long"}, "api", ""),
    ({"is_error": True, "result": "push failed"}, "api", ""),
    ({"is_error": False, "api_error_status": 429, "result": "RESULT: resolved"}, "api", ""),
    (CLAUDE_NO_CREDIT, "plan", ""),
])
def test_what_a_claude_sessions_end_says_of_its_provider(res, billing, want):
    assert pack_loop.session_outage(res, billing) == want


SPEND_CAP = ('[{"error": {"code": 429, "message": "Your project has exceeded its monthly spending cap. Please go to AI Studio '
             'at https://aistudio.google.com/spend to manage your project spend cap.", "status": "RESOURCE_EXHAUSTED"}}]')
QUOTA = '{"error":{"code":429,"message":"You exceeded your current quota, please check your plan and billing details."}}'


@pytest.mark.parametrize(("status", "words", "want"), [
    (402, "", "no_credit"),
    (429, "Your team has used all available credits", "no_credit"),
    (403, "Your newly created team doesn't have any credits yet", "no_credit"),
    (429, "Your prepayment credits are depleted", "no_credit"),
    (429, SPEND_CAP, "spending_cap"),  # what Google answered on 2026-12-27
    (500, SPEND_CAP, "unavailable"),
    (429, "Slow down. To raise your spending cap, see billing", "rate_limited"),
    (429, "", "rate_limited"),
    (429, QUOTA, "rate_limited"),  # Gemini's words for too many requests a minute
    (429, "Quota exceeded for requests per minute; see billing", "rate_limited"),
    (403, "insufficient permission", ""),
    (403, "Content violates usage guidelines", ""),
    (400, "insufficient context; credit the author", ""),
    (400, "API key not valid. See the billing page", "key_refused"),
    (408, "", ""),
    (503, "", "unavailable"),
    (403, "Your API key was reported as leaked. Please use another API key.", "key_refused"),
    (403, "This API key has been revoked", "key_refused"),
    (403, "Invalid API key", "key_refused"),
    (403, "Your API key does not have permission to use this model", ""),
])
def test_only_plain_words_say_that_credit_is_spent(status, words, want):
    assert model_outage.session_end(status, words) == want


def _http(status: int, text: str = "") -> requests.Response:
    resp = requests.Response()
    resp.status_code, resp.url = status, "https://x"
    resp._content = text.encode()
    return resp


@pytest.mark.parametrize(("status", "text", "want"), [
    (402, "", "no_credit"),
    (400, '{"error":"Incorrect API key provided."}', "key_refused"),
    (404, "no such model", "unknown_model"),
    (400, "bad request", ""),
])
def test_a_fix_loop_session_says_what_ended_it(monkeypatch, status, text, want):
    monkeypatch.setenv("XAI_API_KEY", "xk")
    chat = fix_loop.Chat(model=GROK, agent="fix-loop:grok-4.7", session="s", budget_usd=1, lane="pack_loop", note="n",
                         post=lambda *_a, **_k: _http(status, text), messages=[{"role": "user", "content": "x"}])
    assert fix_loop.converse(chat, [], {}).outcome == "error" and chat.outage == want
    chat.budget_usd = 0.0  # its own cap: nothing about the model
    assert fix_loop.converse(chat, [], {}).outcome == "budget" and chat.outage == ""


def test_a_reached_spending_cap_is_not_retried_and_the_session_says_so(monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "xk")
    monkeypatch.setattr("auditor.retry.time.sleep", lambda _s: None)

    def end(text: str) -> tuple[fix_loop.End, str, int]:
        sent: list[int] = []
        chat = fix_loop.Chat(model=GROK, agent="fix-loop:grok-4.7", session="s", budget_usd=1, lane="pack_loop", note="n",
                             post=lambda *_a, **_k: sent.append(1) or _http(429, text),
                             messages=[{"role": "user", "content": "x"}])
        got = fix_loop.converse(chat, [], {})
        return got, chat.outage, len(sent)

    got, outage, tries = end(SPEND_CAP + " key=abc")
    assert (tries, outage) == (1, "spending_cap")
    assert "HTTPError: 429" in got.detail and "monthly spending cap" in got.detail
    assert "aistudio" not in got.detail and "key=abc" not in got.detail  # our words, never the provider's
    got, outage, tries = end(QUOTA)
    assert (tries, outage) == (3, "rate_limited") and "spending cap" not in got.detail


def test_what_an_error_without_an_answer_says():
    from auditor.spend_ledger import BudgetExceeded

    assert model_outage.session_error(BudgetExceeded("lane")) == "our_budget"
    assert model_outage.session_error(model_outage.NoKey("x")) == "key_refused"
    assert {model_outage.session_error(e) for e in (
        requests.ReadTimeout(), requests.ConnectTimeout(), requests.ConnectionError())} == {"no_answer"}
    assert model_outage.session_error(ValueError("ours")) == ""


def test_in_a_billing_trial_a_refusal_of_claudes_api_stops_only_its_api_packs(night, monkeypatch):
    monkeypatch.setenv(pack_loop.BILLING_VAR, "trial")
    monkeypatch.delenv(pack_loop.BILLING_UNTIL_VAR, raising=False)
    ids = _dealt(OPUS, 14)
    api = [p for p in ids if pack_loop.billing_for(p) == "api"]
    plan = [p for p in ids if p not in api]
    assert len(api) > 2 and len(plan) > 3

    def session(_b: Any, _p: Any, cwd: Any, *, model: str, billing: str, **_k: Any) -> dict[str, Any]:
        night.ran.append((Path(cwd).name, model))
        return dict(CLAUDE_NO_CREDIT if billing == "api" else {"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: blocked"})

    monkeypatch.setattr(pack_loop, "run_session", session)
    rep = night.run(_packs([api[0], *plan, *api[1:]]), per_severity={"anthropic": 20, "xai": 20, "gemini": 20}, hand_over_room=3)
    assert night.by("anthropic") == [api[0], *plan]
    assert {p for p, m in night.ran if pack_loop.is_outside(m)} == set(api)
    assert [r["providers"] for r in rep.room] == [["gemini", "xai"]]  # not Claude: its API is what is down
    # the plan's sessions still end after three misses, though the API was refused first
    monkeypatch.setattr(pack_loop, "run_session", lambda *_a, billing, **_k: night.ran.append(("x", OPUS)) or dict(
        CLAUDE_NO_CREDIT if billing == "api" else {"is_error": True, "total_cost_usd": 0.1, "result": "turns"}))
    night.run(_packs([api[0], *plan]), provider_budgets={})
    assert len(night.ran) == 1 + 3


# ── what never moves ─────────────────────────────────────────────────────────

def test_a_pack_somebody_worked_is_never_handed_over(night):
    """Tonight or before: a hand-over takes only packs nobody has started on, so each is worked by one other at most."""
    ids = _dealt(SONNET, 6)
    night.run(_packs(ids[:3]))  # Sonnet works three, none resolved
    night.says["anthropic"] = CLAUDE_NO_CREDIT
    night.run(_packs(ids))
    assert night.ran[0] == (ids[0], SONNET) and {p for p, _m in night.ran[1:]} == set(ids[3:])
    night.run()  # the next night, Claude still down: the three handed over yesterday have had their session
    # one refusal and nothing handed over; the three an outside model had are only Claude's now, so one of them is first
    assert [m for _p, m in night.ran] == [SONNET] and night.ran[0][0] in ids[3:]


@pytest.mark.parametrize("outcome", ["failed", "unverified", "resolved"])
def test_a_pack_with_any_recorded_attempt_is_never_handed_over(night, monkeypatch, outcome):
    """An interactive agent's failed validation is in no run log."""
    import auditor.agent_pack as ap

    ids = _dealt(GROK, 4)
    tried = {"status": "open", "verification": {"attempts": [{"agent": "claude-code:claude-opus-5.6", "outcome": outcome}]}}
    monkeypatch.setattr(ap, "load_pack", lambda _o, pid: tried if pid == ids[2] else {"status": "open"})
    night.says["xai"] = NO_CREDIT
    night.run(_packs(ids))
    # every run, not only the handed-over ones: filtering out GROK would hide it starting the tried pack
    assert not any(p == ids[2] for p, _m in night.ran)
    assert {p for p, m in night.ran if m != GROK} == set(ids) - {ids[2]}


def test_what_the_run_log_holds_of_a_pack_counts_unless_the_session_never_worked(night):
    row = {"cost_usd": 0, "model": OPUS, "started_at": "2026-12-20T01:00:00+00:00"}
    log = {"timed out on the plan": {"billing": "plan", "error": "TimeoutExpired"}, "paid": {"cost_usd": 0.1},
           "limited": {"limited": True, "billing": "plan"}, "tokens": {"outage": "unavailable", "tokens": {"in": 5}},
           "refused": {"refused": True, "outage": "no_credit"}, "box": {"box_refused": True}, "skipped": {"preflight": "gone"},
           "never started": {"started": False, "error": "hand-off skipped it"}}
    _index(night.out, _packs(list(log)))
    (night.out / "pack_loop").mkdir(parents=True)
    (night.out / "pack_loop" / "2026-12-20.jsonl").write_text(
        "".join(json.dumps({**row, "pick": {"id": k}, **v}) + "\n" for k, v in log.items()))
    assert {p.id for p in pack_loop.select(night.out)[0] if p.worked} == {"timed out on the plan", "paid", "limited", "tokens"}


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


def test_a_session_that_never_started_is_no_attempt_and_a_refused_one_did_start(night, monkeypatch):
    """The hand-off skipped it, or the fix loop never got past its token and its claim: nobody has tried the pack."""
    ids = _dealt(GROK, 3)
    night.says["xai"] = [{"is_error": True, "total_cost_usd": 0, "num_turns": 0, "result": "TokenRefused"},
                         {"is_error": True, "total_cost_usd": 0, "num_turns": 1, "result": "timed out"}]
    night.run(_packs(ids[:2]))
    assert [r["started"] for r in night.rows()] == [False, True]
    night.says["xai"] = NO_CREDIT
    night.run(_packs(ids))
    assert {p for p, m in night.ran if m != GROK} == {ids[0], ids[2]}


def _claimed(pid: str) -> list[dict[str, str]]:
    return [{"id": pid, "why": "status is claimed: only open or unverified packs are handed over"}]


def test_packs_another_session_took_end_no_providers_night(night):
    """2026-12-30: a session beside the loop had claimed the packs it was about to work, and a few of those in a row
    ended the provider's night as failing though it had answered every request."""
    ids = _dealt(GROK, 6)
    night.taken = {p: _claimed(p) for p in ids[:4]}
    rep = night.run(_packs(ids))
    assert night.ran == [(ids[4], GROK), (ids[5], GROK)] and not rep.ended
    assert not any(o.ended_night for o in rep.outcomes)
    assert [night.lines()[p]["taken"] for p in ids] == [True] * 4 + [False] * 2  # each still has its line and its why


def test_a_taken_pack_neither_adds_to_a_run_of_misses_nor_ends_one(night):
    ids = _dealt(GROK, 5)
    night.taken = {ids[1]: _claimed(ids[1])}
    night.says["xai"] = {"is_error": True, "total_cost_usd": 0.1, "num_turns": 2, "result": "went wrong"}
    rep = night.run(_packs(ids))
    assert night.by("xai") == [ids[0], ids[2], ids[3]]  # three real misses, the taken pack between them
    assert "3 sessions in a row ended without a decision" in rep.ended["xai"]


def test_a_hand_off_that_gives_no_pack_and_no_reason_is_still_a_miss(night):
    ids = _dealt(GROK, 5)
    night.taken = {p: [] for p in ids}
    rep = night.run(_packs(ids))
    assert len(rep.outcomes) == 3 and "3 sessions in a row" in rep.ended["xai"]


def test_a_taken_pack_uses_no_place_under_the_severity_cap_or_the_limit(night):
    ids = _dealt(GROK, 5)
    night.taken = {p: _claimed(p) for p in ids[:2]}
    night.run(_packs(ids), per_severity={"xai": 2})
    assert night.by("xai") == ids[2:4]
    night.run(_packs(ids), limit=1)
    assert len(night.ran) == 1


# ── the pack that met the refusal ────────────────────────────────────────────

@pytest.mark.parametrize(("did", "status"), [
    ({"total_cost_usd": 0.2}, "open"),  # a turn was paid for
    ({"tokens": {"in": 900, "out": 40}}, "open"),  # or answered, at no price we know
    ({}, "in_progress"),  # it still holds the pack
    ({}, "resolved"),
])
def test_a_refused_session_that_did_something_for_its_pack_keeps_it(night, monkeypatch, did, status):
    import auditor.agent_pack as ap

    ids = _dealt(GROK, 4)
    night.says["xai"] = {**NO_CREDIT, **did}
    after = [status]  # of the first pack, once its session has run
    monkeypatch.setattr(ap, "load_pack", lambda _o, pid: {"status": after[0] if night.ran and pid == ids[0] else "open"})
    monkeypatch.setattr(pack_loop, "CLAIMED", ("claimed",))  # the release itself is work_one's, tested with it
    night.run(_packs(ids))
    assert night.ran[0] == (ids[0], GROK) and sorted(p for p, _m in night.ran[1:]) == sorted(ids[1:])
    assert night.rows()[0]["comparison"] == "split-medium"  # still Grok's session


def test_a_refused_session_that_left_a_worktree_or_a_pr_keeps_its_pack(tmp_path):
    o = pack_loop.Outcome(_pick("p"), "now", turns=1, status_after="open", worktree=str(tmp_path / "gone"))
    assert pack_loop.untouched(o)  # the refused turn itself is no work
    assert not pack_loop.untouched(replace(o, worktree=str(tmp_path)))  # kept: something is in it
    assert not pack_loop.untouched(replace(o, pr_url="https://x/1"))


def test_a_stale_claim_the_refused_session_released_is_not_released_again(night):
    """The taker finds the pack as it now is: open, not the claim the queue was read with."""
    ids = _dealt(GROK, 2)
    seen: list[tuple[str, str, bool]] = []

    def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, **_k: Any) -> pack_loop.Outcome:
        m = (handed or pack_loop.route(pick)).model
        seen.append((pick.id, pick.status, pick.stale_claim))
        return pack_loop.Outcome(pick, "2026-12-22T01:00:00+00:00", model=m, status_after="open",
                                 outage="no_credit" if m == GROK else "", cost_usd=0 if m == GROK else 0.1)

    entries = _packs(ids)
    entries[0] |= {"status": "claimed", "status_updated_at": "2026-01-01T00:00:00+00:00"}
    night.run(entries, worker=worker)
    assert [x for x in seen if x[0] == ids[0]] == [(ids[0], "claimed", True), (ids[0], "open", False)]


# ── the room a provider that is down opens ───────────────────────────────────

@pytest.mark.parametrize("said", [NO_CREDIT, DEAD_KEY, FAILING])
def test_each_way_a_provider_is_down_opens_room_for_its_packs_and_says_so(night, said):
    ids, mine = _dealt(GROK, 12), _dealt(NEON, 4)
    night.says["xai"] = said
    rep = night.run(_packs(ids) + _packs(mine), per_severity=CAPS, hand_over_room=3)
    got = night.by("gemini")
    assert got[:2] == mine[:2] and len(got) == 2 + 3 and set(got[2:]) <= set(ids)  # its own two, never the room
    (opened,) = rep.room
    assert opened["down"] == "xai" and opened["packs_per_severity"] == 3 and opened["why"]
    assert opened["providers"] == ["gemini"]  # Claude's cap of 0 stays 0
    assert night.room() == rep.room and "Opened room for up to 3 more packs" in pack_loop.render(rep)
    assert "(extra room)" in pack_loop.render(rep)
    assert [bool(night.lines()[p]["handed"].get("room")) for p in got] == [False] * 2 + [True] * 3


def test_the_room_is_per_severity_and_provider_and_two_down_open_it_once(night, set_comparisons):
    set_comparisons(SPLIT.replace("tier: HIGH", "tier: LOW"))
    ids, opus, low = _dealt(GROK, 12), _dealt(OPUS, 12), _dealt(HAIKU, 12, "LOW", "l")
    night.says = {"xai": NO_CREDIT, "anthropic": CLAUDE_NO_CREDIT}
    rep = night.run(_packs(ids + opus) + _packs(low, "LOW"), per_severity={**CAPS, "anthropic": 20}, hand_over_room=3)
    assert Counter(o.pick.severity for o in rep.outcomes if o.model == NEON) == {"MEDIUM": 2 + 3, "LOW": 2 + 3}
    assert {x["down"] for x in rep.room} == {"xai", "anthropic"}
    night.says = {"xai": NO_CREDIT}  # with two providers left, each has its own
    night.run(_packs(_dealt(GROK, 14, prefix="q") + _dealt(OPUS, 3, prefix="q")), per_severity={"anthropic": 2, "xai": 20, "gemini": 2}, hand_over_room=3)
    assert Counter(pack_loop.provider_of(m) for _p, m in night.ran) == {"xai": 1, "gemini": 2 + 3, "anthropic": 2 + 3}


def test_a_model_whose_budget_ran_out_never_uses_the_room_another_opened(night):
    """Claude's budget used up and Grok down: the room is for Grok's packs, and Claude's wait."""
    opus, grok = _dealt(OPUS, 12), _dealt(GROK, 2)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(opus + grok), budget_usd=3.05, per_severity={**CAPS, "anthropic": 20}, hand_over_room=5)
    assert {o.pick.id for o in rep.outcomes if o.handed} == set(grok) == set(night.by("gemini"))


def test_a_running_session_that_shows_the_provider_is_down_says_so_after_its_budget_ended(night):
    """Side by side: our budget holds a third session back while two run, and those are refused."""
    ids = _dealt(GROK, 12)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids), parallel=3, per_provider=2, per_severity=CAPS, hand_over_room=3,
                    provider_budgets={"xai": 6, "gemini": 50}, worker=pack_loop.work_one)
    assert len(rep.room) == 1 and len(night.by("gemini")) == 2 + 3
    assert [r["ended_night"] for r in night.rows() if r["model"] == GROK].count("no_credit") == 1


def test_the_first_reason_stands_whichever_session_lands_last(night):
    """Two of Claude's at once, one out of credit and one our ledger refused: down either way round, for the credit."""
    import threading
    for prefix, credit_first in (("a", True), ("b", False)):
        ids = _dealt(OPUS, 6, prefix=prefix)
        landed = threading.Event()
        both = threading.Barrier(2)

        def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, ids: list[str] = ids,
                   both: threading.Barrier = both, landed: threading.Event = landed, credit_first: bool = credit_first,
                   **_k: Any) -> pack_loop.Outcome:
            o = pack_loop.Outcome(pick, "2026-12-22T01:00:00+00:00", model=(handed or pack_loop.route(pick)).model,
                                  handed=handed.handed if handed else {}, status_after="open")
            if handed or pick.id not in ids[:2]:
                return replace(o, cost_usd=0.1)
            both.wait(5)
            credit = pick.id == ids[0]
            if credit != credit_first:
                landed.wait(5)
                threading.Event().wait(0.1)
            landed.set()
            if not credit:
                raise pack_loop.NotStarted("no_box", "ours")
            return replace(o, outage="no_credit")

        rep = night.run(_packs(ids), worker=worker, parallel=2, per_provider=2)
        assert {o.handed["code"] for o in rep.outcomes if o.handed} == {"no_credit"} and "credit is spent" in rep.stopped


def test_the_night_budget_stops_the_room_too(night):
    night.says["xai"] = NO_CREDIT
    night.run(_packs(_dealt(GROK, 12)), per_severity=CAPS, hand_over_room=10, provider_budgets={"xai": 50, "gemini": 0.55})
    assert len(night.by("gemini")) == 4  # $0.10 each, until less than the $0.25 a session needs is left


def test_sessions_side_by_side_never_pass_the_room(night):
    """Sessions stay in the worker until three are there together, so the room is checked with them side by side.

    A fixed sleep loses that race on a busy runner: the pool has not started the third thread before the first has
    left, and the overlap never happens."""
    import threading

    night.says["xai"] = NO_CREDIT
    lock, now, most = threading.Lock(), [0], [0]
    three_in = threading.Event()

    def worker(pick: pack_loop.Pick, **kw: Any) -> pack_loop.Outcome:
        with lock:
            now[0] += 1
            most[0] = max(most[0], now[0])
            # Peak and current count meet when the third enters. A timeout must not open the gate: on a busy
            # runner that thread starts after the first has waited out, and still has to meet the ones waiting.
            if now[0] >= 3 or most[0] >= 3:
                three_in.set()
        if three_in.wait(5):
            threading.Event().wait(0.02)  # already together: stay while the room is checked with them still in
        o = pack_loop.work_one(pick, **kw)
        with lock:
            now[0] -= 1
        return o

    rep = night.run(_packs(_dealt(GROK, 25)), parallel=4, per_provider=4, per_severity=CAPS, hand_over_room=5, worker=worker)
    assert most[0] >= 3 and len(night.by("gemini")) == 2 + 5
    assert sum(bool(o.handed.get("room")) for o in rep.outcomes) == 5


def test_no_room_at_0_or_by_default(night):
    night.says["xai"] = NO_CREDIT
    for kw in ({}, {"hand_over_room": 0}):
        rep = night.run(_packs(_dealt(GROK, 12)), per_severity=CAPS, **kw)
        assert len(night.by("gemini")) == 2 and not rep.room


def test_the_nightly_run_takes_the_room_from_the_reviewed_config(night, monkeypatch, set_limits):
    import argparse

    import cli
    from auditor import limits

    assert limits.SPEC["pack_loop.hand_over_packs_per_severity"][1] == 0  # a config that doesn't name it opens none
    set_limits({"pack_loop.hand_over_packs_per_severity": 7, "spend.pack_loop_night_usd.anthropic": 10})
    got: list[int] = []
    monkeypatch.setattr(pack_loop, "run", lambda *_a, **kw: got.append(kw["hand_over_room"]) or pack_loop.Report("now"))
    for nightly in (True, False):
        args = argparse.Namespace(**dict.fromkeys((
            "budget_usd", "per_pack_usd", "limit", "until", "claude", "severity", "repo", "model", "box", "ci_only", "json")),
            output_dir=str(night.out), nightly=nightly, dry_run=True, stale_days=7, ids="")
        cli._run_pack_loop(args, night.out)
    assert got == [7, 0]


# ── the records ──────────────────────────────────────────────────────────────

def test_a_handed_over_session_keeps_its_first_model_and_counts_for_no_arm(night):
    ids = _dealt(GROK, 7)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids))
    first, line = night.rows()[0], night.lines()[ids[1]]
    assert (first["pick"]["id"], first["model"], first["comparison"]) == (ids[0], GROK, "")  # logged, in no arm's numbers
    assert first["ended_night"] == "no_credit" and "refused before any work" in first["route_why"]
    assert line["comparison"] == "" and line["tier"] == "handed" and line["model"] != GROK
    assert line["agent"] == pack_loop.session_agent(line["model"])
    h = line["handed"]
    assert (h["from"], h["comparison"], h["code"], h["reason"]) == (GROK, "split-medium", "no_credit", "no_credit")
    assert h["among"] == [NEON, OPUS, SONNET] and line["deal"]["steps"][-1]["model"] == GROK
    assert f"handed over from {GROK}" in pack_loop.render(rep)

    def arms() -> dict[str, dict[str, Any]]:
        built = comparison_report.build(night.out, trust={}, labels={})
        assert "handed over, not counted: 7 packs" in comparison_report.render(built)
        return {a["model"]: a for c in built["comparisons"] if c["name"] == "split-medium" for a in c["arms"]}

    got = arms()
    assert {m: a["attempted"] for m, a in got.items()} == {GROK: 0, NEON: 0, OPUS: 0}
    assert (got[GROK]["handed_over"]["packs"], got[GROK]["handed_over"]["reasons"]) == (7, {"no_credit": 7})
    assert sum(got[GROK]["handed_over"]["to"].values()) == 7 and got[NEON]["handed_over"]["packs"] == 0

    night.says = {}
    night.run()  # Grok is back and works its own again: what another model had first says nothing about it
    assert {m for _p, m in night.ran} == {GROK, SONNET}  # Sonnet: a pack Neon had, since the fix loop tries one once
    assert arms()[GROK]["attempted"] == 0
    again = [x for x in night.rows() if x["model"] == GROK and x["cost_usd"]]
    assert again and all(x["comparison"] == "" and "not counted" in x["route_why"] for x in again)


def test_the_report_counts_neither_a_takers_refusal_nor_a_hand_over_as_routed(night):
    night.says = {"xai": NO_CREDIT, "gemini": NO_CREDIT}
    ids = _dealt(GROK, 8)
    rep = night.run(_packs(ids))
    refused = [o for o in rep.outcomes if o.handed and not o.cost_usd]
    assert len(refused) == 1 and sorted(o.pick.id for o in rep.outcomes if o.cost_usd) == sorted(ids)
    built = comparison_report.build(night.out, trust={}, labels={})
    (c,) = [c for c in built["comparisons"] if c["name"] == "split-medium"]
    (grok,) = [a for a in c["arms"] if a["model"] == GROK]
    assert (grok["handed_over"]["packs"], grok["handed_over"]["sessions"]) == (8, 8)
    assert "hasn't routed a session yet" in c["no_sessions_why"]


def test_a_pr_from_a_handed_over_pack_is_followed_as_the_model_that_opened_it(night, monkeypatch):
    ids = _dealt(GROK, 3)
    night.says["xai"] = NO_CREDIT
    monkeypatch.setattr(pack_loop, "pr_for", lambda wt, _b, **_k: "" if len(night.ran) == 1 else f"https://x/{Path(wt).name}")
    night.run(_packs(ids), provider_budgets={"xai": 50, "gemini": 50}, budget_usd=0)
    assert night.ran[1:] == [(p, NEON) for p in ids]
    fixed: list[str] = []

    def fix(r: pack_loop.CiResult, _p: Any, _v: Any, *, model: str, **_k: Any) -> pack_loop.CiResult:
        fixed.append(model)
        return r

    view = {"state": "OPEN", "mergeable": "CONFLICTING", "statusCheckRollup": [], "headRefName": "fix/x", "labels": []}
    pack_loop.ci_pass(night.out, binary="claude", per_pack_usd=3, budget_left=lambda *_a: 10.0, view=lambda _u: view,
                      fixer=fix, sync=lambda _r: "")
    assert fixed == [NEON] * 3


def test_sessions_side_by_side_hand_over_inside_every_cap(night):
    ids = _dealt(GROK, 20) + _dealt(NEON, 4)
    night.says["xai"] = NO_CREDIT
    rep = night.run(_packs(ids), parallel=3, per_provider=2, per_severity={"anthropic": 5, "xai": 20, "gemini": 6},
                    worker=pack_loop.work_one)
    got = Counter(pack_loop.provider_of(m) for _p, m in night.ran)
    assert got["xai"] <= 2 and (got["gemini"], got["anthropic"]) == (6, 5)
    worked = [o.pick.id for o in rep.outcomes if o.cost_usd]
    assert len(set(worked)) == len(worked)  # nobody works a pack twice


@pytest.mark.parametrize(("row", "want"), [
    ({"refused": True, "error": "HTTPError: 402", "outage": "no_credit", "ended_night": "no_credit"}, "fail"),
    ({"refused": True, "error": "HTTPError: 429", "outage": "spending_cap", "ended_night": "spending_cap"}, "fail"),
    ({"error": "HTTPError: 503", "outage": "unavailable", "ended_night": "provider_failing"}, "fail"),  # nobody refused
    ({"error": "config error", "outage": "unknown_model", "ended_night": "provider_failing"}, "fail"),
    ({"refused": True, "error": "HTTPError: 429", "outage": "rate_limited", "cost_usd": 1.2}, "ok"),  # it ended nothing
    ({"error": "BudgetExceeded", "outage": "our_budget", "ended_night": "month_budget"}, "ok"),
    ({"error": "HTTPError: 503", "outage": "unavailable", "ended_night": "month_budget"}, "ok"),  # ours ended it, not this
    ({"error": "turns", "outage": "", "ended_night": "provider_failing", "cost_usd": 0.4}, "ok"),  # three packs that went wrong
])
def test_the_session_that_ended_a_providers_night_is_an_alert(tmp_path, row, want):
    """The loop stops there, so the watchdog can't wait for a second. A non-alert is an explicit ok, not a missing check."""
    d = tmp_path / "pack_loop"
    d.mkdir()
    now = datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    (d / "2026-12-22.jsonl").write_text(json.dumps(
        {"started_at": "2026-12-22T05:00:00+00:00", "model": GROK, "cost_usd": 0, **row}) + "\n")
    checks = [c for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if c.name == "refusals:xai"]
    assert len(checks) == 1
    assert checks[0].status == want


def test_the_loop_marks_the_one_session_that_ended_the_night(night):
    night.says["xai"] = FAILING
    night.run(_packs(_dealt(GROK, 5)))
    assert [r["ended_night"] for r in night.rows() if r["model"] == GROK] == ["", "", "provider_failing"]


def test_a_siblings_answer_doesnt_clear_the_alert_for_a_model_that_is_down(tmp_path):
    d = tmp_path / "pack_loop"
    d.mkdir()
    flash, now = "gemini/gemini-3.8-flash", datetime(2026, 12, 22, 6, 0, tzinfo=UTC)
    down = {"model": flash, "cost_usd": 0, "outage": "unavailable", "ended_night": "model_failing"}

    def alerts(*rows: dict[str, Any]) -> list[str]:
        (d / "2026-12-22.jsonl").write_text("".join(
            json.dumps({"started_at": f"2026-12-22T0{i}:00:00+00:00", **row}) + "\n" for i, row in enumerate(rows)))
        return [c.detail for c in watchdog.check_refusals(output_dir=tmp_path, now=now)
                if c.name == "refusals:gemini" and c.status == "fail"]

    (said,) = alerts(down, {"model": NEON, "cost_usd": 0.2})
    assert flash in said
    assert alerts(down, {"model": flash, "cost_usd": 0.2}) == []
    assert alerts({**down, "ended_night": "no_credit", "outage": "no_credit"}, {"model": NEON, "cost_usd": 0.2}) == []
