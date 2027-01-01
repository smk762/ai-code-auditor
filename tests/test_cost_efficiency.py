"""The cost efficiency report (#546 task 7): every cost beside an outcome, waste only where nothing was achieved, no
verdict off a thin sample, estimates kept apart from money, and cost never read by trust or autonomy code."""
from __future__ import annotations

import ast
import os
import random
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_record, api_app, audit_api, cost_efficiency
from auditor.action_record import ActionRecord
from auditor.cost_efficiency import Work

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
SINCE = NOW - timedelta(days=30)
OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"
MEDIUM_MODEL = "claude-sonnet-5-6"  # pack_loop.TIER_MODEL["MEDIUM"]: the model MEDIUM is routed to
RULE = "trailofbits.python.pickles-in-pytorch.pickles-in-pytorch"


def _rec(**kw) -> ActionRecord:
    base = {f.name: None for f in fields(ActionRecord)}
    base.update(at=NOW.isoformat(timespec="seconds"), id="x", agent="claude-code:claude-opus-5.5",
                action_type="session", billing="api", source="pack_loop")
    base.update(kw)
    return ActionRecord(**base)


def _session(n: int, *, pid: str, after: str, usd: float | None = 0.5, model: str = OPUS, tier: str = "MEDIUM",
             billing: str = "api", minutes: int = 0, **kw) -> ActionRecord:
    at = (NOW - timedelta(days=1, minutes=minutes + n)).isoformat(timespec="seconds")
    return _rec(id=f"session:s{n}", at=at, session_id=f"s{n}", pack_id=pid, repo="r", tier=tier, model=model,
                outcome=after, success=after == "resolved", usd=usd, cost_basis="ledger" if usd is not None else None,
                billing=billing, **kw)


def test_session_minutes_offset_moves_it_earlier() -> None:
    base = datetime.fromisoformat(_session(1, pid="p", after="open").at)
    moved = datetime.fromisoformat(_session(1, pid="p", after="open", minutes=600).at)
    assert base - moved == timedelta(minutes=600)


def _row(n: int, *, pid: str, result: str = "", cost: float = 0.0, pr: str = "", tier: str = "sonnet",
         billing: str = "api") -> dict:
    return {"session_id": f"s{n}", "pick": {"id": pid}, "result_line": result, "cost_usd": cost, "pr_url": pr,
            "tier": tier, "billing": billing}


def _index(**status: str) -> dict:
    return {pid: {"id": pid, "repo": "r", "severity": "MEDIUM", "status": st, "title": "a swallowed error"}
            for pid, st in status.items()}


def _work(recs, loop=(), index=None, feedback=None, packs=()) -> list[Work]:
    work, _ = cost_efficiency.collect(list(recs), loop_runs=list(loop), index=index or {}, feedback=feedback or {},
                                      packs=packs)
    return work


# ── outcomes ─────────────────────────────────────────────────────────────────

def test_a_stood_wontfix_is_not_waste() -> None:
    """A finding judged wrong, and the verdict still standing, is a correct outcome; only work that achieved nothing
    (handed back, blocked, a verdict reopened later) is waste."""
    recs = [_session(1, pid="p-stood", after="wontfix"), _session(2, pid="p-reopened", after="wontfix"),
            _session(3, pid="p-fixed", after="resolved"), _session(4, pid="p-back", after="open"),
            _session(5, pid="p-blocked", after="open")]
    loop = [_row(1, pid="p-stood", result="RESULT: gave_up"), _row(2, pid="p-reopened", result="RESULT: gave_up"),
            _row(3, pid="p-fixed", result="RESULT: resolved"), _row(4, pid="p-back", result="RESULT: gave_up"),
            _row(5, pid="p-blocked", result="RESULT: blocked")]
    index = _index(**{"p-stood": "wontfix", "p-reopened": "open", "p-fixed": "resolved", "p-back": "open",
                      "p-blocked": "open"})
    fb = {"p-blocked": [{"category": "blocked_by_env", "at": NOW.isoformat()}]}
    by = {w.pack_id: w for w in _work(recs, loop, index, fb)}
    assert (by["p-stood"].bucket, by["p-stood"].success) == ("correct_verdict", True)
    assert (by["p-reopened"].bucket, by["p-reopened"].cause) == ("nothing", "verdict reopened")
    assert by["p-fixed"].bucket == "resolved"
    assert (by["p-back"].bucket, by["p-back"].cause) == ("nothing", "gave up, pack left open")
    assert by["p-blocked"].cause == "blocked: blocked_by_env"
    waste = cost_efficiency.waste(list(by.values()))
    assert waste["wasted_sessions"] == 3 and waste["wasted_usd"] == 1.5 and waste["session_usd"] == 2.5
    assert "p-stood" not in {w.pack_id for w in by.values() if w.bucket == "nothing"}
    (row,) = cost_efficiency.efficiency_rows(list(by.values()))
    assert (row["resolved"], row["correct_verdict"], row["nothing"], row["success_share"]) == (1, 1, 3, 0.4)
    # a PR opened by the session whose pack resolved later (the awaiting-evidence pass) is the session's resolution
    (late,) = _work([_session(6, pid="p-late", after="open")], [_row(6, pid="p-late", pr="u/1")],
                    _index(**{"p-late": "resolved"}))
    assert late.bucket == "resolved"


def test_interactive_work_is_one_unit_per_agent_and_pack_and_reads_what_each_request_wrote() -> None:
    """One validate_patch run that resolves two packs resolves both units; the shared token is never a unit."""
    t = lambda m: (NOW - timedelta(hours=5, minutes=-m)).isoformat(timespec="seconds")
    me = "claude-code:claude-opus-5.5"
    recs = [_rec(id="request:c1", at=t(0), action_type="claim", source="action_log", billing="unknown", model=OPUS,
                 pack_id="p1", request_id="c1"),
            _rec(id="request:c2", at=t(1), action_type="claim", source="action_log", billing="unknown", model=OPUS,
                 pack_id="p2", request_id="c2"),
            _rec(id="request:v", at=t(30), action_type="validate", source="action_log", billing="unknown",
                 model=OPUS, pack_id="p1", request_id="v", outcome="resolved"),
            _rec(id="request:w", at=t(40), action_type="wontfix", source="action_log", billing="unknown", model=OPUS,
                 pack_id="p3", request_id="w"),
            _rec(id="request:tok", at=t(2), agent="token", action_type="wontfix", source="action_log",
                 billing="unknown", pack_id="p4", request_id="tok")]
    packs = [{"id": "p1", "history": [{"status": "claimed", "request": "c1"}, {"status": "resolved", "request": "v"}],
              "attempts": [{"outcome": "resolved", "request": "v"}]},
             {"id": "p2", "history": [{"status": "claimed", "request": "c2"}, {"status": "resolved", "request": "v"}],
              "attempts": [{"outcome": "resolved", "request": "v"}]},
             {"id": "p3", "history": [{"status": "wontfix", "request": "w"}], "attempts": []}]
    units = {w.pack_id: w for w in _work(recs, index=_index(p1="resolved", p2="resolved", p3="wontfix",
                                                            p4="wontfix"), packs=packs)}
    assert set(units) == {"p1", "p2", "p3"}
    assert all(w.kind == "interactive" and w.agent == me and w.usd is None for w in units.values())
    assert units["p1"].bucket == units["p2"].bucket == "resolved"
    assert units["p3"].bucket == "correct_verdict"


def test_interactive_units_are_split_on_parsed_time_not_the_raw_timestamp_string() -> None:
    """Two requests 27 hours apart whose offsets make the raw strings sort the wrong way round: the chain is ordered by
    parsed time, so the gap splits them into two units, each led by its own earliest request."""
    me = "claude-code:claude-opus-5.5"
    early, late = "2026-12-08T00:00:00+14:00", "2026-12-07T23:00:00-14:00"  # 10:00Z on the 7th, then 13:00Z on the 8th
    assert early > late, "the raw string order must be the reverse of the parsed time order"
    recs = [_rec(id="request:e", at=early, agent=me, action_type="claim", source="action_log", billing="unknown",
                 model=OPUS, pack_id="p1", request_id="e"),
            _rec(id="request:l", at=late, agent=me, action_type="validate", source="action_log", billing="unknown",
                 model=OPUS, pack_id="p1", request_id="l", outcome="resolved")]
    units = [w for w in _work(recs, index=_index(p1="resolved")) if w.kind == "interactive"]
    assert [u.at for u in units] == [datetime.fromisoformat(early), datetime.fromisoformat(late)]


# ── cost ─────────────────────────────────────────────────────────────────────

def test_the_run_log_cost_corrects_an_under_priced_ledger_row_and_lists_it() -> None:
    rec = _session(1, pid="p", after="resolved", usd=0.71)
    work, corr = cost_efficiency.collect([rec], loop_runs=[_row(1, pid="p", cost=0.9)], index=_index(p="resolved"),
                                         feedback={})
    assert (work[0].usd, work[0].cost_basis) == (0.9, "run_log")
    assert corr == [{"session_id": "s1", "pack_id": "p", "at": rec.at, "ledger_usd": 0.71, "run_log_usd": 0.9}]
    assert rec.usd == 0.71, "the action record itself is untouched"


def test_an_estimate_is_never_backed_money_and_never_in_a_verdict(monkeypatch) -> None:
    """Plan sessions and interactive units get an estimate in its own field: never in usd, the backed totals, the
    waste's backed column, a cheaper-model cell or a verdict."""
    # The Sonnet cell below comes from routing, not from this data: pin it, so a routing change can't drop the cell
    # (red for no reason) and a comparison can't deal the interactive unit out of it (green for no reason).
    monkeypatch.setattr(cost_efficiency, "tier_models", lambda: {"HIGH": [OPUS], "MEDIUM": [SONNET], "LOW": []})
    monkeypatch.setattr(cost_efficiency, "_randomised", lambda *a: None)
    recs = [_session(i, pid=f"p{i}", after="resolved", usd=0.4 + i / 100) for i in range(4)]
    recs.append(_session(9, pid="p9", after="resolved", usd=None, billing="plan"))
    recs.append(_rec(id="request:c", at=(NOW - timedelta(hours=2)).isoformat(timespec="seconds"), action_type="wontfix",
                     source="action_log", billing="unknown", model=SONNET, agent="claude-code:claude-sonnet-5.5",
                     pack_id="px", request_id="c", tier="MEDIUM"))
    loop = [_row(i, pid=f"p{i}") for i in range(4)] + [_row(9, pid="p9", cost=1.7, billing="plan")]
    index = _index(**{f"p{i}": "resolved" for i in (*range(4), 9)}, px="open")
    packs = [{"id": "px", "history": [{"status": "wontfix", "request": "c"}], "attempts": []}]
    work = _work(recs, loop, index, packs=packs)
    cost_efficiency.apply_estimates(work)
    by = {w.pack_id: w for w in work}
    assert (by["p9"].usd, by["p9"].usd_estimate) == (None, 1.7)
    unit = by["px"]
    assert unit.usd is None and unit.usd_estimate is not None and unit.estimate_n == 4
    assert unit.estimate_basis.endswith("by list input price")  # no Sonnet session: Opus's, scaled
    assert unit.usd_estimate == pytest.approx(0.415 * 2.0 / 4.0, abs=1e-4)
    rows = {(r["action_type"], r["model"]): r for r in cost_efficiency.efficiency_rows(work)}
    assert rows[("session", OPUS)]["usd"] == pytest.approx(sum(0.4 + i / 100 for i in range(4)))
    assert rows[("interactive", SONNET)]["usd"] is None and rows[("interactive", SONNET)]["usd_estimate"] > 0
    weeks = cost_efficiency.estimates_by_agent_week(work, recs)
    assert sum(g["usd"] for g in weeks) == pytest.approx(sum(w.usd or 0 for w in work))
    # An empty filter makes all() True, so a dropped or relabelled Sonnet cell would pass without
    # checking the interactive unit. The cell has to be there, and then empty on the cheaper side.
    cells = [c for c in cost_efficiency.cheaper_model_cells(work) if c["cheaper"] == SONNET]
    assert cells, "expected a Sonnet cheaper-model cell so the interactive unit is actually checked"
    assert all(c["cheaper_side"]["n"] == 0 for c in cells), "an interactive unit is never compared"
    # An estimate must not change a verdict, and its figure is not written into one. Clearing every estimate and
    # rebuilding the cells is the check: a leak that only summed estimates_by_agent_week would not touch this.
    keys = ("action_type", "tier", "cheaper", "dearer", "verdict", "verdict_success", "verdict_resolved")
    before = [tuple(c[k] for k in keys) for c in cost_efficiency.cheaper_model_cells(work)]
    for c in cells:
        assert c["verdict"]
        assert f"{unit.usd_estimate:.4f}" not in c["verdict"] and f"{by['p9'].usd_estimate:.4f}" not in c["verdict"]
    saved = [w.usd_estimate for w in work]
    for w in work:
        w.usd_estimate = None
    cleared = [tuple(c[k] for k in keys) for c in cost_efficiency.cheaper_model_cells(work)]
    assert cleared == before, "an estimate must not change any verdict"
    for w, est in zip(work, saved, strict=True):
        w.usd_estimate = est
    # The waste output's backed column is priced usd only. The interactive unit is waste, so a leak into that column
    # shows up here; the week-table sum above does not read this output.
    spent = cost_efficiency.waste(work)
    backed = sum(w.usd or 0 for w in work if w.kind in cost_efficiency.SESSION_TYPES)
    assert spent["session_usd"] == pytest.approx(backed)
    assert spent["wasted_usd"] == pytest.approx(
        sum(w.usd or 0 for w in work if w.kind in cost_efficiency.SESSION_TYPES and w.bucket == "nothing"))
    for row in spent["by_cause"]:
        priced = [w.usd for w in work if w.bucket == "nothing" and (w.cause or "unknown") == row["cause"]
                  and w.usd is not None]
        assert row["usd"] == (pytest.approx(sum(priced)) if priced else None)
    assert any(row["usd"] is None and row["usd_estimate"] == pytest.approx(unit.usd_estimate)
               for row in spent["by_cause"])
    rep = cost_efficiency.build(recs, loop_runs=loop, index=index, feedback={}, excluded_rules=[],
                                since=SINCE, until=NOW, packs=packs)
    assert rep["waste"]["session_usd"] == pytest.approx(backed)
    assert rep["waste"]["wasted_usd"] == pytest.approx(spent["wasted_usd"])
    for row in rep["waste"]["by_cause"]:
        assert (row["usd"] or 0) == pytest.approx(sum(
            w.usd or 0 for w in work if w.bucket == "nothing" and (w.cause or "unknown") == row["cause"]
            and w.usd is not None))
    text = cost_efficiency.render(rep)
    assert f"${rep['waste']['session_usd']:,.2f} backed" in text
    assert f"${by['p9'].usd_estimate:,.2f} backed" not in text


# ── cheaper-model cells ──────────────────────────────────────────────────────

def test_an_underpowered_cell_says_insufficient_with_the_n_it_needs() -> None:
    need = cost_efficiency.n_needed(0.5)
    assert 380 <= need <= 400  # two proportions, 10 points apart around 50%, 5% two-sided, 80% power
    work = _work([*(_session(i, pid=f"a{i}", after="resolved", model=MEDIUM_MODEL) for i in range(20)),
                  *(_session(100 + i, pid=f"b{i}", after="open") for i in range(20))],
                 index=_index(**{f"a{i}": "resolved" for i in range(20)}, **{f"b{i}": "open" for i in range(20)}))
    (cell,) = [c for c in cost_efficiency.cheaper_model_cells(work) if c["tier"] == "MEDIUM"
               and (c["cheaper"], c["dearer"]) == (MEDIUM_MODEL, OPUS)]
    assert cell["design"] == "observational"
    assert cell["cheaper_side"]["success_share"] == 1.0 and cell["dearer_side"]["success_share"] == 0.0
    assert cell["verdict"].startswith("insufficient (n=20 vs 20, need ")  # 100% vs 0% on 20 each is still too few
    assert cell["success_diff_interval"] is None
    # every tier the loop routes to two models has a cell even with no data at all
    low = [c for c in cost_efficiency.cheaper_model_cells([]) if c["tier"] == "LOW"]
    by_pair = {(c["cheaper"], c["dearer"]): c for c in low}
    opus = "claude-opus-5-6"  # its 20% of LOW is a comparison of its own, so its pairs are observational
    assert set(by_pair) == {(HAIKU, SONNET), (HAIKU, opus), (SONNET, opus)}
    assert by_pair[HAIKU, SONNET]["design"] == f"randomised ({TRIAL}, pack-id hash)"
    assert by_pair[HAIKU, opus]["design"] == "observational"
    assert all(c["verdict"].startswith("insufficient (n=0 vs 0") for c in low)


TRIAL = "low-haiku-vs-sonnet-1"


def _arm_packs(arm: str, n: int) -> list[str]:
    from auditor import comparisons

    trial = comparisons.by_name(TRIAL)
    if arm not in {a.model for a in trial.arms}:  # never dealt: the search below would never end
        raise ValueError(f"{arm!r} is not an arm of {TRIAL}")
    out = []
    for i in range(max(1000, 100 * n)):  # a share of a few % still fills n well inside this
        if len(out) >= n:
            return out
        pid = f"pack-r-{i:05d}"
        if comparisons.deal(trial, pid).model == arm:
            out.append(pid)
    if len(out) >= n:
        return out
    raise ValueError(f"{TRIAL} dealt {arm!r} only {len(out)} of {n} packs in the ids searched")


def test_arm_packs_refuses_an_arm_the_trial_never_deals() -> None:
    """pack-ai-code-auditor-0175cb8559: an unknown arm raises at once rather than hang the run. A trace hook stops a
    search still going after a few seconds, so an endless one fails this test instead of hanging it."""
    import sys
    import time

    deadline = time.monotonic() + 5

    def stop_late(frame, event, arg):  # the trace hook's signature
        if time.monotonic() > deadline:
            raise TimeoutError("_arm_packs never returned for an arm the trial doesn't deal")
        return stop_late

    before = sys.gettrace()
    sys.settrace(stop_late)
    try:
        with pytest.raises(ValueError, match="not an arm"):
            _arm_packs("no-such-model", 1)
    finally:
        sys.settrace(before)


@pytest.mark.parametrize(("haiku_ok", "verdict"), [(0.80, "cheaper model holds accuracy"),
                                                   (0.55, "cheaper model loses accuracy")])
def test_the_low_trial_gives_a_verdict_once_both_arms_have_enough(haiku_ok: float, verdict: str) -> None:
    """With the n it needs on each arm, the verdict follows the difference's interval; a session outside the trial
    (forced onto a model, or on the other arm's pack) never counts."""
    rng = random.Random(7)
    n = 900
    recs, loop, index = [], [], {}
    for model, ok in ((HAIKU, haiku_ok), (SONNET, 0.80)):
        for j, pid in enumerate(_arm_packs(model, n)):
            k = len(recs)
            after = "resolved" if rng.random() < ok else "open"
            recs.append(_session(k, pid=pid, after=after, model=model, tier="LOW", usd=0.1))
            loop.append({**_row(k, pid=pid, tier="compare"), "comparison": TRIAL})
            index[pid] = {"id": pid, "status": after, "severity": "LOW", "title": "t"}
    # outside the trial: Haiku forced onto a Sonnet-arm pack, failing; must not drag the Haiku arm down
    for pid in _arm_packs(SONNET, n + 50)[n:]:
        k = len(recs)
        recs.append(_session(k, pid=pid, after="open", model=HAIKU, tier="LOW"))
        loop.append(_row(k, pid=pid, tier="forced"))
        index[pid] = {"id": pid, "status": "open", "severity": "LOW", "title": "t"}
    work = _work(recs, loop, index)
    (cell,) = [c for c in cost_efficiency.cheaper_model_cells(work) if (c["cheaper"], c["dearer"]) == (HAIKU, SONNET)]
    assert cell["cheaper_side"]["n"] == n and cell["dearer_side"]["n"] == n
    assert cell["verdict"] == verdict, cell


# ── lanes with no outcome measure ────────────────────────────────────────────

def test_cost_without_outcome_lanes_are_listed() -> None:
    recs = [_rec(id=f"ledger:{i}", action_type=t, source="ledger", agent="system", model=OPUS, usd=1.0,
                 cost_basis="ledger") for i, t in enumerate(("wiki", "wiki", "scan"))]
    rows = {r["action_type"]: r for r in cost_efficiency.lanes_without_outcome(recs)}
    assert set(rows) == {"wiki", "scan"}
    assert (rows["wiki"]["calls"], rows["wiki"]["usd"], rows["wiki"]["measure"]) == (2, 2.0, "none today")
    assert rows["scan"]["lanes"] == ["audit", "audit_batch", "pr_audit"] and rows["scan"]["could_serve"]
    # every lane the ledger types, but the pack loop's own (it has outcomes), says what could measure it
    assert cost_efficiency.lane_types_needing_measures() <= set(cost_efficiency.LANE_MEASURES)
    # the excluded type is the pack loop's lane type read from LANE_TYPES, not the literal "session": retype the
    # lane and its new type is excluded with it, so the exclusion can't drift away from the pack loop
    assert cost_efficiency.lane_types_needing_measures({"pack_loop": "loop_work", "wiki": "wiki"}) == {"wiki"}
    assert action_record.LANE_TYPES["pack_loop"] in {action_record.LANE_TYPES[lane]
                                                    for lane in action_record.SESSION_LANES}


# ── scanner rules worked again ───────────────────────────────────────────────

def test_a_rule_worked_again_after_a_sibling_wontfix_is_listed() -> None:
    earlier = (NOW - timedelta(days=3)).isoformat()
    index = {"p-old": {"repo": "r", "title": RULE, "status": "wontfix", "status_updated_at": earlier},
             "p-new": {"repo": "r", "title": RULE, "status": "wontfix", "status_updated_at": NOW.isoformat()},
             "p-other-repo": {"repo": "q", "title": RULE, "status": "wontfix", "status_updated_at": NOW.isoformat()},
             "p-model": {"repo": "r", "title": "A model finding title", "status": "wontfix",
                         "status_updated_at": NOW.isoformat()}}
    work = _work([_session(1, pid="p-new", after="wontfix"), _session(2, pid="p-other-repo", after="wontfix"),
                  _session(3, pid="p-model", after="wontfix")], index=index)
    (row,) = cost_efficiency.repeat_offenders(work, index, excluded=[("trailofbits.python.pickles-in-pytorch."
                                                                     "pickles-in-pytorch")])
    assert (row["rule"], row["repo"], row["sessions"], row["wontfix"], row["usd"]) == (RULE, "r", 1, 1, 0.5)
    assert row["excluded_now"] and (row["packs_wontfix"], row["packs"]) == (2, 2)


# ── isolation, API ───────────────────────────────────────────────────────────

FORBIDDEN_DIRECT = ("cost_efficiency", "action_record", "agent_usage", "usage_dashboard", "provider_spend",
                    "provider_credit", "harness_spend", "spend_ledger", "pr_usage", "session_usage", "tally_client")
FORBIDDEN_ANYWHERE = ("cost_efficiency", "action_record", "agent_usage", "usage_dashboard", "provider_spend",
                      "provider_credit", "pr_usage", "session_usage", "tally_client")


def _prefixes(parts: tuple[str, ...]) -> set[str]:
    return {".".join(parts[:i]) for i in range(1, len(parts) + 1)}


def _package_modules(root: Path) -> dict[str, Path]:
    mods: dict[str, Path] = {}
    for p in root.rglob("*.py"):
        rel = p.relative_to(root)
        parts = rel.parts[:-1] if p.name == "__init__.py" else (*rel.parts[:-1], p.stem)
        mods[".".join(parts)] = p
    return mods


def _imports(path: Path, root: Path | None = None) -> set[str]:
    """Every auditor module *path* (a module in ``auditor/``) imports, at the top or inside a function, absolute or
    relative (``from . import x``, ``from .x import y``, ``from ..x import y``), as dotted paths under ``auditor/``."""
    package = path.resolve().relative_to(root.resolve()).parts[:-1] if root is not None else ()
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for a in node.names:
                parts = tuple(a.name.split("."))
                if parts[0] == "auditor":
                    out |= _prefixes(parts[1:]) | {""}
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                up = node.level - 1
                if up > len(package):
                    continue
                base = package[: len(package) - up] + (tuple(node.module.split(".")) if node.module else ())
            elif node.module:
                parts = tuple(node.module.split("."))
                if parts[0] != "auditor":
                    continue
                base = parts[1:]
            else:
                continue
            out |= _prefixes(base) | {""}
            for a in node.names:
                if a.name != "*":
                    out |= _prefixes((*base, a.name))
    return out


def _check_no_trust_or_autonomy_reads_cost(root: Path) -> None:
    mods = _package_modules(root)
    for name in ("autonomy", "merge_trust", "trust_metrics"):
        direct = _imports(mods[name], root) & set(FORBIDDEN_DIRECT)
        assert not direct, f"auditor/{name}.py imports {sorted(direct)}"
        seen, todo = set(), [name]
        while todo:
            for dep in _imports(mods[todo.pop()], root) & set(mods):
                if dep not in seen:
                    seen.add(dep)
                    todo.append(dep)
        hits = sorted(m for m in seen if m in FORBIDDEN_ANYWHERE or m.split(".")[0] in FORBIDDEN_ANYWHERE)
        assert not hits, f"auditor/{name}.py reaches {hits}"


def test_no_trust_or_autonomy_code_reads_cost() -> None:
    """Cost never moves a rank: the trust metrics, autonomy and merge trust import no cost or spend report, directly
    or through anything they import. (The spend ledger is reachable only as the model calls' budget guard.)"""
    _check_no_trust_or_autonomy_reads_cost(Path(cost_efficiency.__file__).resolve().parent)


@pytest.mark.parametrize("files", [
    {
        "autonomy.py": "from auditor.subpkg import helper\n",
        "subpkg/__init__.py": "",
        "subpkg/helper.py": "from .. import cost_efficiency\n",
    },
    {
        "autonomy.py": "import auditor.subpkg.deep.leaf\n",
        "subpkg/__init__.py": "",
        "subpkg/deep/__init__.py": "",
        "subpkg/deep/leaf.py": "from ...cost_efficiency import report\n",
    },
    {
        "autonomy.py": "from .subpkg import mid\n",
        "subpkg/__init__.py": "",
        "subpkg/mid.py": "from . import inner\n",
        "subpkg/inner.py": "import auditor.provider_spend\n",
    },
    {
        "autonomy.py": "from . import helper\n",
        "helper.py": "import auditor.cost_efficiency.spend\n",
        "cost_efficiency/__init__.py": "",
        "cost_efficiency/spend.py": "",
    },
], ids=[
    "subpackage_relative_up",
    "subpackage_nested_dotted_import",
    "subpackage_relative_from_root",
    "dotted_import_of_forbidden_subpackage",
])
def test_cost_guard_catches_subpackage_and_dotted_imports(tmp_path: Path, files: dict[str, str]) -> None:
    """Subpackages and dotted/relative imports cannot hide a transitive path to cost or spend."""
    pkg = tmp_path / "auditor"
    for name in ("__init__.py", "autonomy.py", "merge_trust.py", "trust_metrics.py", "cost_efficiency.py",
                 "provider_spend.py"):
        (pkg / name).parent.mkdir(parents=True, exist_ok=True)
        (pkg / name).write_text("", encoding="utf-8")
    for rel, src in files.items():
        target = pkg / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")
    if (pkg / "cost_efficiency").is_dir():
        (pkg / "cost_efficiency.py").unlink()
    with pytest.raises(AssertionError, match=r"auditor/autonomy\.py"):
        _check_no_trust_or_autonomy_reads_cost(pkg)


def test_cost_guard_allows_clean_subpackage_imports(tmp_path: Path) -> None:
    pkg = tmp_path / "auditor"
    for rel, src in {
        "__init__.py": "",
        "autonomy.py": "import auditor.subpkg.helper\n",
        "merge_trust.py": "from .subpkg import helper\n",
        "trust_metrics.py": "",
        "cost_efficiency.py": "",
        "subpkg/__init__.py": "",
        "subpkg/helper.py": "from . import pure\nfrom .. import merge_trust\n",
        "subpkg/pure.py": "",
    }.items():
        target = pkg / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")
    _check_no_trust_or_autonomy_reads_cost(pkg)


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "missing.db"))
    return TestClient(api_app.app, raise_server_exceptions=False)


TOKEN = "tok-" + "c" * 28


def test_the_api_serves_the_stored_report_and_never_builds_one_in_its_process(api: TestClient, tmp_path: Path,
                                                                              monkeypatch) -> None:
    """Building the report is seconds of CPU (INVARIANTS: none inside the API process): the GET serves the file the
    nightly tail writes, refuses another window with the CLI command, and the refresh route builds in a child."""
    assert api.get("/audit/cost/efficiency.json").status_code == 404  # nothing written yet: never built here
    cost_efficiency.refresh(tmp_path, now=NOW)
    monkeypatch.setattr(cost_efficiency, "report", lambda *a, **kw: pytest.fail("the API built a report"))
    r = api.get("/audit/cost/efficiency.json")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["generated_at"] == NOW.isoformat(timespec="seconds") and body["since"].startswith("2026-11-08")
    assert body["ledger_readable"] is False and body["definitions"]["session"]
    assert {c["tier"] for c in body["cheaper_model"]} >= {"LOW"}
    for params in ({"since": "2026-11-01"}, {"until": "2026-12-01"}):
        refused = api.get("/audit/cost/efficiency.json", params=params)
        assert refused.status_code == 400 and "ai-audit cost-efficiency --since" in refused.json()["detail"]
    # the refresh is authenticated, and builds in a child process
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", TOKEN)
    assert api.post("/audit/cost/refresh").status_code == 401
    called = []
    monkeypatch.setattr(cost_efficiency, "refresh_isolated", lambda out: called.append(out) or {"sessions": 0})
    assert api.post("/audit/cost/refresh", headers={"X-API-Token": TOKEN}).json() == {"sessions": 0}
    assert called == [str(tmp_path)]
    assert audit_api._cost_refresh_lock.acquire(blocking=False)
    try:  # one at a time
        assert api.post("/audit/cost/refresh", headers={"X-API-Token": TOKEN}).status_code == 409
    finally:
        audit_api._cost_refresh_lock.release()


def test_the_isolated_refresh_writes_the_report_from_a_child_process(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "missing.db"))
    head = cost_efficiency.refresh_isolated(tmp_path)
    assert head["sessions"] == 0 and head["generated_at"]
    assert cost_efficiency.load_report(tmp_path)["generated_at"] == head["generated_at"]


def test_the_nightly_tail_never_fails_over_the_report(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cost_efficiency, "report", lambda *a, **kw: 1 / 0)
    assert "error" in cost_efficiency.refresh_quietly(tmp_path)
    src = (Path(audit_api.__file__).resolve().parents[1] / "pipelines" / "nightly_repo_audit.py").read_text()
    assert src.index("refresh_trust(cfg.output_dir)") < src.index("refresh_cost(cfg.output_dir)")


def test_an_unpriced_model_in_use_is_named_not_silently_unestimated() -> None:
    recs = [_session(i, pid=f"p{i}", after="resolved") for i in range(3)]
    recs.append(_rec(id="request:g", at=(NOW - timedelta(hours=1)).isoformat(timespec="seconds"),
                     action_type="wontfix", source="action_log", billing="unknown", model="grok-4",
                     agent="grok-cli:grok-4", pack_id="pg", request_id="g", tier="MEDIUM"))
    packs = [{"id": "pg", "history": [{"status": "wontfix", "request": "g"}], "attempts": []}]
    rep = cost_efficiency.build(recs, loop_runs=[], index=_index(p0="resolved", p1="resolved", p2="resolved",
                                                                  pg="wontfix"),
                                feedback={}, excluded_rules=[], since=SINCE, until=NOW, packs=packs)
    assert rep["unpriced_models"] == [{"model": "grok-4", "agents": ["grok-cli:grok-4"], "items": 1,
                                       "kinds": ["interactive"]}]
    assert "Unpriced model in use: grok-4" in cost_efficiency.render(rep)


def test_render_reads_as_text() -> None:
    rep = cost_efficiency.build([], loop_runs=[], index={}, feedback={}, excluded_rules=[], since=SINCE, until=NOW)
    text = cost_efficiency.render(rep)
    assert "Cost never moves a rank" in text and "insufficient" in text


def test_rule_outcomes_list_only_rules_still_scanned_with_enough_closed_packs() -> None:
    index = {f"p{i}": {"repo": "r", "title": "hardcoded_sql_expressions", "status": "wontfix" if i < 9 else "resolved"}
             for i in range(10)}
    index |= {f"q{i}": {"repo": "r", "title": RULE, "status": "wontfix"} for i in range(10)}  # excluded already
    index |= {f"s{i}": {"repo": "r", "title": "rare-rule", "status": "wontfix"} for i in range(4)}  # too few
    index |= {"m": {"repo": "r", "title": "A model's finding title", "status": "wontfix"}}
    (row,) = cost_efficiency.rule_outcomes(index, [RULE])
    assert (row["rule"], row["closed"], row["wontfix"], row["resolved"], row["wontfix_share"]) == (
        "hardcoded_sql_expressions", 10, 9, 1, 0.9)
    assert row["wontfix_interval"][0] < 0.9 < row["wontfix_interval"][1]


def test_no_values_have_no_mean_and_no_interval() -> None:
    # pack-ai-code-auditor-b1e511caf9: fmean raised StatisticsError before the "below 2 values" check
    mean, ci = cost_efficiency.mean_interval([])
    assert mean != mean and ci is None  # NaN
    assert cost_efficiency.mean_interval([2.0]) == (2.0, None)


def test_the_reference_model_on_a_tie_does_not_depend_on_the_hash_seed() -> None:
    # pack-ai-code-auditor-0558ea98cb: equally sampled reference models kept their set order, which changes with
    # PYTHONHASHSEED, so the same data gave a different estimate from one process to the next
    import subprocess
    import sys

    code = (
        "from auditor import cost_efficiency as ce\n"
        "from auditor.spend_ledger import PRICES\n"
        "ms = sorted(m for m, r in PRICES.items() if r[0])\n"
        "comp = {(m, None, None): [float(i + 1)] * ce.MIN_ESTIMATE_N for i, m in enumerate(ms[1:])}\n"
        "print(ce.estimate(ms[0], 'LOW', 'resolved', comp)['basis'], '|', ms[1], '|', len(ms))\n")
    seen = set()
    for seed in range(8):
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                           env={**os.environ, "PYTHONHASHSEED": str(seed)})
        basis, first, n = (s.strip() for s in r.stdout.strip().rsplit("|", 2))
        assert int(n) >= 4, "needs a few priced models to tie"
        assert f" of {first}," in basis, (seed, basis)  # the first by name
        seen.add(basis)
    assert len(seen) == 1


def test_a_model_priced_at_zero_is_the_cheapest_not_the_dearest(monkeypatch) -> None:
    # pack-ai-code-auditor-13d02a02d0: `input_price(m) or 1e9` sorted a free model last, where nothing is compared
    # against it as the cheaper side
    from auditor import spend_ledger

    monkeypatch.setitem(spend_ledger.PRICES, "local-free", (0.0, 0.0))
    at = datetime(2026, 12, 1, tzinfo=UTC)
    work = [Work(kind="session", id=f"s{i}", at=at, agent="pack-loop", model=m, tier="MEDIUM", repo="r",
                 pack_id=f"pack-r-{i}", bucket="resolved", cause=None, billing="api")
            for i, m in enumerate(["local-free", SONNET])]
    pairs = {(c["cheaper"], c["dearer"]) for c in cost_efficiency.cheaper_model_cells(work) if c["tier"] == "MEDIUM"}
    assert ("local-free", SONNET) in pairs and not any(d == "local-free" for _c, d in pairs), pairs


def test_p90_of_ten_sizes_is_the_ninth_not_the_largest() -> None:
    """pack-ai-code-auditor-f62c2f63f1: int(0.9 * n) indexed one past the 90th percentile, so with ten sizes the
    reported p90 was the largest one."""
    work = []
    for n in range(1, 11):
        w = Work(kind="session", id=f"s{n}", at=NOW, agent="a", model=OPUS, tier="LOW", repo="r", pack_id="p",
                 bucket="shipped", cause=None, billing="api", usd=1.0, cost_basis="ledger")
        w.added = n
        w.size_band = "<20"
        work.append(w)
    (row,) = cost_efficiency.size_by_tier(work)
    assert (row["sized"], row["p90_added"]) == (10, 9)


def test_comparables_counts_a_bucketless_or_tierless_session_once_per_key() -> None:
    """pack-ai-code-auditor-468df4000e: (model, tier, None) and (model, None, None) collapse into one key when the
    session has no bucket or tier; its cost goes in once, not two or three times."""
    def w(tier, bucket):
        return Work(kind="session", id="w", at=NOW, agent="a", model=OPUS, tier=tier, repo="r", pack_id="p",
                    bucket=bucket, cause=None, billing="api", usd=1.0, cost_basis="ledger")
    comp = cost_efficiency.comparables([w("MEDIUM", None), w(None, None)])
    assert comp[(OPUS, "MEDIUM", None)] == [1.0]
    assert comp[(OPUS, None, None)] == [1.0, 1.0]


def test_preflight_skip_window_compares_times_not_timestamp_strings() -> None:
    """pack-ai-code-auditor-348781b967: started_at is a time, not a string, so a different offset, a Z suffix, a
    missing offset or a shorter fractional second falls on the right side of [since, until), and a timestamp that
    does not parse is skipped."""
    since = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
    until = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    rows = [
        {"preflight": "in: utc", "started_at": "2026-12-08T11:00:00+00:00"},
        {"preflight": "out: early", "started_at": "2026-12-08T09:00:00+00:00"},
        {"preflight": "out: until", "started_at": "2026-12-08T12:00:00+00:00"},
        # 11:30+02:00 is 09:30 UTC (before the window); string order puts the +02:00 form inside it.
        {"preflight": "out: offset", "started_at": "2026-12-08T11:30:00+02:00"},
        # 13:00+02:00 is 11:00 UTC (inside); string order puts it after until.isoformat().
        {"preflight": "in: offset", "started_at": "2026-12-08T13:00:00+02:00"},
        # exactly since, no offset: a prefix of since.isoformat(), so string order drops it.
        {"preflight": "in: naive", "started_at": "2026-12-08T10:00:00"},
        # exactly until, no offset: a prefix of until.isoformat(), so string order keeps it.
        {"preflight": "out: naive-until", "started_at": "2026-12-08T12:00:00"},
        {"preflight": "in: z", "started_at": "2026-12-08T11:00:00Z"},
        # unparseable, but lexicographically inside the window strings.
        {"preflight": "bad: skip", "started_at": "2026-12-08T11:00:00+99:99"},
        {"started_at": "2026-12-08T11:00:00+00:00"},
    ]
    got = {r["reason"]: r["skipped"] for r in cost_efficiency.preflight_skips(rows, since, until)}
    assert got == {"in": 4}

    # same instant as a fractional since, written with fewer digits: string order drops it. 10:00:00Z is before
    # that since; "Z" sorts after ".", so string order keeps it.
    frac = cost_efficiency.preflight_skips(
        [{"preflight": "in: frac", "started_at": "2026-12-08T10:00:00.1+00:00"},
         {"preflight": "out: z-before", "started_at": "2026-12-08T10:00:00Z"}],
        datetime(2026, 12, 8, 10, 0, 0, 100000, tzinfo=UTC), until)
    assert frac == [{"reason": "in", "skipped": 1}]

    # bounds themselves carry +02:00 (12:00+02:00 == 10:00 UTC). 11:00Z is inside; string order drops it.
    shifted = cost_efficiency.preflight_skips(
        [{"preflight": "in: bound", "started_at": "2026-12-08T11:00:00Z"}],
        datetime.fromisoformat("2026-12-08T12:00:00+02:00"),
        datetime.fromisoformat("2026-12-08T14:00:00+02:00"))
    assert shifted == [{"reason": "in", "skipped": 1}]

    # a naive bound is UTC, and must not raise against an aware started_at.
    naive = cost_efficiency.preflight_skips(
        [{"preflight": "in: naive-bound", "started_at": "2026-12-08T11:00:00+00:00"}],
        datetime(2026, 12, 8, 10, 0), datetime(2026, 12, 8, 12, 0))
    assert naive == [{"reason": "in", "skipped": 1}]


def test_session_feedback_window_closes_at_the_next_session_on_the_pack() -> None:
    """pack-ai-code-auditor-a51a533cf7: feedback given after a later session isn't credited to an earlier one, and
    timestamps compare as times, not strings."""
    early, late = _session(1, pid="p", after="open", minutes=120), _session(2, pid="p", after="open")
    recs = [early, late]
    loop = [_row(1, pid="p", result="RESULT: blocked"), _row(2, pid="p", result="RESULT: blocked")]
    t_early = datetime.fromisoformat(early.at) + timedelta(minutes=5)
    t_late = datetime.fromisoformat(late.at) + timedelta(minutes=5)
    fb = {"p": [{"category": "blocked_on_repo", "at": t_early.isoformat().replace("+00:00", "Z")},
                {"category": "blocked_by_env", "at": t_late.isoformat()}]}
    by = {x.id: x for x in _work(recs, loop, _index(p="open"), fb)}
    assert by["session:s1"].cause == "blocked: blocked_on_repo"
    assert by["session:s2"].cause == "blocked: blocked_by_env"


def test_ci_fix_records_do_not_inherit_loop_session_run_log_cost() -> None:
    """pack-ai-code-auditor-205d2dd932: CI fix records must keep their own cost and never inherit a pack-loop
    session's run-log cost, correction entry, plan estimate, or routing metadata — and a run-log cost is attributed
    at most once per loop run."""
    sess_api = _session(1, pid="p1", after="resolved", usd=0.71)
    ci_by_sid = _rec(id="ci_fix:s1", at=sess_api.at, action_type="ci_fix", source="ci_log", session_id="s1",
                     pack_id="p1", repo="r", tier="MEDIUM", model=OPUS, outcome="pushed", success=True,
                     usd=0.15, cost_basis="ledger", billing="api")
    ci_by_start = _rec(id="ci_fix:start", at=sess_api.at, action_type="ci_fix", source="ci_log", session_id=None,
                       pack_id="p1", repo="r", tier="MEDIUM", model=OPUS, outcome="pushed", success=True,
                       usd=0.20, cost_basis="ledger", billing="api")
    dup_sess = _rec(id="session:s1-dup", at=sess_api.at, action_type="session", source="ledger", session_id="s1",
                    pack_id="p1", repo="r", tier="MEDIUM", model=OPUS, outcome="resolved", success=True,
                    usd=0.05, cost_basis="ledger", billing="api")
    sess_plan = _session(2, pid="p2", after="resolved", usd=None, billing="plan")
    ci_plan = _rec(id="ci_fix:s2", at=sess_plan.at, action_type="ci_fix", source="ci_log", session_id="s2",
                   pack_id="p2", repo="r", tier="MEDIUM", model=OPUS, outcome="pushed", success=True,
                   usd=None, cost_basis=None, billing="plan")

    loop = [{**_row(1, pid="p1", cost=0.9, tier="opus"), "started_at": sess_api.at, "comparison": TRIAL},
            {**_row(2, pid="p2", cost=1.7, billing="plan"), "started_at": sess_plan.at}]
    index = _index(p1="resolved", p2="resolved")

    # Place CI records before sessions to ensure they neither steal nor duplicate run-log attribution.
    work, corr = cost_efficiency.collect(
        [ci_by_sid, ci_by_start, sess_api, dup_sess, ci_plan, sess_plan],
        loop_runs=loop, index=index, feedback={},
    )
    by = {w.id: w for w in work}

    assert (by["session:s1"].usd, by["session:s1"].cost_basis) == (0.9, "run_log")
    assert by["session:s1"].comparison == TRIAL
    assert (by["ci_fix:s1"].usd, by["ci_fix:s1"].cost_basis) == (0.15, "ledger")
    assert by["ci_fix:s1"].comparison == ""
    assert (by["ci_fix:start"].usd, by["ci_fix:start"].cost_basis) == (0.20, "ledger")
    assert (by["session:s1-dup"].usd, by["session:s1-dup"].cost_basis) == (0.05, "ledger")
    assert corr == [{"session_id": "s1", "pack_id": "p1", "at": sess_api.at,
                     "ledger_usd": 0.71, "run_log_usd": 0.9}]

    assert by["session:s2"].usd_estimate == 1.7
    assert by["ci_fix:s2"].usd_estimate is None
    assert sum(w.usd or 0 for w in work) == pytest.approx(0.9 + 0.15 + 0.20 + 0.05)



def test_a_session_carries_its_prs_size_band_and_the_report_splits_cost_by_it(tmp_path: Path) -> None:
    """A session that names a PR carries the cached own hand-written lines of that PR (auditor/pr_sizes.py) and
    their band; cost per success is shown per band, tiers pooled, beside how each tier spreads over the bands. A
    session with no PR, or one not sized yet, has no band."""
    u1, u2, u3 = (f"https://github.com/o/r/pull/{n}" for n in (1, 2, 3))
    recs = [_session(1, pid="p1", after="resolved", tier="LOW"), _session(2, pid="p2", after="open", tier="LOW"),
            _session(3, pid="p3", after="resolved", tier="HIGH"),
            _rec(id="ci_fix:c1", at=NOW.isoformat(timespec="seconds"), action_type="ci_fix", source="ci_log",
                 session_id="c1", pack_id="p1", repo="r", tier="LOW", model=OPUS, outcome="pushed", success=True,
                 usd=0.1, cost_basis="ledger", billing="api")]
    loop = [_row(1, pid="p1", pr=u1), _row(2, pid="p2"), _row(3, pid="p3", pr=u3)]
    sizes = {u1: {"added": 12}, u2: {"added": 640}}  # u3 isn't sized yet
    rep = cost_efficiency.build(recs, loop_runs=loop, index=_index(p1="resolved", p2="open", p3="resolved"),
                                feedback={}, excluded_rules=[], since=SINCE, until=NOW, ci_urls={"c1": u2},
                                sizes=sizes)
    by = {(r["action_type"], r["size_band"]): r for r in rep["efficiency_by_size"]}
    assert set(by) == {("session", "<20"), ("ci_fix", "500-999")}
    assert by[("session", "<20")]["tier"] is None and by[("session", "<20")]["n"] == 1
    tiers = {(r["action_type"], r["tier"]): r for r in rep["size_by_tier"]}
    low = tiers[("session", "LOW")]
    assert (low["n"], low["with_pr"], low["sized"], low["bands"]["<20"], low["median_added"]) == (2, 1, 1, 1, 12)
    assert (tiers[("session", "HIGH")]["with_pr"], tiers[("session", "HIGH")]["sized"]) == (1, 0)
    assert rep["size_bands"][0] == "<20" and "by the PR's own hand-written added lines" in cost_efficiency.render(rep)
    from auditor.api_models.spend import CostReport

    CostReport.model_validate({**rep, "generated_at": NOW.isoformat(), "window_days": 30, "ledger_readable": True,
                               "unmapped": {}})
    old = {k: v for k, v in rep.items() if k not in ("size_bands", "efficiency_by_size", "size_by_tier")}
    CostReport.model_validate({**old, "generated_at": NOW.isoformat(), "window_days": 30, "ledger_readable": True,
                               "unmapped": {}})  # a report stored before the bands still serves


def test_the_nightly_sizes_prs_before_the_cost_report() -> None:
    from auditor import pr_sizes

    assert pr_sizes.WINDOW_DAYS == cost_efficiency.DEFAULT_DAYS  # the cache covers the report's window
    src = (Path(audit_api.__file__).resolve().parents[1] / "pipelines" / "nightly_repo_audit.py").read_text()
    assert src.index("refresh_pr_sizes(cfg.output_dir)") < src.index("refresh_cost(cfg.output_dir)")


def test_a_report_stored_before_the_size_bands_loads_with_them_empty(tmp_path):
    """The route serves the stored file as is, and the Cost page reads size_bands: an old report must still have it."""
    import json

    (tmp_path / cost_efficiency.REPORT_NAME).write_text(json.dumps({"generated_at": "2026-12-21T00:00:00+00:00"}))
    rep = cost_efficiency.load_report(tmp_path)
    assert (rep["size_bands"], rep["efficiency_by_size"], rep["size_by_tier"]) == ([], [], [])
