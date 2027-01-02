"""conductor.workers.run_workers_parallel: cancellation keeps finished work and gives every
task exactly one result."""

from __future__ import annotations

import threading
from typing import Any

import conductor.workers as w
from conductor.missions import WorkerResult, WorkerTask


def _task(tid: str) -> WorkerTask:
    return WorkerTask(id=tid, mission="bughunt", title=tid, repo="r", repo_path="/x", prompt="p")


def test_cancel_keeps_finished_results_and_records_cancelled_tasks(monkeypatch: Any) -> None:
    go = threading.Event()

    def worker(task: WorkerTask, *, dry_run: bool = False) -> WorkerResult:
        if task.id != "t1":
            go.wait(5)
        return WorkerResult(task_id=task.id, status="COMPLETED", summary=f"done {task.id}")

    def cancel() -> bool:
        # Let a worker that is already running finish shortly after the cancel lands.
        threading.Timer(0.3, go.set).start()
        return True

    monkeypatch.setattr(w, "run_worker", worker)
    results = w.run_workers_parallel([_task("t1"), _task("t2"), _task("t3")], max_workers=1,
                                     should_cancel=cancel)
    by_id = {r.task_id: r for r in results}

    assert sorted(r.task_id for r in results) == ["t1", "t2", "t3"]  # one result per task
    assert by_id["t1"].status == "COMPLETED"  # the worker whose completion triggered the cancel
    assert by_id["t3"].status == "FAILED" and "cancelled" in by_id["t3"].summary
    # t2 was either picked up before the cancel (kept) or never started (cancelled).
    assert by_id["t2"].status == "COMPLETED" or "cancelled" in by_id["t2"].summary


def test_running_workers_are_waited_for_and_kept(monkeypatch: Any) -> None:
    started = threading.Event()
    go = threading.Event()
    finished = threading.Event()
    waits: dict[str, bool] = {}  # each worker's wait: False when it timed out, so nobody released it
    running_at_cancel: list[bool] = []

    def worker(task: WorkerTask, *, dry_run: bool = False) -> WorkerResult:
        if task.id == "slow":
            started.set()
            waits["slow"] = go.wait(5)
            finished.set()
        else:
            waits["fast"] = started.wait(5)
        return WorkerResult(task_id=task.id, status="COMPLETED", summary="ok")

    def cancel() -> bool:
        running_at_cancel.append(started.is_set() and not finished.is_set())
        go.set()
        return True

    monkeypatch.setattr(w, "run_worker", worker)
    results = w.run_workers_parallel([_task("slow"), _task("fast")], max_workers=2, should_cancel=cancel)
    assert running_at_cancel == [True], "the cancel must land once, while the slow worker runs"
    assert waits == {"slow": True, "fast": True}, "the workers must run side by side, released by each other"
    assert {r.task_id: r.status for r in results} == {"slow": "COMPLETED", "fast": "COMPLETED"}


def test_without_cancel_every_result_is_returned(monkeypatch: Any) -> None:
    monkeypatch.setattr(w, "run_worker", lambda t, dry_run=False: WorkerResult(t.id, "COMPLETED", "ok"))
    results = w.run_workers_parallel([_task("a"), _task("b")], should_cancel=lambda: False)
    assert sorted(r.task_id for r in results) == ["a", "b"]


def test_a_worker_still_running_after_the_grace_is_cancelled_not_waited_for(monkeypatch: Any) -> None:
    """#529: the freeze gives running workers ``inflight_grace_s``, then the session wraps up without them."""
    import time

    release = threading.Event()

    def worker(task: WorkerTask, *, dry_run: bool = False) -> WorkerResult:
        if task.id == "stuck":
            release.wait(30)  # a model call that won't answer before the deadline
        return WorkerResult(task_id=task.id, status="COMPLETED", summary="ok")

    monkeypatch.setattr(w, "run_worker", worker)
    t0 = time.monotonic()
    try:
        results = w.run_workers_parallel([_task("stuck"), _task("fast")], max_workers=2,
                                         should_cancel=lambda: True, grace_s=0.3)
        elapsed = time.monotonic() - t0
    finally:
        release.set()
    by_id = {r.task_id: r for r in results}
    assert elapsed < 5, elapsed
    assert by_id["fast"].status == "COMPLETED"
    assert by_id["stuck"].status == "FAILED" and by_id["stuck"].summary.startswith("cancelled")


def test_a_worker_finishing_inside_the_grace_is_kept(monkeypatch: Any) -> None:
    started, go = threading.Event(), threading.Event()
    released: list[bool] = []

    def worker(task: WorkerTask, *, dry_run: bool = False) -> WorkerResult:
        if task.id == "slow":
            started.set()
            # True only if cancel() released this worker; a bare wait() timeout would still
            # let the worker return COMPLETED and slip past the status assertion below.
            released.append(go.wait(5))
        else:
            started.wait(5)
        return WorkerResult(task_id=task.id, status="COMPLETED", summary="ok")

    polls: list[bool] = []

    def cancel() -> bool:
        polls.append(True)
        threading.Timer(0.1, go.set).start()  # finishes well inside the grace
        return True

    monkeypatch.setattr(w, "run_worker", worker)
    try:
        results = w.run_workers_parallel([_task("slow"), _task("fast")], max_workers=2,
                                         should_cancel=cancel, grace_s=10)
    finally:
        go.set()  # never leave the worker thread parked if the cancel path never ran
    assert polls, "should_cancel was never polled: the cancel path was not exercised"
    assert released == [True], f"the slow worker was not released by the cancel: {released}"
    assert {r.task_id: r.status for r in results} == {"slow": "COMPLETED", "fast": "COMPLETED"}
