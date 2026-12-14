"""scripts/fixer_eval_run.py: --up waits for the fixer proxy to be running (pack-ai-code-auditor-009a099471)."""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fixer_eval_run as fr  # noqa: E402


def _docker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, running: str) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd, **kw):
        calls.append(list(cmd))
        out = running if cmd[:2] == ["docker", "inspect"] else ""
        err = "KeyError: 'ANTHROPIC_API_KEY'" if cmd[:2] == ["docker", "logs"] else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=err)

    monkeypatch.setattr(fr.subprocess, "run", fake_run)
    monkeypatch.setattr(fr.time, "sleep", lambda s: None)
    monkeypatch.setattr(fr, "PROXY_KEY", tmp_path / "proxy.key")
    return calls


def _args(tmp_path: Path) -> argparse.Namespace:
    return argparse.Namespace(total_usd=1.0, run_usd=0.5, ledger=tmp_path / "ledger")


def test_up_refuses_a_proxy_that_died_at_startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _docker(monkeypatch, tmp_path, running="false\n")
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        fr.up(_args(tmp_path), "claude-opus-5-5")


def test_up_returns_once_the_proxy_stays_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _docker(monkeypatch, tmp_path, running="true\n")
    clock = iter(range(100))
    monkeypatch.setattr(fr.time, "monotonic", lambda: float(next(clock)))
    fr.up(_args(tmp_path), "claude-opus-5-5")
    assert sum(c[:2] == ["docker", "inspect"] for c in calls) >= 2  # polled through the settle window
