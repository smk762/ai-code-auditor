"""The nightly after a batch prefetch: a unit the batch left out is a miss, never a sync model call.

The real pipeline, prefetch, repo pass, client and cache run here; only the Anthropic SDK is a fake, and its sync
endpoint answers, so a call that should not happen is counted, not hidden behind an error.
"""
from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import auditor.batch_review as br
import pipelines.nightly_repo_audit as nightly
from auditor import repo_auditor
from auditor.config import RepoConfig
from auditor.llm_client import LLMClient
from tests.test_batch_churn import _commit
from tests.test_llm_cache import _FakeBatches
from tests.test_nightly_repo_audit_batch4 import _harness
from tests.fake_sdk import FakeSDK

REPLY = '[{"title": "found", "severity": "LOW"}]'


class _Recorded(Exception):
    """The run is recorded: what follows (pack GC, metrics, GitHub lookups) isn't under test."""


def _run_night() -> None:
    with pytest.raises(_Recorded):
        nightly.run()


class _Sdk:
    """The Anthropic SDK: batches that end at once, and a live sync endpoint that records every call."""

    def __init__(self) -> None:
        self.batches = _FakeBatches(REPLY)
        self.sync: list[dict[str, Any]] = []

    def create(self, **params: Any) -> Any:
        self.sync.append(params)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=REPLY)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=100))


@pytest.fixture
def night(tmp_path: Path, cache_env: Path, monkeypatch, set_limits):
    """Four one-unit files: reviewed.py goes in the batch, noisy.py is still changing, costly.py doesn't fit the
    lane's budget, huge.py is over scan.max_unit_chars."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "dev", str(repo)], check=True)
    _commit(repo, {"reviewed.py": "r = 1\n", "costly.py": f'c = "{'x' * 6000}"\n', "huge.py": f'h = "{'y' * 9000}"\n',
                   "noisy.py": "n = 1\n"}, 200)
    _commit(repo, {"noisy.py": "n = 2\n"}, 30)
    _commit(repo, {"noisy.py": "n = 3\n"}, 2)
    import anthropic

    sdk = _Sdk()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: FakeSDK(SimpleNamespace(
        batches=sdk.batches, create=sdk.create)))
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-opus-5-5")
    monkeypatch.setattr(repo_auditor, "run_static_checks", lambda *a: [])
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    monkeypatch.setattr(repo_auditor, "build_repo_briefing", lambda *a, **k: "")
    seen = _harness(tmp_path, monkeypatch, repo_auditor.run_repo_audit)
    def recorded(*a: Any, **k: Any) -> None:
        raise _Recorded

    monkeypatch.setattr(nightly, "write_run_metadata", recorded)  # the last step of the run itself
    monkeypatch.setenv("AI_AUDIT_LLM_BATCH", "1")
    client = LLMClient()
    monkeypatch.setattr(client, "health_check", lambda: (True, ""))
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: client)
    cfg = nightly.load_ecosystem_config()
    cfg.repos = [RepoConfig(name="repo", path=str(repo))]
    set_limits({"scan.max_unit_chars": 8000})
    sizes = {c[4].file_path: c[1] for c in _candidates(cfg.repos)}
    cap = sizes[str(repo / "reviewed.py")] + sizes[str(repo / "costly.py")] / 2
    set_limits({"scan.max_unit_chars": 8000, "spend.lanes.audit_batch_usd": cap})
    return SimpleNamespace(sdk=sdk, seen=seen, client=client, set_limits=set_limits,
                           state=cache_env.with_name(br.DEFER_STATE))


def _candidates(repos: list[RepoConfig]) -> list[Any]:
    """What a night would price: (risky, usd, key, blocks, unit) for each unit, with the churn deferral off."""
    llm = LLMClient()
    out = []
    for r in repos:
        for f in br.scan_repo(r):
            for unit in br.extract_code_units(r.name, f):
                blocks = llm.build_prompt_blocks(unit, repo_path=r.path, ttl="1h")
                out.append((False, br.estimate_usd(llm.model, "".join(b["text"] for b in blocks),
                                                   br.output_tokens(llm.model)), "", blocks, unit))
    return out


def _batched(sdk: _Sdk, n: int) -> set[str]:
    """The files whose units are in the *n*-th batch sent."""
    text = json.dumps(sdk.batches.created[n])
    return {f for f in ("reviewed.py", "noisy.py", "costly.py", "huge.py") if f"{f}\\nSymbol:" in text}


def test_a_unit_the_batch_left_out_is_never_sent_and_is_offered_again(night) -> None:
    _run_night()

    assert _batched(night.sdk, 0) == {"reviewed.py"}
    assert night.sdk.sync == []  # on dev: three full-price calls, one per unit left out
    extra = night.seen["meta"].extra
    assert extra["unreviewed_files"] == {"repo": ["costly.py", "huge.py", "noisy.py"]}  # never "clean"
    assert [u.split("::")[0] for u in extra["oversize_units"]] == ["repo:huge.py"]
    assert {Path(f.file_path).name for f in night.seen["stored"]} == {"reviewed.py"}
    # nothing recorded for a unit that was left out
    assert night.client.cache._conn.execute("SELECT COUNT(*) FROM reviews").fetchone() == (1,)

    # A later night: money again, and noisy.py past its MAX_DEFER_DAYS. Both deferred units go in the batch.
    night.set_limits({"scan.max_unit_chars": 8000, "spend.lanes.audit_batch_usd": 100})
    night.state.write_text(json.dumps({k: v - br.MAX_DEFER_DAYS * 86400
                                       for k, v in json.loads(night.state.read_text()).items()}))
    _run_night()

    assert _batched(night.sdk, 1) == {"noisy.py", "costly.py"}
    assert night.sdk.sync == []
    extra = night.seen["meta"].extra
    assert extra["unreviewed_files"] == {"repo": ["huge.py"]}
    assert [u.split("::")[0] for u in extra["oversize_units"]] == ["repo:huge.py"]  # said every night


def test_the_client_is_live_again_after_the_pass_even_when_it_raises(night, monkeypatch) -> None:
    during: list[bool] = []

    def ensure_held() -> None:
        during.append(night.client.cache_only)
        raise RuntimeError("lock lost")

    monkeypatch.setattr(nightly, "pipeline_lock",
                        lambda *a, **k: contextlib.nullcontext(SimpleNamespace(ensure_held=ensure_held)))
    _run_night()
    assert night.seen["meta"].status == "failed"
    assert during == [True] and night.client.cache_only is False


def test_a_run_without_batch_still_calls_the_model(night, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_LLM_BATCH")
    _run_night()
    assert len(night.sdk.sync) == 4 and night.sdk.batches.created == []
