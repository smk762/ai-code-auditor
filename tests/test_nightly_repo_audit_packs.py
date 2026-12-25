"""Batch mode's cache-only flag covers the per-repo pass and nothing after it."""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import pipelines.nightly_repo_audit as nightly
from auditor.locks import PipelineLock


@pytest.mark.parametrize("prev", [None, "0"])
def test_batch_mode_restores_cache_only_after_the_repo_pass(tmp_path: Path, monkeypatch, prev) -> None:
    import auditor.agent_pack
    import auditor.batch_review
    import auditor.class_packs
    import auditor.pack_classes
    import auditor.pack_gc
    import auditor.revalidate
    import auditor.structure
    import auditor.test_env_readiness
    import auditor.trust_eval
    import auditor.trust_metrics

    monkeypatch.setenv("AI_AUDIT_LLM_BATCH", "1")
    if prev is None:
        monkeypatch.delenv("AI_AUDIT_LLM_CACHE_ONLY", raising=False)
    else:
        monkeypatch.setenv("AI_AUDIT_LLM_CACHE_ONLY", prev)
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)

    repo = SimpleNamespace(name="r1")
    cfg = SimpleNamespace(
        log_level="INFO", log_file_path=None, output_dir=str(tmp_path), repos=[repo], auth_mode=False, auth_code_env=""
    )
    seen: dict[str, str | None] = {}

    def audit(repo, llm=None, unreviewed=None, lease_events=None):
        seen["repo_pass"] = os.environ.get("AI_AUDIT_LLM_CACHE_ONLY")
        if unreviewed is not None:
            unreviewed.add(f"/m/{repo.name}/src/missed.py")
        return [], []

    def classify(_out):
        seen["pack_classes"] = os.environ.get("AI_AUDIT_LLM_CACHE_ONLY")
        return {}

    noop = lambda *a, **k: None
    monkeypatch.setattr(nightly, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(nightly, "setup_logging", noop)
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: SimpleNamespace(health_check=lambda: (True, "")))
    monkeypatch.setattr(nightly, "get_settings", lambda: SimpleNamespace(llm_healthcheck_required=False))
    monkeypatch.setattr(nightly, "require_auth", noop)
    monkeypatch.setattr(nightly, "pipeline_lock", lambda *a, **k: contextlib.nullcontext(PipelineLock("repo-audit")))
    monkeypatch.setattr(nightly, "run_repo_audit", audit)
    monkeypatch.setattr(nightly, "head_commit", lambda *_: "abc")
    monkeypatch.setattr(nightly, "resolve_scan_root", lambda r: tmp_path)
    for name in (
        "record_run_start", "record_run_finish", "store_findings", "upsert_repo_run", "write_checkpoint",
        "write_nightly_repo_report", "write_security_report", "archive_reports", "write_run_metadata",
    ):
        monkeypatch.setattr(nightly, name, noop)
    monkeypatch.setattr(nightly, "record_run_finish", lambda meta, _p: seen.__setitem__("meta", meta))
    monkeypatch.setattr(auditor.batch_review, "prefetch_reviews", lambda repos: {})
    monkeypatch.setattr(auditor.agent_pack, "emit_packs_from_findings", lambda *a, **k: [])
    monkeypatch.setattr(auditor.pack_gc, "run_quietly", noop)
    monkeypatch.setattr(auditor.trust_metrics, "refresh_quietly", noop)
    monkeypatch.setattr(auditor.pack_classes, "run_quietly", classify)
    monkeypatch.setattr(auditor.class_packs, "run_quietly", noop)
    monkeypatch.setattr(auditor.structure, "run_quietly", noop)
    monkeypatch.setattr(auditor.test_env_readiness, "run_quietly", noop)
    monkeypatch.setattr(auditor.revalidate, "run_quietly", noop)
    monkeypatch.setattr(auditor.trust_eval, "evaluate_quietly", noop)

    nightly.run()

    assert seen["repo_pass"] == "1"
    assert seen["pack_classes"] == prev
    assert os.environ.get("AI_AUDIT_LLM_CACHE_ONLY") == prev
    # Files the pass couldn't review are on the run's record, so their silence isn't evidence.
    assert seen["meta"].extra["unreviewed_files"] == {"r1": ["src/missed.py"]}


def test_the_cycle_sync_writes_links_on_the_current_base(tmp_path: Path, monkeypatch) -> None:
    """The cycle sync's full rebuild repairs the index each night. Without the base it fell back to each pack's
    stored pack_url, which may name an old host."""
    import json

    from auditor.agent_pack import packs_dir, write_pack
    from tests.test_agent_pack import _mk_pack

    class Reached(Exception):
        """The step after the sync: the rest of the night isn't this test's."""

    def stop(*a, **k):
        raise Reached

    noop = lambda *a, **k: None
    cfg = SimpleNamespace(log_level="INFO", log_file_path=None, output_dir=str(tmp_path), repos=[], auth_mode=False,
                          auth_code_env="")
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", "https://audit.example")
    monkeypatch.setenv("AI_AUDIT_STRUCTURE_DECISIONS_PATH", str(tmp_path / "s.json"))
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_LLM_BATCH", raising=False)
    monkeypatch.setattr(nightly, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: SimpleNamespace(health_check=lambda: (True, "")))
    monkeypatch.setattr(nightly, "pipeline_lock", lambda *a, **k: contextlib.nullcontext(PipelineLock("repo-audit")))
    for name in (
        "setup_logging", "record_run_start", "record_run_finish", "store_findings", "upsert_repo_run",
        "write_checkpoint", "write_nightly_repo_report", "write_security_report", "archive_reports", "write_run_metadata",
    ):
        monkeypatch.setattr(nightly, name, noop)
    for step in ("pack_gc", "bombadil_nightly", "pack_classes", "class_packs", "test_env_readiness"):
        monkeypatch.setattr(f"auditor.{step}.run_quietly", noop)
    monkeypatch.setattr("auditor.finding_embeddings.refresh_after_emit", noop)
    monkeypatch.setattr("auditor.repo_readiness.run_quietly", lambda *a, **k: {"error": "not in this test"})
    monkeypatch.setattr("auditor.structure.run_quietly", lambda *a, **k: {"repos": 1})
    monkeypatch.setattr("auditor.night_start.packs_ready", noop)
    monkeypatch.setattr("auditor.revalidate.run_quietly", stop)
    pack = _mk_pack("pack-a")
    pack.repair["pack_url"] = "https://old.example/audit/packs/pack-a"
    write_pack(pack, tmp_path)

    with pytest.raises(Reached):
        nightly.run()

    [entry] = json.loads((packs_dir(tmp_path) / "INDEX.json").read_text(encoding="utf-8"))["packs"]
    assert entry["url"] == "https://audit.example/audit/packs/pack-a"


def test_auth_mode_on_refuses_a_nightly_run_without_an_admin_jwt(tmp_path: Path, monkeypatch) -> None:
    """With auth_mode on, an unset AI_AUDIT_AUTH_TOKEN must not skip the nightly's admin role check."""
    def past_auth():
        raise AssertionError("the run started without an admin JWT")

    cfg = SimpleNamespace(log_level="INFO", log_file_path=None, output_dir=str(tmp_path), repos=[],
                          auth_mode=True, auth_code_env="X")
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(nightly, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(nightly, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: SimpleNamespace(health_check=past_auth))
    monkeypatch.setattr(nightly, "get_settings", lambda: SimpleNamespace(llm_healthcheck_required=False))
    monkeypatch.setattr(nightly, "require_auth", lambda *a, **k: None)  # the auth code is right
    monkeypatch.setattr(nightly, "record_run_finish", lambda meta, _p: None)
    monkeypatch.setattr(nightly, "write_run_metadata", lambda meta, output_dir: None)
    with pytest.raises(PermissionError, match="admin JWT"):
        nightly.run()


def test_auth_mode_on_refuses_a_run_without_an_admin_jwt(tmp_path: Path, monkeypatch) -> None:
    """With auth_mode on, an unset AI_AUDIT_AUTH_TOKEN must not skip the admin role check (pipeline:repo-run)."""
    def past_auth(*a, **k):
        raise AssertionError("the run started without an admin JWT")

    noop = lambda *a, **k: None
    cfg = SimpleNamespace(log_level="INFO", log_file_path=None, output_dir=str(tmp_path), repos=[], auth_mode=True,
                          auth_code_env="X")
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(nightly, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(nightly, "setup_logging", noop)
    monkeypatch.setattr(nightly, "LLMClient", lambda *a, **k: SimpleNamespace(health_check=past_auth))
    monkeypatch.setattr(nightly, "get_settings", lambda: SimpleNamespace(llm_healthcheck_required=False))
    monkeypatch.setattr(nightly, "require_auth", noop)  # the auth code is right
    monkeypatch.setattr(nightly, "record_run_start", past_auth)
    for name in ("record_run_finish", "write_run_metadata", "archive_reports"):
        monkeypatch.setattr(nightly, name, noop)
    with pytest.raises(PermissionError, match="admin JWT"):  # was: the run went ahead
        nightly.run()
