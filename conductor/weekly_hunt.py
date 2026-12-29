"""Weekly bughunt pass (``ai-audit hunt-weekly``, the ``ai-audit-hunt-weekly`` timer).

The nightly conductor runs the bughunt tool loop on Sonnet over the rotation (``conductor/rotation.py``). The
2026-12-04 trial found the loop on Opus 5.5 finds about 4.6x as many real bugs per task at about 5.7x the cost.
So once a week, this pass runs a stronger model, or a mix of them, over the repos that changed most.

Repos: the ``repos`` with the most commits on ``origin/dev`` in the last ``days``. Ties, and repos with no change,
go to the one this pass reached longest ago (``<output_dir>/conductor/weekly_rotation.json``). A repo the
autonomy kill switch suspends is skipped, as in the nightly session.

Each task is ``conductor.missions.bughunt_task`` run through ``conductor.hunter_loop.run_tool_loop`` with:
- the weekly model and effort (``jobs.weekly_hunt`` in ``config/models.yaml``; ``AI_AUDIT_WEEKLY_HUNT_MODEL`` /
  ``_EFFORT`` go before it). With a mix, each task goes to one model: one that has had the fewest tasks so far
  (``job_models.deal_in_turn``, counted from this pass's own log), so every model hunts once before any hunts twice. A
  repo that hasn't opted in to outside models goes to a Claude model. A model whose provider is out (credit
  spent, no key, offline: ``auditor/model_outage.py``) before it answered a turn passes its task to another
  (``job_models.delegate``), and the log and the packs say so. The turn is still counted as its own. A task that a budget
  of ours stopped before its first turn waits (``deferred`` in the log): its repo goes to the same model when it is next
  hunted (:func:`_waiting`), on the turn already counted. A task that fails
  any other way stays failed, and its repo keeps its place for the next week. Six tasks a week rank nothing for months;
- a larger turn budget, because Opus ran out of turns on 4 of 7 trial tasks;
- its own ledger lane, ``hunter_weekly``, so it can't eat the nightly loop's budget.

Its findings become packs like the nightly ones. Before that, each finding is checked against the packs already
open for its repo: the same file within ``KNOWN_LINES`` lines counts as *known*, anything else as *new*. The
run's line in ``<output_dir>/conductor/weekly_hunt.jsonl`` carries the cost, new and known counts, and new
findings per dollar: the metric that says whether the pass is worth its spend
(harness change ``manual:weekly_hunt.new_per_usd``). Mirrors are only read.
"""

from __future__ import annotations

import json
import logging
import subprocess
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor.repo_paths import rel_path
from auditor.textio import read_text_lenient
from conductor import hunter_loop, rotation
from conductor.missions import WorkerResult, WorkerTask, bughunt_task

logger = logging.getLogger(__name__)

LANE = "hunter_weekly"
ROTATION = "weekly_rotation.json"
LOG = "weekly_hunt.jsonl"
DEFAULT_REPOS = 6
DEFAULT_DAYS = 7
MAX_TURNS = 20
MAX_TOOL_BYTES = 160_000
KNOWN_LINES = 10


def commits_since(repo_path: str | Path, days: int) -> int:
    """Commits on ``origin/dev`` in the last *days*; 0 when git can't say."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), "rev-list", "--count", f"--since={days}.days", "origin/dev"],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    try:
        return int(res.stdout.strip()) if res.returncode == 0 else 0
    except ValueError:
        return 0


def pick(repos: list[Any], changes: dict[str, int], state: dict[str, dict[str, str]], n: int) -> list[Any]:
    """The *n* repos with the most change; ties and unchanged repos by the longest since this pass reached them."""
    def key(pair: tuple[int, Any]) -> tuple[int, str, int]:
        i, r = pair
        return (-changes.get(r.name, 0), str((state.get(r.name) or {}).get("hunted_at") or ""), i)

    return [r for _, r in sorted(enumerate(repos), key=key)][:max(0, n)]


def known_or_new(finding: dict[str, Any], repo: str, index: list[dict[str, Any]]) -> str:
    """``known`` when an open pack of *repo* is on the same file within ``KNOWN_LINES`` lines, else ``new``."""
    path = rel_path(repo, finding.get("file") or finding.get("file_path") or "")
    try:
        line = int(finding.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    for e in index:
        if e.get("repo") != repo or str(e.get("status") or "open") not in ("open", "claimed", "in_progress"):
            continue
        if not path or rel_path(repo, e.get("file_path") or "") != path:  # most of the index has absolute paths
            continue
        try:
            other = int(e.get("line") or 0)
        except (TypeError, ValueError):
            other = 0
        if not line or not other or abs(line - other) <= KNOWN_LINES:
            return "known"
    return "new"


def _index(output_dir: Path) -> list[dict[str, Any]]:
    from auditor.agent_pack import index_path

    try:
        data = json.loads(index_path(output_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # ValueError covers bad JSON and bad UTF-8
        return []
    items = data.get("packs") if isinstance(data, dict) else data
    # A number, bool, or other non-list (top-level or under "packs") is malformed, not an index.
    if not isinstance(items, list):
        return []
    return [e for e in items if isinstance(e, dict)]


def _deals(output_dir: Path, mix: str) -> list[dict[str, Any]]:
    """Every task *mix* dealt so far, from the pass's log, oldest first."""
    deals: list[dict[str, Any]] = []
    try:
        lines = read_text_lenient(output_dir / "conductor" / LOG).splitlines()
    except FileNotFoundError:
        return deals
    for line in lines:
        try:
            run = json.loads(line)
        except ValueError:
            continue
        if not isinstance(run, dict) or run.get("mix") != mix:
            continue
        deals += run.get("deals") or []
    return deals


def _turns(output_dir: Path, mix: str) -> dict[str, int]:
    """How many tasks each model of *mix* was dealt. One that failed, waits or was passed on counts, once: a model that
    is down would otherwise fall behind and be dealt most of a later week."""
    return dict(Counter(d["first"] for d in _deals(output_dir, mix) if not d.get("again")))


def _waiting(output_dir: Path, mix: str) -> dict[str, str]:
    """{repo: the model its last task still waits for}, because a budget of ours stopped it."""
    last = {d.get("repo"): d for d in _deals(output_dir, mix)}
    return {repo: d["first"] for repo, d in last.items() if repo and d.get("deferred")}


def run_weekly(*, dry_run: bool = False, output_dir: str | Path | None = None, repos: int = DEFAULT_REPOS,
               days: int = DEFAULT_DAYS, emit: Any = None) -> dict[str, Any]:
    """One weekly pass. *emit* replaces the pack writing (tests)."""
    from auditor import job_models, suspension
    from auditor.agent_pack import emit_packs_from_worker_results
    from auditor.config import load_ecosystem_config
    from conductor.publish import public_base_url
    from conductor.session import conductor_agent
    from conductor.workers import write_worker_handoff

    cfg = load_ecosystem_config()
    out = Path(output_dir or cfg.output_dir)
    run_id = f"weekly-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    runs = job_models.plan("weekly_hunt")
    budget = hunter_loop.LoopBudget(max_turns=MAX_TURNS, max_tool_bytes=MAX_TOOL_BYTES)

    try:
        agent = conductor_agent()
    except ValueError:
        agent = "conductor"
    live = []
    for r in cfg.repos:
        if not Path(r.path).exists():
            continue
        if sus := suspension.covering(r.name, "", agent, output_dir=out):
            logger.warning("%s: suspended (%s), no weekly hunt", r.name, sus["id"])
            continue
        live.append(r)
    changes = {r.name: commits_since(r.path, days) for r in live}
    chosen = pick(live, changes, rotation.load(out, ROTATION), repos)
    tasks: list[WorkerTask] = [bughunt_task(repo=r.name, repo_path=Path(r.path)) for r in chosen]
    blocks: dict[str, Any] = {}
    deals: list[dict[str, Any]] = []
    if runs.mix:
        blocks = {t.id: job_models.repo_block(t.repo) for t in tasks}
        waiting = _waiting(out, runs.mix.name)
        model_of = {t.id: m for t in tasks
                    if (m := waiting.get(t.repo)) and m in runs.models and not blocks[t.id](m)}
        again = set(model_of)
        fresh = [t for t in tasks if t.id not in again]
        dealt = job_models.deal_in_turn(runs.mix, [(f"{run_id}:{t.id}", blocks[t.id]) for t in fresh],
                                        _turns(out, runs.mix.name))
        model_of |= {t.id: d.model for t, d in zip(fresh, dealt, strict=True)}
        deals = [{"task": t.id, "repo": t.repo, "first": model_of[t.id], "model": model_of[t.id], "reason": "",
                  "opted_in": not any(blocks[t.id](m) for m in runs.models), **({"again": True} if t.id in again else {})}
                 for t in tasks]
    else:
        model_of = {t.id: runs.model for t in tasks}
    summary: dict[str, Any] = {"run_id": run_id, "model": runs.model.split("/", 1)[-1], "effort": runs.effort,
                               "source": runs.source, "pinned_by": runs.pinned_by,
                               "mix": runs.mix.name if runs.mix else "", "deals": deals,
                               "dry_run": dry_run, "repos": [r.name for r in chosen],
                               "changes": {r.name: changes.get(r.name, 0) for r in chosen}}
    if runs.pinned_by:
        logger.warning("weekly hunt: %s", runs)
    if dry_run:
        return summary

    is_out: dict[str, str] = {}  # the models found out during this pass, and why
    over: set[str] = set()  # the models a budget of ours stopped: they take nothing on
    waits: dict[str, str] = {}  # per task, the budget of ours it waits for
    discarded: dict[str, float] = {}  # per task, what the runs cost whose result another model's run replaced

    def hunt(task: WorkerTask) -> WorkerResult:
        res, first = None, model_of[task.id]
        while True:
            model = model_of[task.id]
            if model not in is_out:
                if res is not None:  # a model went out mid-run: its result is dropped, what it spent is not
                    discarded[task.id] = discarded.get(task.id, 0.0) + float((res.trace or {}).get("cost_usd") or 0.0)
                res = hunter_loop.run_tool_loop(task, model=model, effort=runs.effort, budget=budget, lane=LANE,
                                                note=f"weekly:{run_id}:{task.id}")
                if runs.mix and (limit := (res.trace or {}).get("over_limit")):
                    over.add(model)
                    logger.warning("weekly hunt: %s is over a budget of ours: %s", model, limit)
                    if model == first:
                        waits[task.id] = limit
                        res.summary = f"waits for {model}, over a budget of ours: {limit}"
                        return res
                elif not runs.mix or not (why := (res.trace or {}).get("out")):
                    return res
                else:
                    is_out[model] = why
                    logger.warning("weekly hunt: %s is %s: %s", model, why, res.summary)
            taker = job_models.delegate(runs.mix, f"{run_id}:{task.id}",
                                        lambda m: m not in is_out and m not in over and not blocks[task.id](m)) if runs.mix else None
            if taker is None:
                model_of[task.id] = first
                msg = f"{first} is {is_out[first]}, and no other model is left that may see this repo"
                if res is None or res.status != "FAILED":
                    return WorkerResult(
                        task_id=task.id,
                        status="FAILED",
                        summary=f"{res.summary}; {msg}" if res and res.summary else msg,
                        trace=res.trace if res is not None else None,
                    )
                return res
            model_of[task.id] = taker

    index = _index(out)
    results: dict[str, WorkerResult] = {}
    counts = {"findings": 0, "new": 0, "known": 0}
    cost = 0.0
    hunted: dict[str, str] = {}
    handoffs = out / "conductor" / run_id
    for task in tasks:
        try:
            res = hunt(task)
        except Exception as exc:  # one repo's failure is recorded, the pass goes on
            logger.warning("weekly hunt: task %s failed: %s", task.id, exc, exc_info=True)
            res = WorkerResult(task_id=task.id, status="FAILED", summary=str(exc)[:500])
        results[task.id] = res
        for d in deals:
            if d["task"] != task.id:
                continue
            d["model"] = model_of[task.id]
            if task.id in waits:
                d["deferred"] = waits[task.id]
            if d["model"] != d["first"]:
                d["reason"] = is_out[d["first"]]
            if res.trace is not None:  # the packs name the model that found them, and its deal
                res.trace.update({"mix": summary["mix"], **{k: d[k] for k in ("first", "reason", "opted_in")}})
                d["cost_usd"] = res.trace.get("cost_usd")
        write_worker_handoff(task, res, handoffs)
        cost += float(((getattr(res, "trace", None) or {}).get("cost_usd")) or 0.0) + discarded.get(task.id, 0.0)
        for f in res.findings or []:
            if isinstance(f, dict):
                counts["findings"] += 1
                counts[known_or_new(f, task.repo, index)] += 1
        if res.status in ("COMPLETED", "PARTIAL") and model_of[task.id] not in is_out:
            hunted[task.repo] = rotation.head_sha(task.repo_path)
    (emit or emit_packs_from_worker_results)(output_dir=out, run_id=run_id, tasks=tasks, results_by_id=results,
                                             public_base_url=public_base_url())
    rotation.record(out, hunted, name=ROTATION)
    summary.update(counts, cost_usd=round(cost, 4),
                   statuses={t.id: results[t.id].status for t in tasks},
                   new_per_usd=round(counts["new"] / cost, 2) if cost else None)
    log = out / "conductor" / LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(summary, sort_keys=True) + "\n")
    return summary
