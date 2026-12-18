"""Caller-supplied LLMClient is used directly (briefing scoped per call, state preserved)."""
from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pytest
import requests

import auditor.llm_client as llm_mod
import auditor.repo_auditor as repo_auditor
from auditor.config import ModelProviderConfig, RepoConfig
from auditor.contracts import CodeUnit, Finding
from auditor.gpu_lease import LeaseGrant
from auditor.llm_client import LLMClient


def _make_repo(tmp_path: Path, name: str, filename: str = "app.py") -> tuple[RepoConfig, Path]:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    file_path = root / filename
    file_path.write_text("def hello():\n    return 1\n", encoding="utf-8")
    return RepoConfig(name=name, path=str(root)), file_path


class _SpyLLM(LLMClient):
    """Subclass of LLMClient that records prompts passed to generate()."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(
            provider_config=ModelProviderConfig(
                provider="ollama",
                model="qwen2.5-coder:32b",
                endpoint="http://ollama:11434/api/generate",
            ),
            **kw,
        )
        self.cache = None
        self.prompts: list[str] = []

    def generate(self, prompt: str | list[dict[str, Any]], *, repo: str | None = None) -> str:
        text = "".join(b["text"] for b in prompt) if isinstance(prompt, list) else prompt
        self.prompts.append(text)
        return super().generate(prompt, repo=repo)


class _FakeResp:
    def __init__(self, answer: str) -> None:
        self._answer = answer

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict[str, Any]:
        return {"response": self._answer}


@pytest.fixture(autouse=True)
def _stub_external_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(repo_auditor, "run_static_checks", lambda *a, **k: [])
    monkeypatch.setattr(llm_mod, "build_file_briefing", lambda **kw: "")

    @contextlib.contextmanager
    def fake_lease(model: str, *, kind: str, caller: str, endpoint: str):
        yield LeaseGrant(endpoint=endpoint, node="jarrah", state="granted")

    monkeypatch.setattr(llm_mod, "ollama_lease", fake_lease)


def test_injected_llm_client_is_used_and_populates_its_own_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, file_path = _make_repo(tmp_path, "r1")
    monkeypatch.setattr(repo_auditor, "build_repo_briefing", lambda name, *a, **k: f"BRIEFING:{name}")
    monkeypatch.setattr(requests, "post", lambda *a, **k: _FakeResp("[]"))

    client = _SpyLLM()
    client.cache_only = True
    out_unreviewed: set[str] = set()
    out_leases: list[dict[str, Any]] = []

    repo_auditor.run_repo_audit(repo, llm=client, unreviewed=out_unreviewed, lease_events=out_leases)

    # Caller's cache_only=True was honoured (no live generate call), and caller's own state was populated.
    assert client.prompts == []
    assert client.unreviewed_files == {str(file_path)}
    assert out_unreviewed == {str(file_path)}

    # Run a second pass with cache_only=False to verify subclass generate() and lease_events propagation.
    client.cache_only = False
    out_unreviewed_2: set[str] = set()
    out_leases_2: list[dict[str, Any]] = []
    repo_auditor.run_repo_audit(repo, llm=client, unreviewed=out_unreviewed_2, lease_events=out_leases_2)

    assert len(client.prompts) == 1
    assert "BRIEFING:r1" in client.prompts[0]
    assert out_unreviewed_2 == set()
    assert client.unreviewed_files == {str(file_path)}
    assert len(client.lease_events) == 1
    assert out_leases_2 == [{"caller": "r1", "kind": "repo-audit", "state": "granted", "node": "jarrah"}]


def test_injected_llm_does_not_bleed_briefing_or_out_params_across_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo1, file1 = _make_repo(tmp_path, "r1", "a.py")
    repo2, file2 = _make_repo(tmp_path, "r2", "b.py")
    monkeypatch.setattr(repo_auditor, "build_repo_briefing", lambda name, *a, **k: f"BRIEFING:{name}")
    # Return empty answer so both files are recorded in unreviewed_files while still taking a GPU lease.
    monkeypatch.setattr(requests, "post", lambda *a, **k: _FakeResp(""))

    client = _SpyLLM()

    u1: set[str] = set()
    l1: list[dict[str, Any]] = []
    repo_auditor.run_repo_audit(repo1, llm=client, unreviewed=u1, lease_events=l1)

    u2: set[str] = set()
    l2: list[dict[str, Any]] = []
    repo_auditor.run_repo_audit(repo2, llm=client, unreviewed=u2, lease_events=l2)

    assert len(client.prompts) == 2
    assert "BRIEFING:r1" in client.prompts[0] and "BRIEFING:r2" not in client.prompts[0]
    assert "BRIEFING:r2" in client.prompts[1] and "BRIEFING:r1" not in client.prompts[1]

    # Briefing was restored after the calls returned.
    unit = CodeUnit(
        id="u",
        repo="r1",
        file_path=str(file1),
        symbol="hello",
        kind="function",
        language="python",
        start_line=1,
        end_line=2,
        raw_text="def hello():\n    return 1\n",
    )
    after_prompt = client.build_prompt(unit, repo_path=str(tmp_path / "r1"))
    assert "BRIEFING:r1" not in after_prompt
    assert "BRIEFING:r2" not in after_prompt

    # Out-params contain only each call's own results, while the injected client keeps all of them.
    assert u1 == {str(file1)}
    assert u2 == {str(file2)}
    assert client.unreviewed_files == {str(file1), str(file2)}
    assert [e["caller"] for e in l1] == ["r1"]
    assert [e["caller"] for e in l2] == ["r2"]
    assert [e["caller"] for e in client.lease_events] == ["r1", "r2"]


def test_injected_test_double_without_provider_config_is_used_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, file_path = _make_repo(tmp_path, "r1")
    monkeypatch.setattr(repo_auditor, "build_repo_briefing", lambda *a, **k: "")

    class FakeLLM:
        def __init__(self) -> None:
            self.unreviewed_files: set[str] = set()
            self.lease_events: list[dict[str, Any]] = []
            self.seen_units: list[str] = []

        @contextlib.contextmanager
        def gpu_lease(self, caller: str):
            self.lease_events.append({"caller": caller, "state": "granted"})
            yield

        def analyze_code(self, unit: CodeUnit, repo_path: str = "") -> list[Finding]:
            self.seen_units.append(unit.file_path)
            self.unreviewed_files.add(unit.file_path)
            return []

        def report_gpu_progress(self, *a: Any, **k: Any) -> None:
            pass

    fake = FakeLLM()
    out_unreviewed: set[str] = set()
    out_leases: list[dict[str, Any]] = []
    repo_auditor.run_repo_audit(repo, llm=fake, unreviewed=out_unreviewed, lease_events=out_leases)

    assert fake.seen_units == [str(file_path)]
    assert fake.unreviewed_files == {str(file_path)}
    assert out_unreviewed == {str(file_path)}
    assert fake.lease_events == [{"caller": "r1", "state": "granted"}]
    assert out_leases == [{"caller": "r1", "state": "granted"}]
