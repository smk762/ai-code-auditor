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


def test_every_eval_call_is_recorded_in_the_ledger_and_checked_against_its_caps(tmp_path: Path, monkeypatch) -> None:
    """The 2026-12-01 and 12-03 prompt trials ($24.71) never reached the ledger, so they slipped past the total
    cap and every spend view. Each call is now checked first and recorded in the ``eval`` lane."""
    from types import SimpleNamespace

    from auditor import spend_ledger

    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    monkeypatch.setenv("AI_AUDIT_BUDGET_TOTAL_USD", "100")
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
    monkeypatch.setenv("AI_AUDIT_BUDGET_TOTAL_USD", "0.000001")  # the total is spent: no call is made
    refused = me.call(client, arm, "review this", 1000)
    assert "BudgetExceeded" in refused["error"] and len(calls) == 1
