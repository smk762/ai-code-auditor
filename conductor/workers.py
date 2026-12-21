"""Opus worker dispatch — conductor sits idle while workers run."""

from __future__ import annotations

import logging
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from pathlib import Path
from typing import Callable

from argus_cortex.fs import safe_join, safe_name

from conductor import hunter_loop
from conductor.llm import completion, load_conductor_models
from conductor.missions import WorkerResult, WorkerTask, parse_worker_json, system_for

logger = logging.getLogger(__name__)


def run_worker(
    task: WorkerTask,
    *,
    dry_run: bool = False,
    model: str | None = None,
    effort: str | None = None,
    lane: str = "conductor",
    note: str = "",
    tool_loop: bool | None = None,
) -> WorkerResult:
    """Run a single Opus worker for a task. Conductor must not do this work itself.

    A ``security`` or ``bughunt`` task runs the read-only tool loop (#210, :mod:`conductor.hunter_loop`) when
    its mission's flag is on (``tool_loop=None`` reads the config; the hunter eval forces each arm), in the
    loop's own ledger lane. Every other task, and those by default, is one ``completion()`` call.
    *model*, *effort*, *lane* and *note* override the configured worker and its ledger row (the eval's arms)."""
    if dry_run:
        return WorkerResult(
            task_id=task.id,
            status="COMPLETED",
            summary=f"[dry-run] {task.mission} skipped",
            findings=[],
        )
    try:
        # Config, mission and prompt setup sit inside the try so a bad model config
        # or unknown mission is recorded as FAILED for this task, not raised.
        if tool_loop is None:
            tool_loop = hunter_loop.loop_enabled(task.mission)
        if tool_loop and task.mission in hunter_loop.LOOP_MISSIONS:
            # The loop runs on the model it was measured on, unless the caller (the eval) names one.
            loop_model, loop_effort = hunter_loop.loop_model()
            return hunter_loop.run_tool_loop(
                task,
                model=model or loop_model or load_conductor_models().workers,
                effort=effort or loop_effort,
                note=note,
            )
        models = load_conductor_models()
        model = model or (models.pr_review if task.mission in ("pr_review",) else models.workers)
        messages = [
            {"role": "system", "content": system_for(task.mission)},
            {
                "role": "user",
                "content": (
                    f"Task id: {task.id}\nTitle: {task.title}\n"
                    f"Intensity: {task.intensity}\n\n{task.prompt}"
                ),
            },
        ]
        # Claude 5.x thinking counts toward max_tokens; 4096 can truncate the JSON reply.
        raw = completion(messages, model=model, max_tokens=16000, effort=effort, lane=lane,
                         note=note or f"{task.mission}:{task.id}", repo=task.repo)
        return parse_worker_json(raw, task.id)
    except Exception as exc:
        logger.exception("worker %s failed", task.id)
        return WorkerResult(
            task_id=task.id,
            status="FAILED",
            summary=str(exc),
            escalate_reason=str(exc),
        )


def run_workers_parallel(
    tasks: list[WorkerTask],
    *,
    max_workers: int = 4,
    dry_run: bool = False,
    should_cancel: Callable[[], bool] | None = None,
    grace_s: float | None = None,
) -> list[WorkerResult]:
    """Dispatch workers; returns as they complete. Cancel check between completions.

    Every task gets exactly one result. On cancellation, tasks that hadn't started are
    recorded as FAILED with a "cancelled" summary, and workers already running get *grace_s*
    seconds (``inflight_grace_s`` in ``config/rest_windows.yaml``; None waits for them all) to
    finish: their results are kept (the work is paid for). One still running after that is
    recorded as cancelled and the session goes on to wrap up. A model call can't be
    interrupted, so its thread runs to the end in the background: its spend still reaches the
    ledger, its result misses this session, and the repo keeps its place in the rotation."""
    if not tasks:
        return []
    results: list[WorkerResult] = []
    pool = ThreadPoolExecutor(max_workers=max_workers)
    try:
        futures: dict[Future[WorkerResult], WorkerTask] = {
            pool.submit(run_worker, t, dry_run=dry_run): t for t in tasks
        }
        recorded: set[Future[WorkerResult]] = set()
        cancelled = False
        for fut in as_completed(futures):
            results.append(_result_of(fut, futures[fut]))
            recorded.add(fut)
            if should_cancel and should_cancel():
                for pending in futures:
                    pending.cancel()
                cancelled = True
                break
        rest = [f for f in futures if f not in recorded]
        wait([f for f in rest if not f.cancelled()], timeout=grace_s if cancelled else None)
        for fut in rest:
            t = futures[fut]
            if fut.cancelled():
                results.append(WorkerResult(
                    task_id=t.id, status="FAILED", summary="cancelled before it started (time budget)",
                ))
            elif not fut.done():
                results.append(WorkerResult(
                    task_id=t.id, status="FAILED",
                    summary=f"cancelled: still running {grace_s:g}s after the freeze (time budget)",
                ))
            else:
                results.append(_result_of(fut, t))
    finally:
        # Never block on a worker past its grace: the wrap-up has a deadline.
        pool.shutdown(wait=False, cancel_futures=True)
    return results


def _result_of(fut: Future[WorkerResult], task: WorkerTask) -> WorkerResult:
    try:
        return fut.result()
    except Exception as exc:  # noqa: BLE001 — whatever a worker raised is that task's FAILED result
        return WorkerResult(task_id=task.id, status="FAILED", summary=str(exc))


def write_worker_handoff(task: WorkerTask, result: WorkerResult, out_dir: Path) -> Path:
    """The task's hand-off JSON; a tool-loop result's transcript (#210) goes beside the result, not in it."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = safe_join(out_dir, f"{safe_name(task.id, label='task id')}.json", label="worker handoff")
    import json

    payload: dict = {"task": {"id": task.id, "mission": task.mission, "title": task.title}, "result": result.to_dict()}
    if result.trace is not None:
        payload["transcript"] = result.trace
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return path
