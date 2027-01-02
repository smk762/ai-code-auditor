"""The night conductor rotates through every repo (conductor/rotation.py) instead of hunting the first few in
config order every night."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import conductor.session as cs
from conductor import rotation
from conductor.github_awareness import RepoAwareness
from conductor.missions import WorkerResult, WorkerTask
from conductor.rest_window import RestWindowConfig
from conductor.scanners import ScannerResult


def _repos(*names: str) -> list[SimpleNamespace]:
    return [SimpleNamespace(name=n, path=f"/m/{n}") for n in names]


def test_moved_or_never_hunted_repos_go_first_then_the_longest_unhunted():
    repos = _repos("a", "b", "c", "d", "e")
    state = {
        "a": {"hunted_at": "2026-12-03T01:00:00", "sha": "a1"},  # unchanged, hunted last night
        "b": {"hunted_at": "2026-11-20T01:00:00", "sha": "b1"},  # unchanged, hunted long ago
        "c": {"hunted_at": "2026-12-03T01:00:00", "sha": "c1"},  # moved since
        # d, e never hunted
    }
    heads = {"a": "a1", "b": "b1", "c": "c2", "d": "d1", "e": ""}
    assert [r.name for r in rotation.order(repos, state, heads)] == ["d", "e", "c", "b", "a"]


def test_a_head_git_cannot_read_orders_by_age_alone():
    repos = _repos("a", "b")
    state = {"a": {"hunted_at": "2026-12-03", "sha": "x"}, "b": {"hunted_at": "2026-12-01", "sha": "y"}}
    assert [r.name for r in rotation.order(repos, state, {})] == ["b", "a"]


def test_an_unreadable_record_reads_as_never_hunted(tmp_path: Path):
    p = rotation.state_path(tmp_path)
    p.parent.mkdir(parents=True)
    p.write_text("{not json", encoding="utf-8")
    assert rotation.load(tmp_path) == {}
    rotation.record(tmp_path, {"a": "s1"}, now=datetime(2026, 12, 4, tzinfo=timezone.utc))
    assert rotation.load(tmp_path) == {"a": {"hunted_at": "2026-12-04T00:00:00+00:00", "sha": "s1"}}


def _night(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, names: list[str], *, cap: int,
           cancel: set[str] = frozenset(), dry_run: bool = False) -> tuple[list[str], dict[str, Any]]:
    """One session over *names* (3 tasks a repo); returns the repos whose tasks were run and the status."""
    repos = [SimpleNamespace(name=n, path=str(tmp_path / "m" / n)) for n in names]
    for r in repos:
        Path(r.path).mkdir(parents=True, exist_ok=True)
    eco = SimpleNamespace(output_dir=str(tmp_path / "out"), repos=tuple(repos))
    cfg = RestWindowConfig(timezone="UTC", start=dtime(0, 30), end=dtime(6, 0), wrap_up_before_end_minutes=20,
                           inflight_grace_s=120, max_tasks_per_session=cap)
    ran: list[str] = []

    def _tasks(*, repo: str, repo_path: Path, **_k: Any) -> list[WorkerTask]:
        return [WorkerTask(id=f"{repo}-{m}", mission=m, title=m, repo=repo, repo_path=str(repo_path), prompt="p")
                for m in ("security", "bughunt", "refactor")]

    def _workers(pending: list[WorkerTask], **_k: Any) -> list[WorkerResult]:
        out = []
        for t in pending:
            if t.repo not in ran:
                ran.append(t.repo)
            summary = "cancelled before it started (time budget)" if t.repo in cancel else "ok"
            out.append(WorkerResult(task_id=t.id, status="FAILED" if t.repo in cancel else "COMPLETED",
                                    summary=summary))
        return out

    monkeypatch.setattr(cs, "load_ecosystem_config", lambda: eco)
    monkeypatch.setattr(cs, "load_rest_windows", lambda: cfg)
    monkeypatch.setattr(cs, "should_freeze_launches", lambda _r: False)
    monkeypatch.setattr(cs, "sync_mirrors", list)
    monkeypatch.setattr(cs.secret_sweep, "sweep", lambda _out, _disp: cs.secret_sweep.SweepResult())  # it clones
    monkeypatch.setattr(cs, "load_dispositions", dict)
    monkeypatch.setattr(cs, "fetch_repo_awareness", lambda _p, repo_slug="": RepoAwareness(repo="x"))
    scanned: list[str] = []
    monkeypatch.setattr(cs, "run_scanners",
                        lambda p, o: scanned.append(Path(o).name) or ScannerResult(Path(o), {}, [], "", {}))
    monkeypatch.setattr(cs, "filter_by_dispositions", lambda f, _d: f)
    monkeypatch.setattr(cs, "filter_findings_against_awareness", lambda f, _a: (f, []))
    monkeypatch.setattr(cs, "build_tasks_from_scanners", _tasks)
    monkeypatch.setattr(cs, "run_workers_parallel", _workers)
    monkeypatch.setattr(cs, "_refresh_pr_intel", lambda _o: None)
    monkeypatch.setattr(cs, "emit_packs_from_worker_results", lambda **_k: [])
    monkeypatch.setattr(cs, "wrap_up", lambda status, **_k: {"status": status.to_dict()})
    monkeypatch.setattr(rotation, "head_sha", lambda _p: "")
    status = cs.run_rest_session(force=True, dry_run=dry_run, enable_pr_review=False, enable_draft_prs=False,
                                 send_webhook=False, ingest_rag=False)["status"]
    # Past the cap a repo isn't even scanned (at most the one that didn't fit was).
    assert dry_run or (scanned[: len(ran)] == ran and len(scanned) <= len(ran) + 1)
    return ran, status


def test_every_repo_gets_its_turn_across_nights(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    names = ["r0", "r1", "r2", "r3", "r4"]
    clock = iter(datetime(2026, 12, 4, tzinfo=timezone.utc) + timedelta(days=i) for i in range(10))
    real_record = rotation.record
    monkeypatch.setattr(rotation, "record", lambda out, hunted, now=None: real_record(out, hunted, now=next(clock)))

    ran, status = _night(monkeypatch, tmp_path, names, cap=6)
    assert ran == ["r0", "r1"]
    assert status["worker_stats"]["repos_deferred"] == ["r2", "r3", "r4"]
    assert _night(monkeypatch, tmp_path, names, cap=6)[0] == ["r2", "r3"]
    assert _night(monkeypatch, tmp_path, names, cap=6)[0] == ["r4", "r0"]
    assert _night(monkeypatch, tmp_path, names, cap=6)[0] == ["r1", "r2"]


def test_a_repo_is_never_planned_by_halves(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    ran, status = _night(monkeypatch, tmp_path, ["r0", "r1", "r2"], cap=7)
    assert ran == ["r0", "r1"]
    assert status["worker_stats"]["tasks"] == 6
    assert status["worker_stats"]["repos_deferred"] == ["r2"]


def test_a_repo_cut_by_the_time_budget_or_a_dry_run_keeps_its_place(monkeypatch: pytest.MonkeyPatch,
                                                                    tmp_path: Path):
    _night(monkeypatch, tmp_path, ["r0", "r1", "r2"], cap=6, cancel={"r1"})
    assert set(rotation.load(tmp_path / "out")) == {"r0"}
    _night(monkeypatch, tmp_path, ["r0", "r1", "r2"], cap=6, dry_run=True)
    assert set(rotation.load(tmp_path / "out")) == {"r0"}
    assert _night(monkeypatch, tmp_path, ["r0", "r1", "r2"], cap=6)[0] == ["r1", "r2"]


def test_rotation_record_name_never_leaves_the_conductor_dir(tmp_path: Path) -> None:
    # pack-ai-code-auditor-bb9fdc89e4
    (tmp_path / "conductor").mkdir()
    (tmp_path / "secret.json").write_text('{"leaked": {"hunted_at": "t", "sha": "x"}}')
    assert rotation.load(tmp_path, "../secret.json") == {}
