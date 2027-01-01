"""Hash-split comparisons (#546 task 6): one declared deal per tier, deterministic, never over a sensitive pack, a
report that counts only what the server credits, and no rank moved by any of it."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import comparison_report, comparisons, pack_loop, task_routing

HAIKU_AGENT, SONNET_AGENT = "claude-code:claude-haiku-5.5", "claude-code:claude-sonnet-5.5"
TRIAL = "low-haiku-vs-sonnet-1"
TRIAL_ONLY = f"""comparisons:
  - name: {TRIAL}
    tier: LOW
    arms:
      - {{agent: "{HAIKU_AGENT}", model: claude-haiku-5-5}}
      - {{agent: "{SONNET_AGENT}", model: claude-sonnet-5-5}}
"""
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
PLAIN = "Off-by-one in the page count"


def _p(pid: str, severity: str = "LOW", **kw) -> pack_loop.Pick:
    return pack_loop.Pick(id=pid, repo="r", severity=severity, score=0.5, status="open", checkout="/x/r",
                          title=kw.pop("title", PLAIN), **kw)


def _e(pid: str, **kw) -> dict:
    return {"id": pid, "repo": "r", "kind": "nightly", "status": "open", "severity": "LOW", "score": 0.5,
            "title": PLAIN, "file_path": "/host/r/pkg/m.py", **kw}


def _index(out: Path, entries: list[dict]) -> None:
    (out / "agent_packs").mkdir(parents=True, exist_ok=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))


def _h(salt: str, pid: str) -> int:
    return int(hashlib.sha256(f"{salt}:{pid}".encode()).hexdigest(), 16)


# Arms of outside-low that are stopped, not removed, so no other band moves and their packs fall through: Neon's
# (owner, 2026-12-13: Gemini Neon works MEDIUM and HIGH only) and Grok's (owner, 2026-12-24: to the cheap models).
# and 3.8 Flash's (owner, 2026-12-24)
_STOPPED = frozenset({"gemini/gemini-4-neon", "xai/grok-4.7", "gemini/gemini-3.8-flash"})
LOW_STOPPED = {"LOW": _STOPPED, "INFO": _STOPPED}


def _old_route_model(pid: str, severity: str, outside_may: bool, public: bool = True) -> str:
    """Oracle for the checked-in comparisons.yaml split:
    - HIGH (salt outside-high): 0-10% Neon, 10-35% Carbon, rest Opus (35-55% as a counted arm, 2026-12-22).
    - MEDIUM (salt outside-1): 0-10% Neon, 10-20% Grok, 20-45% Hydrogen, 45-70% Helium, 70-90% Opus 5.6 (its
      baseline, 2026-12-22), rest Sonnet.
    - LOW/INFO: 0-20% Opus 5.6 by its own salt (low-opus-5-6-1, 2026-12-22); then (salt low-luna-1, 2026-12-26) 0-75%
      GPT-5.6 Luna in a public repo, 75-90% Haiku; then (salt outside-1) 0-10% Neon and
      10-60% Grok (both stopped, fall through), 60-72.5% 3.8 Flash (stopped 2026-12-24), 72.5-85% 3.5 Flash-Lite; then (salt
      low-after-grok-1, 2026-12-24) 0-5% Grok, 5-40% 3.8 Flash (stopped the same day: Haiku), 40-75% 3.5 Flash-Lite; rest Haiku (half Sonnet until
      its arm stopped, 2026-12-20)."""
    if severity == "HIGH":
        point = _h("outside-high", pid) % 10000 / 100
        if outside_may:
            if point < 10.0:
                return "gemini/gemini-4-neon"
            if point < 35.0:
                return "gemini/gemini-4-carbon"
        return pack_loop.MODEL
    if severity != "MEDIUM" and _h("low-opus-5-6-1", pid) % 10000 / 100 < 20.0:
        return "claude-opus-5-6"
    if severity != "MEDIUM":
        luna = _h("low-luna-1", pid) % 10000 / 100
        if luna < 75.0 and outside_may and public:
            return "openrouter/openai/gpt-5.6-luna"
        if 75.0 <= luna < 90.0:
            return pack_loop.HAIKU
    point = _h("outside-1", pid) % 10000 / 100
    arms = (
        (("gemini/gemini-4-neon", 10.0), ("xai/grok-4.7", 10.0), ("gemini/gemini-4-hydrogen", 25.0),
         ("gemini/gemini-helium", 25.0))
        if severity == "MEDIUM" else
        (("gemini/gemini-4-neon", 10.0), ("xai/grok-4.7", 50.0),
         ("gemini/gemini-3.8-flash", 12.5), ("gemini/gemini-3.5-flash-lite", 12.5))
    )
    edge = 0.0
    for model, share in arms:
        lo, edge = edge, edge + share
        stopped = severity in LOW_STOPPED and model in LOW_STOPPED[severity]
        if lo <= point < edge and outside_may and not stopped:
            return model
    if severity == "MEDIUM":
        return "claude-opus-5-6" if 70.0 <= point < 90.0 else pack_loop.SONNET
    if outside_may:
        after = _h("low-after-grok-1", pid) % 10000 / 100
        for model, top in (("xai/grok-4.7", 5.0), (pack_loop.HAIKU, 40.0),
                           ("gemini/gemini-3.5-flash-lite", 75.0)):
            if after < top:
                return model
    return pack_loop.HAIKU


# ── the deal ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(("opted_in", "public"), [(True, True), (True, False), (False, True)])
def test_the_checked_in_comparisons_deal_every_pack_as_the_old_split_did(monkeypatch, set_limits, opted_in, public):
    """Moving the LOW trial and the outside shares into config/comparisons.yaml changed no pack's model: the
    checked-in file deals 3000 ids of each split severity exactly as the old code did (but for the owner's
    changes since, named in _old_route_model), with outside models allowed, with them held, and in a private repo (which OpenRouter's models never see)."""
    from auditor import model_scope

    monkeypatch.setenv("XAI_API_KEY", "xk")
    monkeypatch.setenv("GEMINI_API_KEY", "gk")
    monkeypatch.setenv("OPENROUTER_API_KEY", "ok")
    set_limits({"spend.pack_loop_night_usd.xai": 5, "spend.pack_loop_night_usd.gemini": 5,
                "spend.pack_loop_night_usd.openrouter": 3})
    monkeypatch.setattr(model_scope, "opted_in", lambda repo, **kw: opted_in)
    monkeypatch.setattr(model_scope, "public", lambda repo: public)
    for severity in ("HIGH", "MEDIUM", "LOW", "INFO"):
        for i in range(3000):
            pid = f"pack-r-{i:05x}"
            want = _old_route_model(pid, severity, opted_in, public)
            assert pack_loop.route(_p(pid, severity)).model == want, (severity, pid)


def test_the_deal_is_the_salt_and_the_id_alone():
    c = comparisons.parse(json.loads(json.dumps({"comparisons": [
        {"name": "x", "tier": "LOW", "salt": "s-1", "arms": [{"agent": HAIKU_AGENT, "model": "claude-haiku-5-5"},
                                                             {"agent": SONNET_AGENT, "model": "claude-sonnet-5-5"}]}]})))[0]
    ids = [f"pack-{i}" for i in range(400)]
    first = [comparisons.deal(c, pid) for pid in ids]
    assert first == [comparisons.deal(c, pid) for pid in reversed(ids)][::-1]  # order of packs plays no part
    assert all(a.model == c.arms[_h("s-1", pid) % 2].model for pid, a in zip(ids, first, strict=True))
    assert 150 < sum(a.agent == HAIKU_AGENT for a in first) < 250
    other = comparisons.Comparison(**{**c.__dict__, "salt": "s-2"})
    assert [comparisons.deal(other, pid) for pid in ids] != first  # a new salt deals again: a new trial


def test_a_whitespace_only_salt_falls_back_to_the_name(set_comparisons):
    """config/comparisons.yaml defaults a missing salt to the comparison's name. Spaces-only is empty after strip, so
    it must fall back the same way: otherwise every such comparison shares the empty salt and deals the same packs
    to the same arms. A real salt is still stripped, not replaced."""
    arms = ("[{agent: 'claude-code:claude-haiku-5.5', model: claude-haiku-5-5}, "
            "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]")
    set_comparisons(
        "comparisons:\n"
        f"  - {{name: alpha-trial, tier: LOW, salt: '   ', arms: {arms}}}\n"
        f"  - {{name: beta-trial, tier: LOW, salt: ' ', arms: {arms}}}\n"
        f"  - {{name: kept-salt, tier: LOW, salt: '  s-1  ', arms: {arms}}}\n"
        f"  - {{name: omitted-salt, tier: MEDIUM, arms: {arms}}}\n"
    )
    got = {c.name: c for c in comparisons.load()}
    assert got["alpha-trial"].salt == "alpha-trial"
    assert got["beta-trial"].salt == "beta-trial"
    assert got["kept-salt"].salt == "s-1"
    assert got["omitted-salt"].salt == "omitted-salt"
    ids = [f"pack-{i}" for i in range(40)]
    assert [comparisons.deal(got["alpha-trial"], pid).agent for pid in ids] != [
        comparisons.deal(got["beta-trial"], pid).agent for pid in ids]


def test_a_comparison_before_its_start_deals_nothing(set_comparisons):
    set_comparisons(TRIAL_ONLY.replace("    tier: LOW\n", "    tier: LOW\n    start: 2026-12-10\n"))
    before = comparisons.walk("pack-1", "LOW", today=datetime(2026, 12, 9).date())
    after = comparisons.walk("pack-1", "LOW", today=datetime(2026, 12, 10).date())
    assert before.arm is None and before.steps[0].outcome == "not_started"
    assert after.arm is not None and after.comparison.name == TRIAL


@pytest.mark.parametrize("bad, says", [
    ("  - {name: x, tier: CRITICAL, arms: [{agent: 'claude-code:claude-opus-5.5', model: claude-opus-5-5}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "tier must be one of"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'claude-code:claude-haiku-5.5', model: claude-haiku-5-5, stop: soon}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "stop must be a date"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'fix-loop:grok-4.7', model: xai/grok-4.7, share_pct: 101}]}",
     "percentage"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'fix-loop:grok-4.7', model: xai/grok-4.7, share_pct: 10}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "every arm or on none"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'claude-code:claude-opus-5.5', model: claude-haiku-5-5}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "is not the agent"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'fix-loop:grok-4.7', model: xai/grok-4.7, share_pct: 60}, "
     "{agent: 'fix-loop:gemini-4-neon', model: gemini/gemini-4-neon, share_pct: 60}]}", "more than every pack"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}",
     "two or more arms"),
    ("  - {name: x, tier: LOW, arms: [{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "listed twice"),
    ("  - {name: X Y, tier: LOW, arms: []}", "name must be"),
    ("  - {name: x, tier: LOW, start: soon, arms: [{agent: 'claude-code:claude-haiku-5.5', model: claude-haiku-5-5}, "
     "{agent: 'claude-code:claude-sonnet-5.5', model: claude-sonnet-5-5}]}", "must be a date"),
])
def test_a_bad_comparison_is_refused_on_load(set_comparisons, bad, says):
    set_comparisons("comparisons:\n" + bad + "\n")
    with pytest.raises(comparisons.ComparisonsError, match=says):
        comparisons.load()


@pytest.mark.parametrize("arms, says", [
    ((comparisons.Arm("fix-loop:grok-4.7", "xai/grok-4.7", 10.0),
      comparisons.Arm("claude-code:claude-sonnet-5.5", "claude-sonnet-5-5")), "every arm or on none"),
    ((comparisons.Arm("fix-loop:grok-4.7", "xai/grok-4.7", 60.0),
      comparisons.Arm("fix-loop:gemini-4-neon", "gemini/gemini-4-neon", 60.0)), "more than every pack"),
])
def test_a_comparison_built_directly_with_bad_shares_is_refused_not_read_from_arm_one(arms, says):
    with pytest.raises(comparisons.ComparisonsError, match=says):
        comparisons.Comparison("mixed", "LOW", "salt", arms)


def test_a_name_used_twice_is_refused(set_comparisons):
    set_comparisons(TRIAL_ONLY + TRIAL_ONLY.split("\n", 1)[1])
    with pytest.raises(comparisons.ComparisonsError, match="used twice"):
        comparisons.load()


# ── sensitive packs never split ──────────────────────────────────────────────

SENSITIVE = ({"finding_class": "injection"}, {"finding_class": "secret_exposure"},
             {"file_path": "/host/r/app/auth.py"}, {"file_path": "/host/r/db/migrations/0001.py"},
             {"file_path": "/host/r/billing/charge.py"}, {"title": "Purge old rows before the copy lands"},
             {"title": "Token leak in logs"})


HIGH_TOO = (TRIAL_ONLY + TRIAL_ONLY.split("\n", 1)[1].replace(TRIAL, "second").replace("LOW", "MEDIUM")
            + TRIAL_ONLY.split("\n", 1)[1].replace(TRIAL, "third").replace("LOW", "HIGH"))


def test_a_sensitive_or_critical_pack_is_never_dealt_by_any_comparison(tmp_path, set_comparisons):
    """Whatever the config holds, even a HIGH comparison, the tiers rule takes CRITICAL, an unknown severity and every
    security or sensitive pack (HIGH ones too) to Opus before a comparison sees it, and assign says so."""
    set_comparisons(HIGH_TOO)
    entries = [_e(f"s{i}-{sev}", severity=sev, **kw) for i, kw in enumerate(SENSITIVE)
               for sev in ("LOW", "MEDIUM", "HIGH")]
    entries += [_e(f"h-{sev}", severity=sev) for sev in ("CRITICAL", "")]
    _index(tmp_path, entries)
    for e in entries:
        r = pack_loop.route(comparison_report._pick(e))
        assert (r.model, r.tier, r.comparison) == (pack_loop.MODEL, "opus", ""), e
        got = comparison_report.assign(tmp_path, e["id"])
        assert got["excluded"] and got["comparison"] is None and got["steps"] == [], e
    d = comparison_report.dealt(entries, comparisons.load())
    assert d["arm"] == {} and sum(d["eligible"].values()) == 0


def test_a_plain_high_pack_is_dealt_by_a_high_comparison_and_else_goes_to_opus(tmp_path, set_comparisons):
    """HIGH opened to comparisons (owner, 2026-12-13): a non-security HIGH pack is dealt by the HIGH comparison's
    hash; with none it goes to Opus, the tier's model, as before."""
    set_comparisons(HIGH_TOO)
    third = comparisons.by_name("third")
    for i in range(40):
        pid = f"pack-r-{i}"
        r = pack_loop.route(_p(pid, "HIGH"))
        assert (r.model, r.comparison) == (third.arms[_h("third", pid) % 2].model, "third"), pid
    set_comparisons(TRIAL_ONLY)
    r = pack_loop.route(_p("pack-r-1", "HIGH"))
    assert (r.model, r.tier, r.comparison) == (pack_loop.MODEL, "opus", "")
    _index(tmp_path, [_e("pack-r-1", severity="HIGH")])
    got = comparison_report.assign(tmp_path, "pack-r-1")
    assert not got["excluded"] and got["model"] == pack_loop.MODEL


def test_a_stopped_arm_deals_nothing_from_its_date_and_its_packs_go_on(set_comparisons):
    """An arm with a stop date leaves a running comparison: before the date it deals as it always did, from the
    date its packs are held and go on to the next comparison; no other arm's pack moves."""
    shares = ('comparisons:\n  - name: out\n    tier: LOW\n    arms:\n'
              '      - {agent: "fix-loop:gemini-4-neon", model: gemini/gemini-4-neon, share_pct: 30, stop: 2026-12-13}\n'
              '      - {agent: "fix-loop:grok-4.7", model: xai/grok-4.7, share_pct: 30}\n'
              + TRIAL_ONLY.split("\n", 1)[1])
    set_comparisons(shares)
    before, on = datetime(2026, 12, 12).date(), datetime(2026, 12, 13).date()
    seen = set()
    for i in range(300):
        pid = f"pack-{i}"
        a, b = comparisons.walk(pid, "LOW", today=before), comparisons.walk(pid, "LOW", today=on)
        if a.arm and a.arm.model.startswith("gemini/"):
            seen.add("stopped")
            assert b.comparison.name == TRIAL and b.steps[0].outcome == "held"
            assert "stopped on 2026-12-13" in b.steps[0].why
        else:
            assert (a.comparison.name, a.arm) == (b.comparison.name, b.arm), pid  # nobody else's pack moved
    assert seen == {"stopped"}
    shown = comparisons.load()[0].as_dict()["arms"]
    assert [a["stop"] for a in shown] == ["2026-12-13", None]


# ── where a pack falls: function, route, CLI ─────────────────────────────────

def test_assign_says_which_arm_and_why_and_the_route_and_cli_say_the_same(tmp_path, client, set_comparisons,
                                                                            monkeypatch, capsys):
    import cli

    set_comparisons(TRIAL_ONLY)
    _index(tmp_path, [_e("pack-r-1"), _e("pack-r-2", severity="MEDIUM")])
    got = comparison_report.assign(tmp_path, "pack-r-1")
    arm = comparisons.by_name(TRIAL).arms[_h(TRIAL, "pack-r-1") % 2]
    assert (got["comparison"], got["agent"], got["model"]) == (TRIAL, arm.agent, arm.model)
    (step,) = got["steps"]
    assert step["outcome"] == "dealt" and f"sha256({TRIAL}:pack-r-1) mod 2 = {_h(TRIAL, 'pack-r-1') % 2}" in step["why"]
    assert got["loop_route"]["comparison"] == TRIAL and got["loop_route"]["model"] == arm.model
    medium = comparison_report.assign(tmp_path, "pack-r-2")
    assert medium["comparison"] is None and medium["model"] == pack_loop.SONNET  # no MEDIUM comparison: the tier's

    r = client.get("/audit/trust/comparisons/assign", params={"pack": "pack-r-1"})
    assert r.status_code == 200 and r.json()["agent"] == arm.agent
    assert client.get("/audit/trust/comparisons/assign", params={"pack": "nope"}).status_code == 404

    monkeypatch.setattr(cli, "load_ecosystem_config", lambda *a, **k: argparse.Namespace(output_dir=str(tmp_path)))
    cli._run_compare(argparse.Namespace(compare_cmd="assign", pack="pack-r-1", json=True))
    assert json.loads(capsys.readouterr().out)["agent"] == arm.agent
    cli._run_compare(argparse.Namespace(compare_cmd="assign", pack="pack-r-1", json=False))
    assert f"-> {arm.agent}" in capsys.readouterr().out


# ── the report ───────────────────────────────────────────────────────────────

def _packs_of(agent: str, n: int, salt: str = TRIAL) -> list[str]:
    arms = [HAIKU_AGENT, SONNET_AGENT]
    out, i = [], 0
    while len(out) < n:
        pid = f"pack-r-{i:04d}"
        if arms[_h(salt, pid) % 2] == agent:
            out.append(pid)
        i += 1
    return out


def _session(pid: str, model: str, *, after: str = "open", cost: float = 0.1, comparison: str = TRIAL,
             **kw) -> dict:
    return {"pick": {"id": pid, "repo": "r"}, "model": model, "comparison": comparison, "tier": "compare",
            "started_at": "2026-12-08T01:00:00+00:00", "status_after": after, "cost_usd": cost, "billing": "api",
            "tokens": {"in": 1000, "out": 100}, **kw}


def _write(out: Path, sessions: list[dict], validated: list[dict], skips: list[dict] = ()) -> None:
    d = out / "pack_loop"
    d.mkdir(parents=True, exist_ok=True)
    (d / "2026-12-08.jsonl").write_text("".join(json.dumps(r) + "\n" for r in sessions))
    if skips:
        (d / "skips-2026-12-08.jsonl").write_text("".join(json.dumps(r) + "\n" for r in skips))
    (out / "validated_changes.jsonl").write_text("".join(json.dumps(r) + "\n" for r in validated))


def _credit(pid: str, agent: str) -> dict:
    return {"at": "2026-12-08T01:10:00+00:00", "repo": "r", "fingerprint": f"fp-{pid}", "agent": agent,
            "packs": [{"id": pid, "class": ""}]}


def test_only_a_resolution_the_server_credits_to_the_arms_agent_counts(tmp_path, set_comparisons):
    """A pack the arm's session left resolved counts only when validate_patch credited the arm's own agent token:
    the shared token, or another agent's token, is shown as not credited and never counts, as for ranks."""
    set_comparisons(TRIAL_ONLY)
    mine = _packs_of(HAIKU_AGENT, 5)
    _index(tmp_path, [_e(p, status="resolved" if i < 3 else "wontfix" if i == 3 else "open")
                      for i, p in enumerate(mine)])
    _write(tmp_path, [_session(p, pack_loop.HAIKU, after="resolved") for p in mine[:3]]
           + [_session(mine[3], pack_loop.HAIKU, after="wontfix"),
              _session(mine[4], pack_loop.HAIKU, is_error=True, subtype="error_max_budget_usd", error="cap"),
              # a session forced onto Haiku, or under another comparison, isn't this comparison's
              _session(mine[0], pack_loop.HAIKU, comparison="", tier="forced")],
           [_credit(mine[0], HAIKU_AGENT), _credit(mine[1], ""), _credit(mine[2], "claude-code:claude-opus-5.5")])
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    (c,) = rep["comparisons"]
    haiku = next(a for a in c["arms"] if a["agent"] == HAIKU_AGENT)
    assert (haiku["attempted"], haiku["sessions"], haiku["resolved"]) == (5, 5, 1)
    assert haiku["outcomes"] == {"resolved": 1, "resolved_not_credited": 2, "wontfix": 1, "unverified": 0,
                                 "error": 1, "no_verdict": 0}
    assert haiku["errors"] == {"cap": 1}
    assert haiku["resolve_rate"] == 0.2 and haiku["assigned"] == 5
    assert haiku["cost"]["usd"] == pytest.approx(0.5) and haiku["cost"]["usd_per_resolved"] == pytest.approx(0.5)
    assert haiku["cost"]["tokens_per_resolved"] == 5500


def test_a_forced_session_on_an_arms_pack_is_shown_never_counted(tmp_path, set_comparisons):
    """A session a person forced onto the arm's model (pack-loop --model) on a pack the hash deals that arm is shown
    as forced and stays out of attempted, resolved and cost: the hash didn't pick it. Another model's forced run, or
    one on a pack dealt the other arm, isn't this arm's."""
    set_comparisons(TRIAL_ONLY)
    mine, theirs = _packs_of(HAIKU_AGENT, 2), _packs_of(SONNET_AGENT, 1)
    _index(tmp_path, [_e(p, status="resolved") for p in mine + theirs])
    forced = {"comparison": None, "tier": "forced", "route_why": "--model", "after": "resolved"}
    _write(tmp_path, [_session(p, pack_loop.HAIKU, **forced) for p in mine]
           + [_session(mine[0], pack_loop.HAIKU, **forced),  # the same pack forced twice: one pack, two sessions
              _session(theirs[0], pack_loop.HAIKU, **forced), _session(mine[1], "claude-sonnet-5-5", **forced)],
           [_credit(p, HAIKU_AGENT) for p in mine])
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    (c,) = rep["comparisons"]
    haiku, sonnet = (next(a for a in c["arms"] if a["agent"] == g) for g in (HAIKU_AGENT, SONNET_AGENT))
    assert haiku["forced_not_counted"] == {"packs": 2, "sessions": 3}
    assert (haiku["attempted"], haiku["resolved"], haiku["cost"]["usd"]) == (0, 0, None)
    assert sonnet["forced_not_counted"] == {"packs": 0, "sessions": 0} and sonnet["attempted"] == 0
    assert "forced on this arm's packs, not counted: 2 packs" in comparison_report.render(rep)


def test_a_forced_session_stays_out_even_when_its_comparison_name_matches(tmp_path, set_comparisons):
    """tier forced is excluded from the arm's rows even when the row also names this comparison."""
    set_comparisons(TRIAL_ONLY)
    mine = _packs_of(HAIKU_AGENT, 1)
    _index(tmp_path, [_e(p, status="resolved") for p in mine])
    _write(tmp_path, [_session(mine[0], pack_loop.HAIKU, tier="forced", route_why="--model", after="resolved")],
           [_credit(mine[0], HAIKU_AGENT)])
    (c,) = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})["comparisons"]
    haiku = next(a for a in c["arms"] if a["agent"] == HAIKU_AGENT)
    assert haiku["forced_not_counted"] == {"packs": 1, "sessions": 1}
    assert (haiku["attempted"], haiku["resolved"], haiku["cost"]["usd"]) == (0, 0, None)


def test_a_pack_an_outside_model_already_failed_is_shown_apart_from_the_arms_rate(tmp_path, set_comparisons):
    """Only a Claude arm gets such a pack, so it would weigh on that arm's rate alone. Shown with its result."""
    from auditor import cost_efficiency

    set_comparisons(TRIAL_ONLY)
    mine = _packs_of(HAIKU_AGENT, 5)
    _index(tmp_path, [_e(p) for p in mine])
    clean = [_session(mine[0], pack_loop.HAIKU, after="resolved"), _session(mine[1], pack_loop.HAIKU)]
    failed = [_session(p, pack_loop.HAIKU, after=after, pick={"id": p, "repo": "r", "outside_failed": 1})
              for p, after in zip(mine[2:], ("resolved", "wontfix", "open"), strict=True)]
    # a second session of a clean pack stays with it, whatever failed in between
    clean.append({**failed[0], "pick": {**failed[0]["pick"], "id": mine[1]}, "started_at": "2026-12-08T02:00:00+00:00"})
    credits = [_credit(mine[0], HAIKU_AGENT), _credit(mine[2], HAIKU_AGENT)]

    def haiku(sessions: list[dict]) -> dict:
        _write(tmp_path, sessions, credits)
        rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
        text.append(comparison_report.render(rep))
        return next(a for a in rep["comparisons"][0]["arms"] if a["agent"] == HAIKU_AGENT)

    text: list[str] = []
    without, got = haiku(clean), haiku(clean + failed)
    apart = got.pop("after_outside_failed")
    assert apart == {"packs": 3, "sessions": 3, "resolved": 1, "usd": pytest.approx(0.3),
                     "outcomes": {"resolved": 1, "wontfix": 1, "no_verdict": 1}}
    assert without.pop("after_outside_failed")["packs"] == 0
    assert got == without and (got["attempted"], got["resolved"], got["sessions"]) == (2, 1, 3)
    assert "already failed by an outside model" not in text[0]
    assert "already failed by an outside model, not in the rate: 3 packs, 1 resolved, 1 wontfix, 1 no_verdict, $0.30" in text[1]

    # the cost report's randomised pairs read the same sessions
    w = cost_efficiency.Work(kind="session", id="x", at=NOW, agent=HAIKU_AGENT, model=pack_loop.HAIKU, tier="LOW", repo="r",
                             pack_id=mine[0], bucket="resolved", cause=None, billing="api", comparison=TRIAL)

    def in_the_pair() -> int:
        (cell,) = [c for c in cost_efficiency.cheaper_model_cells([w]) if c["tier"] == "LOW"
                   and c["cheaper"] == pack_loop.HAIKU and TRIAL in c["design"]]
        return cell["cheaper_side"]["n"]

    assert in_the_pair() == 1
    w.outside_failed = True
    assert in_the_pair() == 0


def test_a_comparison_with_no_session_says_why_from_the_run_logs(tmp_path, set_comparisons):
    """Dealt packs and no session by the deal: one line says which tiers the loop's routed sessions were at and how
    its last run stopped. Gone once a session ran by the deal."""
    set_comparisons(TRIAL_ONLY)
    mine = _packs_of(HAIKU_AGENT, 1)
    _index(tmp_path, [_e(p) for p in mine])
    opus = [_session(f"pack-h-{i}", pack_loop.MODEL, comparison=None, tier="opus",
                     pick={"id": f"pack-h-{i}", "repo": "r", "severity": sev}) for i, sev in
            enumerate(["HIGH", "HIGH", "CRITICAL"])]
    _write(tmp_path, opus + [_session(mine[0], pack_loop.HAIKU, comparison=None, tier="forced")], [])
    (tmp_path / "pack_loop" / "LATEST.json").write_text(json.dumps({"stopped": "budget: $7.18 spent"}))
    (c,) = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})["comparisons"]
    assert c["no_sessions_why"] == ("The nightly loop has worked only HIGH-tier packs so far: 3 routed sessions "
                                    "(3 HIGH), 0 at LOW; 1 forced session(s) on its packs aren't counted. "
                                    "Last run: budget: $7.18 spent.")
    _write(tmp_path, opus + [_session(mine[0], pack_loop.HAIKU)], [])
    (c,) = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})["comparisons"]
    assert c["no_sessions_why"] is None


def test_a_comparisons_note_shows_in_the_report(tmp_path, set_comparisons):
    """A comparison's note (a share changed on a date, when to read it) is in the text report and the JSON the
    page renders, so a reader of the rates knows the deal moved."""
    set_comparisons(TRIAL_ONLY.replace("    tier: LOW\n", "    tier: LOW\n    note: share changed on 2026-12-10\n"))
    _index(tmp_path, [_e(p) for p in _packs_of(HAIKU_AGENT, 1)])
    _write(tmp_path, [], [])
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    assert rep["comparisons"][0]["note"] == "share changed on 2026-12-10"
    assert "\n  share changed on 2026-12-10\n" in comparison_report.render(rep)


def test_skips_the_loop_logs_show_in_the_report_so_an_uneven_split_is_visible(tmp_path, monkeypatch,
                                                                             set_comparisons):
    """The run passes over a comparison's picks once the provider has worked its per-severity cap: each is written
    with why, and the report counts them against the arm."""
    set_comparisons(TRIAL_ONLY)
    out = tmp_path / "out"
    _index(out, [_e(f"pack-r-{i}", score=1 - i / 100) for i in range(6)])
    co = tmp_path / "r"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("")
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": co})

    def worker(pick, **_kw):
        r = pack_loop.route(pick)
        return pack_loop.Outcome(pick=pick, started_at=NOW.isoformat(), model=r.model, tier=r.tier,
                                 comparison=r.comparison, cost_usd=0.1, result_line="RESULT: gave_up")

    rep = pack_loop.run(out, api=pack_loop.Api("http://x", "t"), binary="claude", limit=None, budget_usd=100,
                        per_pack_usd=3, per_severity={"anthropic": 2}, ci=lambda *_a, **_k: [], worker=worker,
                        holds=lambda *_a: "", month_left=lambda: 100.0)
    assert len(rep.outcomes) == 2
    (line,) = [json.loads(x) for x in (out / "pack_loop" / f"skips-{rep.started_at[:10]}.jsonl").read_text().splitlines()]
    groups = {(g["agent"], g["reason"]): g for g in line["skips"]}
    assert {r for _a, r in groups} == {"severity_cap"} and sum(g["n"] for g in groups.values()) == 4
    skipped = {p for g in groups.values() for p in g["packs"]}
    assert skipped == {f"pack-r-{i}" for i in range(6)} - {o.pick.id for o in rep.outcomes}
    report = comparison_report.build(out, trust={}, labels={})
    arms = {a["agent"]: a for a in report["comparisons"][0]["arms"]}
    assert sum(a["skipped_for_budget"] for a in arms.values()) == 4
    # the per-arm mapping itself, not only the count above: a report that dropped its "skipped" entries (or never
    # filled them) still sums to 4, and then the `all(...)` below is vacuously true over an empty generator
    assert sum(s["packs"] for a in arms.values() for s in a["skipped"].values()) == 4
    assert all(s["text"] for a in arms.values() for s in a["skipped"].values())


def test_later_outcomes_use_the_ranks_definitions(tmp_path, set_comparisons):
    set_comparisons(TRIAL_ONLY)
    mine = _packs_of(SONNET_AGENT, 3)
    _index(tmp_path, [_e(p, status="resolved") for p in mine])
    _write(tmp_path, [_session(p, "claude-sonnet-5-5", after="resolved") for p in mine],
           [_credit(p, SONNET_AGENT) for p in mine])
    pr = lambda url, pid, **kw: {"url": url, "attribution": "verified", "merged_at": "2026-11-20T00:00:00+00:00",
                                 "pack_tiers": {pid: "LOW"}, **kw}
    trust = {"by_unit": {f"{SONNET_AGENT}/LOW": {"prs": [
        pr("u0", mine[0], reverts=["abc123"]),
        pr("u1", mine[1], fix_commits=[{"sha": "def456"}],
           came_back=[{"pack": mine[1], "source": "link", "kind": "regressed"}]),
        pr("u2", mine[2], fix_commits=[{"sha": "0a1b2c"}]),
        {**pr("u3", mine[2]), "attribution": "unverified", "reverts": ["fff"]},  # never counted: not verified
    ]}, f"{SONNET_AGENT}/LOW/duplicate": {"prs": [pr("u2", mine[2])]}}}
    from auditor.harm_labels import candidate_id

    labels = {candidate_id("u2", "0a1b2c"): "harmful"}
    rep = comparison_report.build(tmp_path, now=NOW, trust=trust, labels=labels)
    sonnet = next(a for a in rep["comparisons"][0]["arms"] if a["agent"] == SONNET_AGENT)
    assert sonnet["later"] == {"known": True, "prs": 3, "mature": 3, "reverted": 1, "harm_labelled": 1,
                               "harm_pending_label": 1, "came_back": 1, "signal": "linked_undisputed",
                               "packs_without_pr": 0}
    no_units = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    sonnet = next(a for a in no_units["comparisons"][0]["arms"] if a["agent"] == SONNET_AGENT)
    assert sonnet["later"]["known"] is False


def test_a_pair_says_not_enough_data_until_both_arms_have_the_minimum_and_never_names_a_winner():
    def arm(agent: str, n: int, k: int) -> dict:
        return {"agent": agent, "attempted": n, "resolved": k, "resolve_rate": k / n if n else None}

    small = comparison_report.pair(arm("a", 8, 7), arm("b", 40, 4))
    assert small["state"] == "not_enough_data" and small["gap_interval"] is None
    assert small["text"].startswith("Not enough data")
    empty = comparison_report.pair(arm("a", 0, 0), arm("b", 0, 0))
    assert "~0 points" not in empty["text"]
    assert "no detectable gap can be computed" in empty["text"]
    even = comparison_report.pair(arm("a", 40, 20), arm("b", 40, 20))
    assert even["state"] == "no_gap_shown" and even["gap_interval"][0] < 0 < even["gap_interval"][1]
    assert "With 40 and 40 packs attempted, only a gap over ~31 points" in even["text"]
    wide = comparison_report.pair(arm("a", 40, 36), arm("b", 40, 8))
    assert wide["state"] == "gap_shown" and wide["gap_interval"][0] > 0 and "moves no rank" in wide["text"]
    for p in (small, even, wide):
        assert "winner" not in json.dumps(p) and "better" not in p["text"]
    assert comparison_report.detectable_gap(40, 40) == pytest.approx(0.3132, abs=1e-3)
    assert comparison_report.detectable_gap(0, 40) is None


def test_a_sample_is_priced_from_the_run_logs_and_spends_nothing(tmp_path, set_comparisons, monkeypatch):
    set_comparisons(TRIAL_ONLY)
    _index(tmp_path, [_e(f"pack-r-{i:04d}", score=1 - i / 1000) for i in range(30)])
    _write(tmp_path, [_session(f"old-{i}", pack_loop.SONNET, cost=0.8) for i in range(4)], [])
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("a dry run reached the network"))
    unpickable = {f"pack-r-{i:04d}" for i in range(0, 30, 3)}  # the loop wouldn't take these (stale, no checkout...)

    def select(out, **kw):
        assert set(kw["severities"]) == {"LOW", "INFO"}
        return [SimpleNamespace(id=f"pack-r-{i:04d}") for i in range(30) if f"pack-r-{i:04d}" not in unpickable], []

    monkeypatch.setattr(pack_loop, "select", select)
    s = comparison_report.sample(tmp_path, TRIAL, 5)
    by = {a["agent"]: a for a in s["arms"]}
    assert all(len(a["packs"]) == 5 for a in by.values())
    assert not unpickable & {p for a in by.values() for p in a["packs"]}  # --ids runs every pack it names
    assert by[SONNET_AGENT]["estimate_per_session"]["usd"] == 0.8
    haiku = by[HAIKU_AGENT]["estimate_per_session"]  # no Haiku session yet: Sonnet's mean scaled by input price
    assert haiku["usd"] == pytest.approx(0.8 * 0.10 / 2.00) and "scaled" in haiku["basis"]
    assert s["worst_usd"] == 10 * 3.0 and s["run"].startswith("ai-audit pack-loop --ids ")
    assert not list((tmp_path / "pack_loop").glob("skips-*"))  # nothing ran
    with pytest.raises(KeyError):
        comparison_report.sample(tmp_path, "nope", 5)


def test_a_charge_for_no_answer_is_no_price_of_a_session():
    own = [_session(f"pack-r-{i:04d}", pack_loop.SONNET, cost=0.8) for i in range(4)]
    lost = {**_session("pack-r-0009", pack_loop.SONNET, cost=0.01), "unanswered": True}
    assert comparison_report.session_estimate(pack_loop.SONNET, [*own, lost]) == \
        comparison_report.session_estimate(pack_loop.SONNET, own)


def test_an_estimate_of_its_own_sessions_is_never_over_the_session_cap(set_limits):
    """The cap is "the most it can cost", so it binds both branches: sessions billed over a cap that was lowered
    after they ran must not make ``usd`` say more than ``cap_usd``."""
    set_limits({"spend.pack_loop_session_usd": 3})
    own = [_session(f"pack-r-{i:04d}", pack_loop.SONNET, cost=5.0) for i in range(4)]
    est = comparison_report.session_estimate(pack_loop.SONNET, own)
    assert est["basis"] == "mean of its 4 API sessions"  # its own sessions: the branch this test is about
    assert est["cap_usd"] == 3.0 and est["usd"] == 3.0
    under = [_session(f"pack-r-{i:04d}", pack_loop.SONNET, cost=0.8) for i in range(4)]
    assert comparison_report.session_estimate(pack_loop.SONNET, under)["usd"] == 0.8  # a mean under the cap is kept


def test_checked_in_comparison_fixture_outcomes_partition_attempted_packs():
    fixture = Path(__file__).parents[1] / "web" / "fixtures" / "trust" / "comparisons.json"
    report = json.loads(fixture.read_text(encoding="utf-8"))
    for comparison in report["comparisons"]:
        for arm in comparison["arms"]:
            assert sum(arm["outcomes"].values()) == arm["attempted"]


def test_the_api_serves_the_stored_report_and_never_builds_one_in_its_process(client, tmp_path, set_comparisons,
                                                                                 monkeypatch):

    set_comparisons(TRIAL_ONLY)
    _index(tmp_path, [_e("pack-r-1")])
    assert client.get("/audit/trust/comparisons.json").status_code == 404  # nothing stored yet: says how to build
    comparison_report.refresh(tmp_path)
    build = comparison_report.build
    monkeypatch.setattr(comparison_report, "build", lambda *a, **k: pytest.fail("built in the API process"))
    r = client.get("/audit/trust/comparisons.json")
    assert r.status_code == 200 and [c["name"] for c in r.json()["comparisons"]] == [TRIAL]
    calls = []
    monkeypatch.setattr(comparison_report, "refresh_isolated", lambda out: calls.append(out) or {"generated_at": "x"})
    assert client.post("/audit/trust/comparisons/refresh").status_code == 200 and calls == [str(tmp_path)]
    monkeypatch.setattr(comparison_report, "build", build)
    (tmp_path / "empty").mkdir()
    assert comparison_report.refresh_quietly(tmp_path / "empty")["comparisons"] == {TRIAL: {
        HAIKU_AGENT: "0/0", SONNET_AGENT: "0/0"}}
    set_comparisons("comparisons:\n  - {name: x, tier: HIGH, arms: []}\n")
    assert "error" in comparison_report.refresh_quietly(tmp_path)  # a bad config never fails the night


# ── no rank moves on a comparison ────────────────────────────────────────────

def _imports(path: Path) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "auditor":
            out |= {a.name for a in node.names} if node.module == "auditor" else {node.module.split(".")[1]}
        elif isinstance(node, ast.Import):
            out |= {a.name.split(".")[1] for a in node.names if a.name.startswith("auditor.")}
    return out


def test_no_trust_or_autonomy_code_reads_a_comparison():
    """A comparison informs a person: autonomy, merge trust, the merge route, the suspensions and the trust metrics
    import neither the comparisons nor their report, directly or through anything they import."""
    root = Path(comparisons.__file__).resolve().parent
    mods = {p.stem: p for p in root.glob("*.py")}
    for name in ("autonomy", "merge_trust", "trust_metrics", "server_merge", "suspension", "harm_labels",
                 "merge_grants"):
        seen, todo = set(), [name]
        while todo:
            for dep in _imports(mods[todo.pop()]) & set(mods):
                if dep not in seen:
                    seen.add(dep)
                    todo.append(dep)
        assert not seen & {"comparisons", "comparison_report"}, f"auditor/{name}.py reaches a comparison"


# ── task routing on: config/routing.yaml deals the packs ─────────────────────

SAMPLED = "low-sampled-1"
ROUTED = f"""version: 1
tasks:
  bug_security:
    LOW:
      salt: bugs
      standby_pct: 0
      regular_share:
        - {{agent: "claude-code:claude-opus-5.6", model: claude-opus-5-6, share_pct: 100}}
  architecture:
    LOW:
      salt: arch
      standby_pct: 15
      regular_share:
        - {{agent: "{SONNET_AGENT}", model: claude-sonnet-5-5, share_pct: 100}}
      standby:
        - {{agent: "{SONNET_AGENT}", model: claude-sonnet-5-5, share_pct: 100}}
trials:
  - name: {SAMPLED}
    tier: LOW
    sample: samples/{SAMPLED}.json
    arms:
      - {{agent: "{HAIKU_AGENT}", model: claude-haiku-5-5}}
      - {{agent: "{SONNET_AGENT}", model: claude-sonnet-5-5}}
"""


@pytest.fixture
def routed(set_comparisons, monkeypatch) -> dict[str, str]:
    """A fixed sample of two packs that is a trial in routing.yaml, before the LOW trial that isn't; {pack: agent}."""
    set_comparisons(TRIAL_ONLY)
    here = comparisons.config_file().parent
    (here / "samples").mkdir(exist_ok=True)
    packs = {_packs_of(a, 1, SAMPLED)[0]: a for a in (HAIKU_AGENT, SONNET_AGENT)}
    arms: dict[str, list[str]] = {a: [p] for p, a in packs.items()}
    (here / "samples" / f"{SAMPLED}.json").write_text(json.dumps({"comparison": SAMPLED, "arms": arms}))
    set_comparisons(TRIAL_ONLY + TRIAL_ONLY.split("\n", 1)[1].replace(TRIAL, SAMPLED).replace(
        "    arms:", f"    sample: samples/{SAMPLED}.json\n    arms:"))
    (here / "routing.yaml").write_text(ROUTED)
    monkeypatch.setenv(task_routing.ROUTING_CONFIG_ENV, str(here / "routing.yaml"))
    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, "task_routing")
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda *_a, **_k: True)
    monkeypatch.setattr("auditor.model_scope.public", lambda *_a, **_k: True)
    return packs


def test_with_task_routing_on_only_a_fixed_sample_is_running(tmp_path, routed, monkeypatch):
    """The report says a pack is a comparison's only where the loop deals it so; a comparison that deals none any more
    keeps what its sessions came to."""
    old = next(p for p in _packs_of(HAIKU_AGENT, 5) if p not in routed)
    _index(tmp_path, [_e(p) for p in {*routed, *(f"pack-r-{i:04d}" for i in range(20))}])
    _write(tmp_path, [_session(old, "claude-haiku-5-5", after="resolved"),
                      _session(old, "claude-haiku-5-5", tier="forced", comparison="")], [_credit(old, HAIKU_AGENT)])
    rep = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    trial, sample = rep["comparisons"]
    assert rep["task_routing"] and rep["tier_model"] == {}
    assert (sample["in_use"], [a["assigned"] for a in sample["arms"]]) == (True, [1, 1])
    assert (trial["in_use"], trial["no_sessions_why"]) == (False, None)
    assert [(a["assigned"], a["assigned_open"], a["held"]) for a in trial["arms"]] == [(0, 0, {})] * 2
    haiku = trial["arms"][0]
    assert (haiku["attempted"], haiku["resolved"], haiku["forced_not_counted"]["packs"]) == (1, 1, 1)
    assert comparison_report.render(rep).count("Not in use since task routing") == 1
    assert "Not in use" in comparison_report.sample(tmp_path, TRIAL, 5, now=NOW)["note"]

    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, "comparisons")
    off = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})
    assert not off["task_routing"] and all(c["in_use"] for c in off["comparisons"])
    assert sum(a["assigned"] for a in off["comparisons"][0]["arms"]) == 20


def test_with_task_routing_on_assign_answers_with_the_loops_own_route(tmp_path, routed, client):
    """Its headline was the arm comparisons.yaml would have dealt, while the loop gave the pack to another model."""
    (sampled, agent), *_ = routed.items()
    plain = next(p for p in _packs_of(HAIKU_AGENT, 5) if p not in routed)
    _index(tmp_path, [_e(sampled), _e(plain), _e("pack-arch", kind="architecture"), _e("pack-sec", finding_class="injection")])
    got = comparison_report.assign(tmp_path, plain)
    assert got["task_routing"] and (got["agent"], got["comparison"]) == ("claude-code:claude-opus-5.6", None)
    assert TRIAL not in {s["comparison"] for s in got["steps"]}
    assert "-> claude-code:claude-opus-5.6" in comparison_report.render_assign(got).splitlines()[1]
    got = comparison_report.assign(tmp_path, sampled)
    assert (got["agent"], got["comparison"], got["steps"][0]["outcome"]) == (agent, SAMPLED, "dealt")
    # by its own task type, as the loop classifies it
    assert comparison_report.assign(tmp_path, "pack-arch")["agent"] == SONNET_AGENT
    security = comparison_report.assign(tmp_path, "pack-sec")
    assert security["excluded"] and security["model"] == pack_loop.MODEL
    # a tripped breaker holds the loop's model: the answer names what the loop does instead
    task_routing.evaluate_and_trip(tmp_path, task_type="bug_security", tier="LOW", agent="claude-code:claude-opus-5.6",
                                   consecutive_failures=0, n_completed=1, n_resolved=1, harm=True)
    r = client.get("/audit/trust/comparisons/assign", params={"pack": plain})
    assert r.status_code == 200 and r.json()["agent"] != "claude-code:claude-opus-5.6"


@pytest.mark.parametrize(("error", "cause"), [
    ({"error": "no capacity left on the model"}, "error"),
    ({"error": "the process returns a non-zero status"}, "error"),
    ({"error": "screen capture timed out"}, "timeout"),
    ({"subtype": "error_max_turns"}, "timeout"),
    ({"subtype": "error_turns", "error": "session ended on turns: 30 turns"}, "timeout"),
    ({"subtype": "error_budget"}, "cap"),
    ({"error": "stopped at the cost_cap"}, "cap"),
])
def test_an_error_is_counted_under_the_cause_it_names(tmp_path, set_comparisons, error, cause):
    set_comparisons(TRIAL_ONLY)
    (pid,) = _packs_of(HAIKU_AGENT, 1)
    _index(tmp_path, [_e(pid)])
    _write(tmp_path, [_session(pid, pack_loop.HAIKU, is_error=True, **error)], [])
    (c,) = comparison_report.build(tmp_path, now=NOW, trust={}, labels={})["comparisons"]
    assert next(a for a in c["arms"] if a["agent"] == HAIKU_AGENT)["errors"] == {cause: 1}
