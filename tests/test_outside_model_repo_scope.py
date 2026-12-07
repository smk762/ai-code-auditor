"""Repro through modules that exist without the guard: an OpenAI/xAI scan provider or conductor model used to send
a repo's code with no repo scope. Now a repo without ``allow_outside_models: true`` is refused before any call.
The full rule is in tests/test_model_scope.py."""
from __future__ import annotations

import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import auditor.config as config_mod
import conductor.llm as cl
from auditor.config import ModelProviderConfig
from auditor.contracts import CodeUnit
from auditor.llm_client import LLMClient


@pytest.fixture
def private_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    p = tmp_path / "ecosystem.yaml"
    p.write_text(f"repos:\n  - name: argus-private\n    path: {tmp_path / 'r'}\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "config_path", lambda name, *a, **kw: p)
    return "argus-private"


def test_an_outside_scan_provider_never_sends_a_repo_that_did_not_opt_in(private_repo: str, monkeypatch) -> None:
    c = LLMClient(provider_config=ModelProviderConfig(provider="openai", model="gpt-4o",
                                                      endpoint="https://api.openai.com/v1/chat/completions"))
    sent: list[Any] = []
    monkeypatch.setattr(c, "_do_generate", lambda payload, headers: sent.append(payload) or "[]")
    unit = CodeUnit(id="u", repo=private_repo, file_path="a.py", symbol="f", kind="function", language="python",
                    start_line=1, end_line=2, raw_text="SECRET = 1\n")
    with pytest.raises(PermissionError, match=private_repo):
        c.analyze_code(unit)
    assert sent == []


def test_an_outside_conductor_model_never_sends_a_repo_that_did_not_opt_in(private_repo: str, monkeypatch) -> None:
    calls: list[str] = []
    mod = ModuleType("litellm")
    mod.completion = lambda **kw: calls.append(kw["model"]) or SimpleNamespace(  # type: ignore[attr-defined]
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}"))],
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1))
    monkeypatch.setitem(sys.modules, "litellm", mod)
    monkeypatch.setattr(cl, "get_ledger", lambda: SimpleNamespace(check=lambda *a: None, record=lambda *a, **k: None))
    with pytest.raises(PermissionError):
        cl.completion([{"role": "user", "content": "SECRET = 1"}], model="xai/grok-4.7", repo=private_repo)
    assert calls == []
