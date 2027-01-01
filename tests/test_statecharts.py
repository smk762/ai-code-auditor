"""docs/statecharts.md is what scripts/render_statecharts.py renders from the code: the pack statuses and their
groups from ``auditor/agent_pack.py``, the agent mix from the checked-in routing config, and decision steps that must
still be in the code in the order drawn."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from auditor import agents_config, pack_loop, task_routing, yamlio
from scripts import render_statecharts as gen


def test_the_committed_statecharts_are_what_the_code_renders() -> None:
    doc = gen.DOC.read_text(encoding="utf-8")
    assert gen.render() == doc, "docs/statecharts.md is out of date: run python scripts/render_statecharts.py"


def test_every_pack_status_is_drawn_and_explained() -> None:
    from auditor.agent_pack import CLAIMABLE_STATUSES, PACK_STATUSES

    chart = gen.lifecycle()
    for s in PACK_STATUSES:
        assert f"| `{s}` |" in chart and (f" {s} -->" in chart or f"--> {s} :" in chart), s
    for s in CLAIMABLE_STATUSES:
        assert f"    {s} --> claimed : agent claims" in chart, s


def test_a_step_that_moved_or_vanished_fails_the_render() -> None:
    with pytest.raises(SystemExit, match="runs earlier"):
        gen.in_order("auditor/autonomy.py", "decide", ["policy_reason(", "sensitive_reason("])
    with pytest.raises(SystemExit, match="is gone"):
        gen.in_order("auditor/autonomy.py", "decide", ["no such step in decide"])


def test_an_anchor_left_only_in_prose_or_after_the_function_does_not_count(tmp_path, monkeypatch) -> None:
    (tmp_path / "m.py").write_text(
        'def f():\n    """Checks WORKFLOWS_DIR first."""\n    # WORKFLOWS_DIR used to be checked here\n    return 1\n\n\n'
        'class After:\n    x = WORKFLOWS_DIR\n')
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="is gone"):
        gen.in_order("m.py", "f", ["WORKFLOWS_DIR"])
    gen.in_order("m.py", "f", ["return 1"])


def test_an_anchor_left_only_in_else_or_finally_prose_does_not_count(tmp_path, monkeypatch) -> None:
    (tmp_path / "m.py").write_text(
        "def f(x):\n"
        "    if x:\n"
        "        return 1\n"
        "    else:\n"
        '        "ELSE_ONLY"\n'
        "    for i in x:\n"
        "        return 2\n"
        "    else:\n"
        '        """FOR_ELSE_ONLY"""\n'
        "        return 3\n"
        "    try:\n"
        "        return 4\n"
        "    except Exception:\n"
        "        return 5\n"
        "    else:\n"
        '        "TRY_ELSE_ONLY"\n'
        "    finally:\n"
        '        "FINALLY_ONLY"\n')
    monkeypatch.setattr(gen, "ROOT", tmp_path)
    for anchor in ("ELSE_ONLY", "FOR_ELSE_ONLY", "TRY_ELSE_ONLY", "FINALLY_ONLY"):
        with pytest.raises(SystemExit, match="is gone"):
            gen.in_order("m.py", "f", [anchor])
    # a block that held only prose becomes pass; a real statement beside prose stays, in order
    gen.in_order("m.py", "f", ["return 1", "else:", "pass", "return 2", "return 3", "return 4",
                               "return 5", "else:", "pass", "finally:", "pass"])


@pytest.mark.parametrize("pseudo", ["CLAIMABLE", "[*]"])
def test_render_refuses_a_pseudo_state_as_an_edge_target(monkeypatch, pseudo: str) -> None:
    """Only a source is expanded (CLAIMABLE) or drawn as the start ([*]): as a target either would draw a state no
    pack can be in."""
    monkeypatch.setattr(gen, "EDGES", (*gen.EDGES, ("claimed", pseudo, "agent releases the claim")))
    with pytest.raises(SystemExit, match="edge names .*, not a pack status"):
        gen.render()


def test_render_refuses_when_every_status_is_claimable(monkeypatch) -> None:
    """lifecycle reads CLAIMABLE_STATUSES from agent_pack. If nothing is held, note right of held[-1] must
    SystemExit like the other consistency checks, not IndexError."""
    from auditor import agent_pack

    monkeypatch.setattr(agent_pack, "CLAIMABLE_STATUSES", frozenset(agent_pack.PACK_STATUSES))
    with pytest.raises(SystemExit, match="no status is held"):
        gen.render()


def test_render_refuses_a_resolved_note_when_resolved_is_not_a_status(monkeypatch) -> None:
    """The note hardcodes 'resolved'. A rename upstream that also updates MEANING and EDGES must still fail
    the render instead of emitting a phantom state."""
    from auditor import agent_pack

    statuses = tuple(s for s in agent_pack.PACK_STATUSES if s != "resolved")
    monkeypatch.setattr(agent_pack, "PACK_STATUSES", statuses)
    monkeypatch.setattr(gen, "MEANING", {k: v for k, v in gen.MEANING.items() if k != "resolved"})
    monkeypatch.setattr(gen, "EDGES", tuple(edge for edge in gen.EDGES if "resolved" not in edge[:2]))
    with pytest.raises(SystemExit, match="note names 'resolved'"):
        gen.render()


def _pick(n: int, severity: str) -> pack_loop.Pick:
    return pack_loop.Pick(id=f"pack-demo-{n}", repo="demo", severity=severity, score=0.5, status="open",
                          checkout="/x/demo", title="Off-by-one in a cursor", kind="nightly",
                          finding_class="null_deref", file_path="/x/demo/pkg/paging.py")


@pytest.mark.parametrize("tier", ["HIGH", "MEDIUM", "LOW"])
def test_the_shares_drawn_are_those_the_pack_loop_deals(tier: str) -> None:
    """The oracle: made-up packs through the pack loop's own router, on the same checked-in file."""
    cfg, routed = gen.routing(), task_routing.load_routing_config(_loop_shape())
    security = pack_loop.security_cfg()
    repos = [(True, True, lambda arm: False),
             (False, True, lambda arm: task_routing.is_public_only_model(arm.model)),
             (True, False, lambda arm: not arm.model.startswith("claude-"))]
    n = 3000
    for public, outside, held in repos:
        got = Counter(pack_loop.route_with_task_policy(
            _pick(i, tier), routing_cfg=routed, cfg=security, public_repo=public, allow_outside_models=outside).model
            for i in range(n))
        want = gen.tier_shares(cfg, "bug_security", tier, held)
        assert set(got) == set(want), (public, outside)
        for model, share in want.items():
            assert 100 * got[model] / n == pytest.approx(share, abs=4), (model, public, outside)


def _loop_shape() -> dict[str, Any]:
    """The checked-in file without its trials (their packs are outside the shares), in the router's own spelling."""
    raw = yamlio.safe_load((gen.ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))
    del raw["trials"]
    for tiers in raw["tasks"].values():
        for cell in tiers.values():
            cell["standby"] = [{"agent": a["agent"], "model": a["model"], "weight": a["share_pct"]}
                               for a in cell["standby"]]
    return raw


def _with_cell(cfg: agents_config.RoutingConfig, task_type: str, **change: Any) -> agents_config.RoutingConfig:
    cell = replace(cfg.tasks[task_type]["HIGH"], **change)
    return replace(cfg, tasks={**cfg.tasks, task_type: {**cfg.tasks[task_type], "HIGH": cell}})


def test_a_model_listed_twice_in_a_finder_mix_keeps_both_shares(monkeypatch) -> None:
    from auditor import model_registry

    reg = model_registry.REGISTRY
    mix = model_registry.Mix(name="dup", salt="dup-v1", arms=(
        model_registry.MixArm(model="xai/grok-4.7", share_pct=30.0),
        model_registry.MixArm(model="xai/grok-4.7", share_pct=20.0),
        model_registry.MixArm(model="gemini/gemini-4-neon", share_pct=50.0),
    ))
    jobs = {**reg.jobs, **{job: replace(reg.jobs[job], mix=mix) for job in ("batch_review", "weekly_hunt")}}
    monkeypatch.setattr(model_registry, "REGISTRY", replace(reg, jobs=jobs))
    text = gen.agent_mix(gen.routing())
    assert "grok-4.7 50%" in text and "grok-4.7 20%" not in text


def test_a_changed_share_changes_the_agent_mix() -> None:
    cfg = gen.routing()
    assert gen.agent_mix(_with_cell(cfg, "bug_security", standby_pct=50.0)) != gen.agent_mix(cfg)
    # another task type that differs gets a row of its own
    assert "| HIGH, `architecture` |" not in gen.agent_mix(cfg)
    assert "| HIGH, `architecture` |" in gen.agent_mix(_with_cell(cfg, "architecture", standby_pct=50.0))


def test_the_agent_mix_deals_each_tier_in_full_and_keeps_held_models_out() -> None:
    cfg = gen.routing()
    for tier in ("HIGH", "MEDIUM", "LOW"):
        assert sum(gen.tier_shares(cfg, "bug_security", tier).values()) == pytest.approx(100)
        claude = gen.tier_shares(cfg, "bug_security", tier, lambda arm: not arm.model.startswith("claude-"))
        assert all(m.startswith("claude-") for m in claude)
        assert sum(claude.values()) == pytest.approx(100)
    with pytest.raises(SystemExit, match="no regular model"):
        gen.tier_shares(cfg, "bug_security", "HIGH", lambda arm: True)


def test_the_agent_mix_never_changes_because_a_day_went_by() -> None:
    """A dated stop is drawn as already passed, however far off, so CI can't go red on a date with no change to a
    file."""
    cfg = gen.routing()
    first, *rest = cfg.tasks["bug_security"]["HIGH"].regular_share
    far, past = (gen.agent_mix(_with_cell(cfg, "bug_security", regular_share=(replace(first, stop=day), *rest)))
                 for day in (date(2099, 1, 1), date(2020, 1, 1)))
    assert far == past != gen.agent_mix(cfg)


def test_tier_shares_refuses_zero_weight_pool() -> None:
    cfg = gen.routing()
    cell = cfg.tasks["bug_security"]["HIGH"]
    zero_regular = _with_cell(
        cfg,
        "bug_security",
        regular_share=tuple(replace(a, share_pct=0.0) for a in cell.regular_share),
    )
    with pytest.raises(SystemExit, match="bug_security/HIGH: pool shares sum to zero"):
        gen.tier_shares(zero_regular, "bug_security", "HIGH")

    zero_standby = _with_cell(
        cfg,
        "bug_security",
        standby_pct=20.0,
        standby=tuple(replace(a, share_pct=None) for a in cell.standby),
    )
    with pytest.raises(SystemExit, match="bug_security/HIGH: pool shares sum to zero"):
        gen.tier_shares(zero_standby, "bug_security", "HIGH")
