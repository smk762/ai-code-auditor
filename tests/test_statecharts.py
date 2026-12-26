"""docs/statecharts.md is what scripts/render_statecharts.py renders from the code: the pack statuses and their
groups from ``auditor/agent_pack.py``, the agent mix from the checked-in routing config, and decision steps that must
still be in the code in the order drawn."""
from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from auditor import comparisons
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


def _checked_in() -> list[comparisons.Comparison]:
    return comparisons.load(gen.ROOT / comparisons.CONFIG_PATH)


def test_a_changed_share_changes_the_agent_mix() -> None:
    comps = _checked_in()
    i = next(i for i, c in enumerate(comps) if c.tier == "HIGH" and c.deal_rule == "shares")
    arm = comps[i].arms[0]
    halved = replace(comps[i], arms=(replace(arm, share_pct=(arm.share_pct or 0) / 2), *comps[i].arms[1:]))
    assert gen.agent_mix([*comps[:i], halved, *comps[i + 1:]]) != gen.agent_mix(comps)


def test_the_agent_mix_deals_each_tier_in_full_and_keeps_held_models_out() -> None:
    comps = _checked_in()
    for tier in ("HIGH", "MEDIUM", "LOW"):
        assert sum(a.share_pct for a in gen.tier_shares(tier, comps).arms) == pytest.approx(100, abs=0.01)
        claude = gen.tier_shares(tier, comps, lambda arm: not arm.model.startswith("claude-"))
        assert all(a.model.startswith("claude-") for a in claude.arms)
        assert sum(a.share_pct for a in claude.arms) == pytest.approx(100, abs=0.01)


def test_the_agent_mix_never_changes_because_a_day_went_by(monkeypatch) -> None:
    """A dated start or stop is drawn as already passed, so CI can't go red on a date with no change to a file."""
    comps = _checked_in()
    want = gen.agent_mix(comps)

    class Later(comparisons.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2099, 1, 1, tzinfo=tz)

    monkeypatch.setattr(comparisons, "datetime", Later)
    assert gen.agent_mix(comps) == want
    last = gen.settled(comps)
    assert all(d <= last for c in comps for d in (c.start, *(a.stop for a in c.arms)) if d)
    assert gen.settled([]) == date.min
