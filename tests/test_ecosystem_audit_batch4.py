"""Resumed ecosystem runs keep earlier repos; cleanup never masks the original failure."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import pipelines.ecosystem_audit as eco


def test_resumed_run_keeps_repos_finished_before_the_resume(tmp_path, monkeypatch) -> None:
    from auditor.runtime import RunMetadata

    for name in ("done", "todo"):
        (tmp_path / name / ".git").mkdir(parents=True)
    files = {n: [str(tmp_path / n / "a.py")] for n in ("done", "todo")}
    monkeypatch.setattr(eco, "scan_repo", lambda repo: files[repo.name])
    monkeypatch.setattr(eco, "extract_code_units", lambda repo_name, fp: [f"{repo_name}:a"])
    monkeypatch.setattr(eco, "upsert_repo_run", lambda *a, **k: None)
    monkeypatch.setattr(eco, "write_checkpoint", lambda *a, **k: None)
    monkeypatch.setattr(eco, "record_run_progress", lambda meta: None)

    meta = RunMetadata.start("ecosystem-audit")
    units: list = []
    roots: dict = {}
    repo_files: dict = {}
    repos = [SimpleNamespace(name="done"), SimpleNamespace(name="todo")]
    eco._scan_and_extract(repos, meta, {"done"}, units, roots, repo_files)
    # Before: "done" was skipped and so dropped from the graph, embeddings and reports.
    assert units == ["done:a", "todo:a"]
    assert set(repo_files) == {"done", "todo"}
    assert meta.scanned_repos == ["done", "todo"] and meta.scanned_files == 2


def test_cleanup_failure_neither_masks_the_error_nor_leaks_the_graph(tmp_path, monkeypatch) -> None:
    events: list[str] = []

    class Graph:
        def __init__(self, path):
            pass

        def close(self):
            events.append("graph.close")

    def finish(meta, pipeline):
        raise ConnectionError("db down")

    cfg = SimpleNamespace(log_level="INFO", log_file_path="", output_dir=str(tmp_path), repos=[],
                          graph_db_path=str(tmp_path / "g.db"), auth_mode=False, auth_code_env="")
    monkeypatch.setattr(eco, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(eco, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(eco, "load_architecture_rules", dict)
    monkeypatch.setattr(eco, "GraphBuilder", Graph)
    monkeypatch.setattr(eco, "record_run_progress", lambda meta: None)
    monkeypatch.setattr(eco, "get_settings", lambda: SimpleNamespace())

    def broken_auth(*a, **k):
        raise PermissionError("bad auth code")

    monkeypatch.setattr(eco, "require_auth", broken_auth)
    monkeypatch.setattr(eco, "record_run_finish", finish)
    monkeypatch.setattr(eco, "write_run_metadata", lambda meta, output_dir: events.append("metadata"))
    with pytest.raises(PermissionError, match="bad auth code"):  # was ConnectionError
        eco.run()
    assert events == ["graph.close", "metadata"]


def test_a_lock_lost_during_the_scan_stops_the_run_before_the_graph_stage(tmp_path, monkeypatch) -> None:
    import contextlib

    from auditor.locks import LockLostError, PipelineLock

    lock = PipelineLock("ecosystem-audit")
    events: list[str] = []

    class Graph:
        def __init__(self, path):
            pass

        def upsert_code_units(self, units):
            events.append("graph.upsert")

        def close(self):
            pass

    def scan(repos, meta, completed, units, roots, files):
        events.append("scan")
        lock.lost.set()  # the heartbeat saw the key expire or another run take it, mid-scan

    cfg = SimpleNamespace(log_level="INFO", log_file_path="", output_dir=str(tmp_path), repos=[],
                          graph_db_path=str(tmp_path / "g.db"), auth_mode=False, auth_code_env="")
    finished: list = []
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_RESUME_RUN_ID", raising=False)
    monkeypatch.setattr(eco, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(eco, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(eco, "load_architecture_rules", dict)
    monkeypatch.setattr(eco, "GraphBuilder", Graph)
    monkeypatch.setattr(eco, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(eco, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(eco, "record_run_start", lambda *a, **k: None)
    monkeypatch.setattr(eco, "record_run_progress", lambda meta: None)
    tokens: list[str] = []
    monkeypatch.setenv("AI_AUDIT_RUN_ID", "eco-from-api")
    monkeypatch.setenv("AI_AUDIT_API_PID", "4242")
    tied: list[int] = []
    monkeypatch.setattr(eco, "end_with_parent", tied.append)
    monkeypatch.setattr(eco, "pipeline_lock",
                        lambda *a, **k: (tokens.append(k["token"]), contextlib.nullcontext(lock))[1])
    monkeypatch.setattr(eco, "_scan_and_extract", scan)
    monkeypatch.setattr(eco, "record_run_finish", lambda meta, pipeline: finished.append(meta.status))
    monkeypatch.setattr(eco, "write_run_metadata", lambda meta, output_dir: None)
    with pytest.raises(LockLostError):
        eco.run()
    # Without the stage check the graph and embedding stage ran on with no exclusivity.
    assert events == ["scan"]
    assert finished == ["failed"]
    assert tied == [4242]  # it ends when the API that started it does
    assert tokens == ["eco-from-api"]  # the API frees a killed run's lock by its run id (locks.release_lock)


def test_auth_mode_on_refuses_a_run_without_an_admin_jwt(tmp_path, monkeypatch) -> None:
    """With auth_mode on, an unset AI_AUDIT_AUTH_TOKEN must not skip the admin role check."""
    class Graph:
        def __init__(self, path):
            pass

        def close(self):
            pass

    def past_auth(*a, **k):
        raise AssertionError("the run started without an admin JWT")

    cfg = SimpleNamespace(log_level="INFO", log_file_path="", output_dir=str(tmp_path), repos=[],
                          graph_db_path=str(tmp_path / "g.db"), auth_mode=True, auth_code_env="X")
    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(eco, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(eco, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(eco, "load_architecture_rules", dict)
    monkeypatch.setattr(eco, "GraphBuilder", Graph)
    monkeypatch.setattr(eco, "get_settings", lambda: SimpleNamespace())
    monkeypatch.setattr(eco, "require_auth", lambda *a, **k: None)  # the auth code is right
    monkeypatch.setattr(eco, "record_run_start", past_auth)
    monkeypatch.setattr(eco, "record_run_progress", lambda meta: None)
    monkeypatch.setattr(eco, "record_run_finish", lambda meta, pipeline: None)
    monkeypatch.setattr(eco, "write_run_metadata", lambda meta, output_dir: None)
    with pytest.raises(PermissionError, match="admin JWT"):  # was: the run went ahead
        eco.run()
