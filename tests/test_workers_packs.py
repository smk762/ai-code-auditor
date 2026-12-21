"""run_worker records setup failures as FAILED results instead of raising."""

from __future__ import annotations

from pathlib import Path

import pytest

from conductor import workers
from conductor.missions import WorkerResult, WorkerTask


def _task(mission: str = "bughunt") -> WorkerTask:
    return WorkerTask(id="t-1", mission=mission, title="t", repo="r", repo_path="/x", prompt="p")


def test_bad_model_config_is_a_failed_result(monkeypatch):
    def boom():
        raise ValueError("bad conductor config")

    monkeypatch.setattr(workers, "load_conductor_models", boom)
    result = workers.run_worker(_task())
    assert result.status == "FAILED"
    assert "bad conductor config" in (result.escalate_reason or "")


def test_unknown_mission_is_a_failed_result(monkeypatch):
    monkeypatch.setattr(workers, "completion", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    result = workers.run_worker(_task("no-such-mission"))
    assert result.status == "FAILED"
    assert result.task_id == "t-1"
    assert result.escalate_reason


def test_a_task_id_cannot_write_a_handoff_outside_the_directory(tmp_path: Path) -> None:
    """pack-ai-code-auditor-044af6b591: task.id is a path segment, not a path."""
    outside = tmp_path / "outside.json"
    task = WorkerTask(id="../outside", mission="bughunt", title="t", repo="r", repo_path="/x", prompt="p")
    result = WorkerResult(task_id=task.id, status="FAILED", summary="x")
    with pytest.raises(ValueError):
        workers.write_worker_handoff(task, result, tmp_path / "out")
    assert not outside.exists()
    kept = workers.write_worker_handoff(_task(), WorkerResult(task_id="t-1", status="FAILED", summary="x"),
                                        tmp_path / "out")
    assert kept == tmp_path / "out" / "t-1.json" and kept.is_file()
