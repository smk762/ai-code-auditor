"""Weekly Opus bughunt pass (``ai-audit hunt-weekly``, the ``ai-audit-hunt-weekly`` timer).

The nightly conductor runs the bughunt tool loop on Sonnet over the rotation (``conductor/rotation.py``). The
2026-12-04 trial found the loop on Opus 5.5 finds about 4.6x as many real bugs per task at about 5.7x the cost.
So once a week, this pass runs it on Opus over the repos that changed most.

Repos: the ``repos`` with the most commits on ``origin/dev`` in the last ``days``. Ties, and repos with no change,
go to the one this pass reached longest ago (``<output_dir>/conductor/weekly_rotation.json``). A repo the
autonomy kill switch suspends is skipped, as in the nightly session.

Each task is ``conductor.missions.bughunt_task`` run through ``conductor.hunter_loop.run_tool_loop`` with:
- the weekly model and effort (``AI_AUDIT_WEEKLY_HUNT_MODEL`` / ``_EFFORT``, default Opus 5.6 @ medium);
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
import os
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from conductor import hunter_loop, rotation
from conductor.missions import WorkerResult, WorkerTask, bughunt_task

logger = logging.getLogger(__name__)

LANE = "hunter_weekly"
ROTATION = "weekly_rotation.json"
LOG = "weekly_hunt.jsonl"
DEFAULT_MODEL = "anthropic/claude-opus-5-6"
DEFAULT_EFFORT = "medium"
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
    path = str(finding.get("file") or finding.get("file_path") or "").lstrip("./")
    try:
        line = int(finding.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    for e in index:
        if e.get("repo") != repo or str(e.get("status") or "open") not in ("open", "claimed", "in_progress"):
            continue
        if str(e.get("file_path") or "").lstrip("./") != path or not path:
            continue
        try:
            other = int(e.get("line") or 0)
        except (TypeError, ValueError):
            other = 0
        if not line or not other or abs(line - other) <= KNOWN_LINES:
            return "known"
    return "new"


def _index(output_dir: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads((output_dir / "INDEX.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    items = data.get("packs") if isinstance(data, dict) else data
    # A number, bool, or other non-list (top-level or under "packs") is malformed, not an index.
    if not isinstance(items, list):
        return []
    return [e for e in items if isinstance(e, dict)]


def run_weekly(*, dry_run: bool = False, output_dir: str | Path | None = None, repos: int = DEFAULT_REPOS,
               days: int = DEFAULT_DAYS, run_task: Any = None, emit: Any = None) -> dict[str, Any]:
    """One weekly pass. *run_task* and *emit* replace the loop and pack writing (tests)."""
    from auditor import suspension
    from auditor.agent_pack import emit_packs_from_worker_results
    from auditor.config import load_ecosystem_config
    from conductor.publish import public_base_url
    from conductor.session import conductor_agent
    from conductor.workers import write_worker_handoff

    cfg = load_ecosystem_config()
    out = Path(output_dir or cfg.output_dir)
    run_id = f"weekly-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    model = os.getenv("AI_AUDIT_WEEKLY_HUNT_MODEL") or DEFAULT_MODEL
    effort = os.getenv("AI_AUDIT_WEEKLY_HUNT_EFFORT") or DEFAULT_EFFORT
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
    summary: dict[str, Any] = {"run_id": run_id, "model": model.split("/", 1)[-1], "effort": effort,
                               "dry_run": dry_run, "repos": [r.name for r in chosen],
                               "changes": {r.name: changes.get(r.name, 0) for r in chosen}}
    if dry_run:
        return summary

    def _loop(task: WorkerTask) -> WorkerResult:
        return hunter_loop.run_tool_loop(task, model=model, effort=effort, budget=budget, lane=LANE,
                                         note=f"weekly:{run_id}:{task.id}")

    run_task = run_task or _loop
    index = _index(out)
    results: dict[str, WorkerResult] = {}
    counts = {"findings": 0, "new": 0, "known": 0}
    cost = 0.0
    hunted: dict[str, str] = {}
    handoffs = out / "conductor" / run_id
    for task in tasks:
        try:
            res = run_task(task)
        except Exception as exc:  # one repo's failure is recorded, the pass goes on
            logger.warning("weekly hunt: task %s failed: %s", task.id, exc, exc_info=True)
            res = WorkerResult(task_id=task.id, status="FAILED", summary=str(exc)[:500])
        results[task.id] = res
        write_worker_handoff(task, res, handoffs)
        cost += float(((getattr(res, "trace", None) or {}).get("cost_usd")) or 0.0)
        for f in res.findings or []:
            if isinstance(f, dict):
                counts["findings"] += 1
                counts[known_or_new(f, task.repo, index)] += 1
        if res.status in ("COMPLETED", "PARTIAL"):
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
