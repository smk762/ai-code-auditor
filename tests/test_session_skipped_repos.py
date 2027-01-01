"""pack-ai-code-auditor-5f73224f64: a repo this session never scanned — suspended, or its mirror path missing —
must not be reported as reached in the night's status."""

from __future__ import annotations

from datetime import time as dtime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import conductor.session as cs
from auditor import suspension
from conductor import rotation
from conductor.github_awareness import RepoAwareness
from conductor.missions import WorkerResult, WorkerTask
from conductor.rest_window import RestWindowConfig
from conductor.scanners import ScannerResult

REASON = "a reason of at least twenty characters"


def _night(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, names: list[str], *, missing: set[str],
           scan: Any = None) -> dict[str, Any]:
    """One session over *names*, with the mirror dirs of *missing* not created; returns the status."""
    repos = [SimpleNamespace(name=n, path=str(tmp_path / "m" / n)) for n in names]
    for r in repos:
        if r.name not in missing:
            Path(r.path).mkdir(parents=True, exist_ok=True)
    eco = SimpleNamespace(output_dir=str(tmp_path / "out"), repos=tuple(repos))
    cfg = RestWindowConfig(timezone="UTC", start=dtime(0, 30), end=dtime(6, 0), wrap_up_before_end_minutes=20,
                           inflight_grace_s=120, max_tasks_per_session=9)

    def _tasks(*, repo: str, repo_path: Path, **_k: Any) -> list[WorkerTask]:
        return [WorkerTask(id=f"{repo}-security", mission="security", title="security", repo=repo,
                           repo_path=str(repo_path), prompt="p")]

    def _workers(pending: list[WorkerTask], **_k: Any) -> list[WorkerResult]:
        return [WorkerResult(task_id=t.id, status="COMPLETED", summary="ok") for t in pending]

    monkeypatch.setattr(cs, "load_ecosystem_config", lambda: eco)
    monkeypatch.setattr(cs, "load_rest_windows", lambda: cfg)
    monkeypatch.setattr(cs, "should_freeze_launches", lambda _r: False)
    monkeypatch.setattr(cs, "sync_mirrors", list)
    monkeypatch.setattr(cs, "load_dispositions", dict)
    monkeypatch.setattr(cs, "fetch_repo_awareness", lambda _p, repo_slug="": RepoAwareness(repo="x"))
    monkeypatch.setattr(cs, "run_scanners",
                        scan or (lambda p, o: ScannerResult(Path(o), {}, [], "", {})))
    monkeypatch.setattr(cs, "filter_by_dispositions", lambda f, _d: f)
    monkeypatch.setattr(cs, "filter_findings_against_awareness", lambda f, _a: (f, []))
    monkeypatch.setattr(cs, "build_tasks_from_scanners", _tasks)
    monkeypatch.setattr(cs, "run_workers_parallel", _workers)
    # The briefing's PR-intel refresh is off: no cache to read, no network to reach.
    monkeypatch.setenv("AI_AUDIT_PR_INTEL", "0")
    monkeypatch.setattr(cs, "emit_packs_from_worker_results", lambda **_k: [])
    monkeypatch.setattr(cs, "wrap_up", lambda status, **_k: {"status": status.to_dict()})
    monkeypatch.setattr(rotation, "head_sha", lambda _p: "")
    return cs.run_rest_session(force=True, dry_run=True, enable_pr_review=False, enable_draft_prs=False,
                               send_webhook=False, ingest_rag=False)["status"]


def test_a_repo_whose_path_is_missing_is_not_reported_as_scanned(monkeypatch: pytest.MonkeyPatch,
                                                                 tmp_path: Path):
    status = _night(monkeypatch, tmp_path, ["r0", "r1"], missing={"r1"})
    assert status["repos"] == ["r0"]  # r1 was never scanned: its mirror path does not exist
    assert status["worker_stats"]["repos_deferred"] == []


def test_a_suspended_repo_is_not_reported_as_scanned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    suspension.suspend(reason=REASON, repo="r1", output_dir=tmp_path / "out")
    status = _night(monkeypatch, tmp_path, ["r0", "r1"], missing=set())
    assert status["repos"] == ["r0"]
    assert any(d["id"] == "suspended-r1" for d in status["decisions_needed"])


def test_a_refused_scanner_output_path_costs_that_repo_its_scan_not_the_night(monkeypatch: pytest.MonkeyPatch,
                                                                              tmp_path: Path):
    linked = tmp_path / "out" / "security-out" / "r0"
    linked.mkdir(parents=True)
    (linked / "run-scanners.log").symlink_to(tmp_path / "elsewhere.log")
    real = cs.run_scanners

    def _scan(path: Path, out: Path) -> ScannerResult:
        return real(path, out) if out.name == "r0" else ScannerResult(Path(out), {}, [], "", {})

    status = _night(monkeypatch, tmp_path, ["r0", "r1"], missing=set(), scan=_scan)
    assert status["repos"] == ["r0", "r1"]
    errors = status["worker_stats"]["scanner_errors"]
    assert len(errors) == 1 and errors[0].startswith("r0: run-scanners output refused")
    assert not (tmp_path / "elsewhere.log").exists()
