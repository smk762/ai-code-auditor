"""scripts/model_eval.py exits cleanly when the sample is empty."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch):
    spec = importlib.util.spec_from_file_location("model_eval_script", ROOT / "scripts" / "model_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)  # its dataclasses look the module up
    spec.loader.exec_module(mod)
    return mod


def test_empty_sample_exits_with_a_message(tmp_path: Path, monkeypatch, capsys) -> None:
    mod = _load(monkeypatch)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "sample_units", lambda *a, **k: [])
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--n", "0", "--dry-run"])
    assert mod.main() == 1
    assert "nothing to evaluate" in capsys.readouterr().err


def test_every_eval_call_is_recorded_in_the_ledger_and_checked_against_its_caps(tmp_path: Path, monkeypatch,
                                                                                set_limits) -> None:
    """The 2026-12-01 and 12-03 prompt trials ($24.71) never reached the ledger, so they slipped past the total
    cap and every spend view. Each call is now checked first and recorded in the ``eval`` lane."""
    from types import SimpleNamespace

    from auditor import spend_ledger

    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    set_limits({"spend.total_usd": 100})
    me = _load(monkeypatch)
    usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0,
                            cache_read_input_tokens=0, cache_creation=None)
    calls = []

    def create(**kw):
        calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="[]")], stop_reason="end_turn", usage=usage)

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    arm = me.Arm("opus-medium", "claude-opus-5-5", "medium")
    out = me.call(client, arm, "review this", 1000)
    ledger = spend_ledger.get_ledger()
    assert out["cost"] == spend_ledger.cost_usd("claude-opus-5-5", 1000, 200) and ledger.spent("eval") == out["cost"]
    set_limits({"spend.total_usd": 0.000001})  # the total is spent: no call is made
    refused = me.call(client, arm, "review this", 1000)
    assert "BudgetExceeded" in refused["error"] and len(calls) == 1


def test_a_failed_rerun_is_not_read_as_found_nothing_and_cannot_pass_the_gate(tmp_path: Path, monkeypatch) -> None:
    """The incumbent's rerun errors: before, it was recorded as zero findings, so the incumbent lost its second
    review and the candidate's gain over it passed the gate. Now the rerun is marked failed and the verdict is
    ``insufficient``."""
    import json

    from auditor import prompt_gate
    from auditor.contracts import CodeUnit

    me = _load(monkeypatch)
    monkeypatch.setattr(prompt_gate, "MIN_MEDIUM", 1)
    inc, cand = me.Arm("v2", "m", "low", "v2"), me.Arm("v3", "m", "low", "v3")
    unit = CodeUnit(id="u1", repo="r", file_path="u1.py", symbol="f", kind="function", language="python",
                    start_line=1, end_line=3, raw_text="def f(x):\n    return run(x)\n")
    # first run: only the candidate found the MEDIUM issue "g", so u1 is rerun by both arms
    first = {"u1": {"judgement": {"missed_issues": [], "findings": [
        {"id": "F1", "verdict": "real", "issue_key": "g", "true_severity": "MEDIUM"}]}}}
    first_labels = {"u1": {"F1": "v3"}}
    judgements, labels = dict(first), dict(first_labels)

    def fake_call(client, arm, content, max_tokens, schema=None):
        if arm.name == "v2":
            return {"error": "OverloadedError: overloaded", "latency_s": 0.0, "cost": 0.0}
        return {"text": json.dumps([{"title": "g", "severity": "MEDIUM", "line": 2}]), "cost": 0.001}

    def run_judge(uid, extra=None):  # the rerun judge agrees: still only the candidate found "g"
        judgements[uid], labels[uid] = first[uid], first_labels[uid]

    monkeypatch.setattr(me, "call", fake_call)
    result, _ = me.run_compare(object(), ("v2", "v3"), {"v2": inc, "v3": cand}, [inc, cand], {},
                               {("v2", "u1"): "p", ("v3", "u1"): "p"}, judgements, labels, first, first_labels,
                               run_judge, tmp_path, 1, {"u1": unit})
    assert result["status"] == "insufficient", result["reason"]
    assert result["rerun_failures"] == ["u1::v2"]
    rows = {r["arm"]: r for r in map(json.loads, (tmp_path / "raw_rerun.jsonl").read_text().splitlines())}
    assert rows["v2"]["failed"] is True and rows["v3"]["failed"] is False
    assert json.loads((tmp_path / prompt_gate.GATE_NAME).read_text())["status"] == "insufficient"
