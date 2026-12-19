"""docs/statecharts.md is what scripts/render_statecharts.py renders from the code: the pack statuses and their
groups from ``auditor/agent_pack.py``, and decision steps that must still be in the code in the order drawn."""
from __future__ import annotations

import pytest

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
