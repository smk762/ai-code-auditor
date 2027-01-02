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
from conductor import rotation, secret_sweep
from conductor.github_awareness import RepoAwareness
from conductor.missions import WorkerResult, WorkerTask
from conductor.rest_window import RestWindowConfig
from conductor.scanners import ScannerResult
from conductor.schemas import DecisionNeeded

REASON = "a reason of at least twenty characters"


def _night(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, names: list[str], *, missing: set[str],
           dry_run: bool = True) -> dict[str, Any]:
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
                        lambda p, o: ScannerResult(Path(o), {}, [], "", {}))
    monkeypatch.setattr(cs, "filter_by_dispositions", lambda f, _d: f)
    monkeypatch.setattr(cs, "filter_findings_against_awareness", lambda f, _a: (f, []))
    monkeypatch.setattr(cs, "build_tasks_from_scanners", _tasks)
    monkeypatch.setattr(cs, "run_workers_parallel", _workers)
    # The briefing's PR-intel refresh is off: no cache to read, no network to reach.
    monkeypatch.setenv("AI_AUDIT_PR_INTEL", "0")
    monkeypatch.setattr(cs, "emit_packs_from_worker_results", lambda **_k: [])
    monkeypatch.setattr(cs, "wrap_up", lambda status, **_k: {"status": status.to_dict()})
    monkeypatch.setattr(rotation, "head_sha", lambda _p: "")
    return cs.run_rest_session(force=True, dry_run=dry_run, enable_pr_review=False, enable_draft_prs=False,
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


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_night_reports_the_secret_sweep_and_a_dry_run_skips_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                                                 dry_run: bool):
    swept = secret_sweep.SweepResult(scanned=["demo"], errors=["two: gitleaks did not run: x"], hits=1,
                                     decisions=[DecisionNeeded(id="secret-demo", summary="s", repo="demo")])
    monkeypatch.setattr(secret_sweep, "sweep", lambda _out, _disp: swept)
    status = _night(monkeypatch, tmp_path, ["r0"], missing=set(), dry_run=dry_run)
    ran = not dry_run
    assert status["repos"] == ["r0"]  # a swept repo is not an audited one
    assert status["worker_stats"]["secret_scan_only"] == (["demo"] if ran else [])
    assert ("two: gitleaks did not run: x" in status["scanner_errors"]) is ran
    assert any(d["id"] == "secret-demo" for d in status["decisions_needed"]) is ran
