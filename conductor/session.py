"""Night conductor session loop: plan → workers → review → draft PRs → wrap-up."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor.agent_pack import (
    emit_packs_from_worker_results,
    pack_rag_ingest_enabled,
    stable_pack_id,
)
from auditor import trailers
from auditor.config import load_ecosystem_config
from conductor import rotation, secret_sweep
from conductor.code_review import review_draft_pr
from conductor.draft_pr import (
    PR_TITLE_CHARS,
    create_draft_pr,
    finding_to_pr_body,
    shorten,
)
from conductor.github_awareness import (
    RepoAwareness,
    fetch_repo_awareness,
    filter_findings_against_awareness,
    overlap_reason,
)
from conductor.mirrors import sync_mirrors
from conductor.missions import WorkerResult, WorkerTask, build_tasks_from_scanners
from conductor.publish import public_base_url
from conductor.rest_window import (
    load_rest_windows,
    next_window_start_label,
    should_freeze_launches,
)
from conductor.scanner_failures import previous_night_errors
from conductor.scanners import filter_by_dispositions, load_dispositions, run_scanners
from conductor.schemas import (
    DecisionNeeded,
    DraftPr,
    FindingsSummary,
    RestWindowInfo,
)
from conductor.workers import run_workers_parallel, write_worker_handoff
from conductor.wrapup import build_status, top_findings_from_worker_results, wrap_up

logger = logging.getLogger(__name__)


def conductor_agent() -> str:
    """The conductor's agent id (#61): its worker model, so a model change is a new agent that
    earns its autonomy again. It goes on each PR's commit and into ``decide``."""
    from auditor.trailers import agent_id
    from conductor.llm import load_conductor_models

    return agent_id("conductor", load_conductor_models().workers)


def _autonomy(repo: str, pack_id: str, file_path: str, title: str, output_dir: str | Path, agent: str,
              severity: str = ""):
    """Trust ranks' answer for this PR (#546), for this agent in the finding's risk tier (its *severity*). The
    pack's class, when the classifier has set one, counts toward whether the change is sensitive."""
    from auditor.autonomy import decide

    return decide(repo, _pack_class(output_dir, pack_id), agent=agent, severity=severity,
                  paths=[file_path], title=title, pack_titles=[title], output_dir=output_dir)


def _pack_class(output_dir: str | Path, pack_id: str) -> str:
    """The pack's class id, when the classifier has set one, else ""."""
    from auditor.agent_pack import load_pack

    cls = (((load_pack(output_dir, pack_id) or {}).get("governance") or {}).get("finding_class") or {})
    return str(cls.get("id") or "") if isinstance(cls, dict) else ""


@dataclass
class SessionState:
    run_id: str
    tasks_done: list[WorkerResult] = field(default_factory=list)
    draft_prs: list[DraftPr] = field(default_factory=list)
    draft_pr_by_pack: dict[str, str] = field(default_factory=dict)
    # (repo, finding id) -> real draft PR url, so a top finding links only its own PR.
    draft_pr_by_finding: dict[tuple[str, str], str] = field(default_factory=dict)
    decisions: list[DecisionNeeded] = field(default_factory=list)
    scanner_counts: dict[str, int] = field(default_factory=dict)
    # "repo: error" for each scanner run that failed or lacked a tool, so a night with no
    # scanner hits because nothing ran doesn't read as a clean one.
    scanner_errors: list[str] = field(default_factory=list)
    # Repos this session didn't reach (task cap); the rotation puts them first next time.
    repos_deferred: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    # Repos scanned for committed secrets and nothing else (conductor/secret_sweep.py)
    secret_scan_only: list[str] = field(default_factory=list)
    confirmed: int = 0
    dismissed: int = 0
    ended_reason: str = "completed"
    # PRs trust-gated autonomy held back at `report` (#61): {repo, title, scope, reason}
    autonomy_held: list[dict[str, str]] = field(default_factory=list)
    # Findings from a PARTIAL result: still packs, but no PR, since the worker said it couldn't finish
    # checking them (#154 was a guess from a worker that never saw the file): {repo, title, reason}
    unverified_held: list[dict[str, str]] = field(default_factory=list)


def run_rest_session(
    *,
    dry_run: bool = False,
    force: bool = False,
    output_dir: str | None = None,
    max_workers: int = 4,
    # Off by default: no conductor worker writes a patch, so every PR it opened held only a notes
    # file (argus-cull#155). A confirmed finding stays a pack, and the pack loop opens the PR with
    # a fix and its test.
    enable_draft_prs: bool = False,
    enable_pr_review: bool = True,
    send_webhook: bool = True,
    ingest_rag: bool = True,
) -> dict[str, Any]:
    """Primary entry: one rest-window conductor session."""
    cfg = load_ecosystem_config()
    rest = load_rest_windows()
    out = Path(output_dir or cfg.output_dir)
    run_id = f"rest-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    state = SessionState(run_id=run_id)

    if not force and should_freeze_launches(rest) and not dry_run:
        # Outside window or already in wrap-up — still allow explicit force/dry-run.
        logger.warning("Outside active launch window; use --force to run anyway")
        window = RestWindowInfo(
            start=rest.start.strftime("%H:%M"),
            end=rest.end.strftime("%H:%M"),
            timezone=rest.timezone,
        )
        status = build_status(
            run_id=run_id,
            ended_reason="time_budget",
            window=window,
            repos=[r.name for r in cfg.repos],
            scanner_counts={},
            findings=FindingsSummary(),
            draft_prs=[],
            decisions_needed=[
                DecisionNeeded(
                    id="outside-window",
                    summary="Rest session skipped: outside launch window (use --force).",
                )
            ],
            worker_stats={"tasks": 0, "completed": 0, "failed": 0, "escalated": 0},
            next_rest_window=next_window_start_label(rest),
            summary_one_liner="Rest session skipped: outside launch window.",
        )
        return wrap_up(
            status,
            output_dir=out,
            send_webhook=send_webhook,
            ingest_rag=ingest_rag,
        )

    # Auto-sync mirrors + checkout dev before scanning.
    logger.info("Syncing repo mirrors (branch=dev)…")
    sync_results = sync_mirrors()
    for sr in sync_results:
        if not sr.ok:
            logger.warning("mirror sync failed: %s — %s", sr.name, sr.error)

    dispositions = load_dispositions()
    pending_tasks: list[WorkerTask] = []
    awareness_by_repo: dict[str, RepoAwareness] = {}

    from auditor import suspension

    try:
        me = conductor_agent()
    except ValueError as exc:  # a model id that can't be an agent id: still attributed, to the tool
        logger.warning("conductor agent id: %s", exc)
        me = "conductor"
    # Rotation: moved or least recently hunted repos first, and planning stops at the task cap, so every
    # repo gets its turn instead of the first few in config order every night (conductor/rotation.py).
    heads = {r.name: rotation.head_sha(r.path) for r in cfg.repos}
    planned: dict[str, str] = {}
    ordered = rotation.order(cfg.repos, rotation.load(out), heads)
    for idx, repo in enumerate(ordered):
        if len(pending_tasks) >= rest.max_tasks_per_session:
            state.repos_deferred = [r.name for r in ordered[idx:]]
            break
        # The kill switch (#273): no missions in a repo a suspension covers whole for this agent.
        if sus := suspension.covering(repo.name, "", me, output_dir=out):
            logger.warning("%s: suspended (%s), no missions: %s", repo.name, sus["id"], sus["reason"])
            state.decisions.append(DecisionNeeded(id=f"suspended-{repo.name}", repo=repo.name,
                                                  summary=f"Autonomy suspended for {repo.name}: {sus['reason']}"))
            continue
        repo_path = Path(repo.path)
        if not repo_path.exists():
            logger.warning("repo path missing (configure local mirrors): %s", repo_path)
            state.decisions.append(
                DecisionNeeded(
                    id=f"missing-{repo.name}",
                    summary=f"Repo path missing for {repo.name}",
                    repo=repo.name,
                )
            )
            continue

        awareness = fetch_repo_awareness(repo_path, repo_slug=f"smk762/{repo.name}")
        awareness_by_repo[repo.name] = awareness

        scan_out = out / "security-out" / repo.name
        scan = run_scanners(repo_path, scan_out)
        for k, v in scan.counts.items():
            state.scanner_counts[k] = state.scanner_counts.get(k, 0) + v
        if scan.error:
            state.scanner_errors.append(f"{repo.name}: {scan.error}")
        kept = filter_by_dispositions(scan.findings, dispositions)
        kept, skipped_open = filter_findings_against_awareness(kept, awareness)
        state.dismissed += max(0, len(scan.findings) - len(kept))
        if skipped_open:
            logger.info(
                "%s: skipped %d findings covered by open PR/issue",
                repo.name,
                len(skipped_open),
            )
        tasks = build_tasks_from_scanners(
            repo=repo.name,
            repo_path=repo_path,
            scanner_findings=kept,
            max_tasks=rest.max_tasks_per_session,
            awareness_brief=awareness.brief(),
        )
        if pending_tasks and len(pending_tasks) + len(tasks) > rest.max_tasks_per_session:
            # Not this repo by halves: it waits whole for the next session, first in line.
            state.repos_deferred = [r.name for r in ordered[idx:]]
            break
        # Only a repo this session really scanned counts as reached (pack-ai-code-auditor-5f73224f64).
        state.repos.append(repo.name)
        pending_tasks.extend(tasks)
        planned[repo.name] = heads.get(repo.name, "")

    if not dry_run:
        # Repos scanned for committed secrets only: no model, no tasks, so outside the rotation and its cap.
        swept = secret_sweep.sweep(out, dispositions)
        state.secret_scan_only = swept.scanned
        state.scanner_counts["gitleaks"] = state.scanner_counts.get("gitleaks", 0) + swept.hits
        state.scanner_errors.extend(swept.errors)
        state.decisions.extend(swept.decisions)

    pending_tasks = pending_tasks[: rest.max_tasks_per_session]
    handoff_dir = out / "conductor" / run_id

    def _cancel() -> bool:
        # Same bypass as the launch gate above: a forced run or a dry-run ignores the window.
        return (not force) and (not dry_run) and should_freeze_launches(rest)

    # Conductor sits idle while workers run.
    results = run_workers_parallel(
        pending_tasks,
        max_workers=max_workers,
        dry_run=dry_run,
        should_cancel=_cancel,
        grace_s=rest.inflight_grace_s,
    )
    by_id = {r.task_id: r for r in results}
    if not dry_run:
        # A repo counts as hunted once every task of it ran; one cut by the time budget keeps its place.
        def _ran(t: WorkerTask) -> bool:
            r = by_id.get(t.id)
            return r is not None and not (r.summary or "").startswith("cancelled")

        rotation.record(out, {name: sha for name, sha in planned.items()
                              if all(_ran(t) for t in pending_tasks if t.repo == name)})
    agent = me
    for task in pending_tasks:
        result = by_id.get(task.id) or WorkerResult(task_id=task.id, status="FAILED", summary="missing")
        write_worker_handoff(task, result, handoff_dir)
        state.tasks_done.append(result)
        if result.status == "ESCALATE":
            # A time-budget stop stays the session's reason: later tasks are only bookkept.
            if state.ended_reason != "time_budget":
                state.ended_reason = "escalation"
            state.decisions.append(
                DecisionNeeded(
                    id=result.task_id,
                    summary=result.escalate_reason or result.summary or "Worker escalated",
                    repo=task.repo,
                )
            )
        confirmed_findings = [f for f in result.findings if isinstance(f, dict)]
        state.confirmed += len(confirmed_findings)

        if confirmed_findings and result.status == "PARTIAL":
            # A PARTIAL worker didn't finish checking: its findings go to packs, a PR needs COMPLETED.
            # Listed with or without --draft-prs, so the night page shows how many went unverified.
            state.unverified_held.append({
                "repo": task.repo, "title": str(confirmed_findings[0].get("title") or task.title)[:160],
                "reason": f"worker returned PARTIAL: {(result.summary or '')[:200]}"})
        if enable_draft_prs and confirmed_findings and result.status == "COMPLETED":
            if _cancel() and not force:
                # Out of time for new PRs only: every finished task still gets its
                # handoff, escalation and confirmed count above.
                state.ended_reason = "time_budget"
                continue
            top = confirmed_findings[0]
            awareness = awareness_by_repo.get(task.repo) or RepoAwareness(repo=task.repo)
            clash = overlap_reason(
                title=str(top.get("title") or ""),
                file_path=str(top.get("file") or top.get("file_path") or ""),
                awareness=awareness,
            )
            if clash:
                # Still confirmed (counted above), just no new PR: not also a dismissal.
                logger.info("skip draft PR for %s: %s", task.repo, clash)
                continue
            # Pack id is deterministic from finding fields; emit_packs later writes the file.
            pack_id = stable_pack_id(
                repo=task.repo,
                file_path=str(top.get("file") or top.get("file_path") or ""),
                title=str(top.get("title") or task.title),
                source=f"conductor-{task.mission}",
                run_id=run_id,
                finding_id=str(top.get("id") or ""),
            )
            title = shorten(str(top.get("title") or task.title), PR_TITLE_CHARS)
            gate = _autonomy(task.repo, pack_id, str(top.get("file") or top.get("file_path") or ""), title, out,
                             agent, str(top.get("severity") or ""))
            # the PR's title and commit subject: server-side facts, never the finding's title (#311), which the
            # body carries inside its fenced finding
            pr_title = trailers.pr_title(pack_ids=[pack_id], finding_class=_pack_class(out, pack_id),
                                         kind=task.mission, file_path=str(top.get("file") or top.get("file_path") or ""),
                                         repo=task.repo, verb="audit")
            if not gate.may_open_pr:
                # Still confirmed and still a pack; the unit is at `report` (an override or a suspension).
                logger.info("no PR for %s (%s): %s", task.repo, gate.scope, gate.reason)
                state.autonomy_held.append({"repo": task.repo, "title": title, "scope": gate.scope,
                                            "reason": gate.reason})
                continue
            body = finding_to_pr_body(top, result.summary, pack_id=pack_id, repo_path=str(task.repo_path),
                                      others=confirmed_findings[1:])
            pr_res = create_draft_pr(
                Path(task.repo_path),
                repo_name=task.repo,
                title=pr_title,
                body=body,
                slug=f"{task.mission}-{task.id[-6:]}",
                severity=str(top.get("severity") or "MEDIUM"),
                base_branch="dev",
                dry_run=dry_run,
                draft=True,  # a conductor PR carries a finding, not a validated fix: always a draft
                agent=agent,
            )
            if pr_res.draft:
                draft = pr_res.draft
                draft.autonomy = f"{gate.rank}: {gate.reason}"
                if enable_pr_review:
                    draft = review_draft_pr(
                        draft,
                        mission=task.mission,
                        repo_path=task.repo_path,
                        dry_run=dry_run,
                        skip=_cancel() and not force,
                    )
                state.draft_prs.append(draft)
                if draft.url and not dry_run:  # dry-run URLs are placeholders
                    state.draft_pr_by_pack[pack_id] = draft.url
                    # Keep the URL tied to this stable finding/pack, not its potentially duplicated title.
                    top["pack_id"] = pack_id
                    state.draft_pr_by_finding[(task.repo, pack_id)] = draft.url
            elif pr_res.error:
                state.decisions.append(
                    DecisionNeeded(
                        id=f"pr-{task.id}",
                        summary=f"Draft PR failed: {pr_res.error[:120]}",
                        repo=task.repo,
                    )
                )

    if _cancel() and state.ended_reason == "completed":
        state.ended_reason = "time_budget"

    worker_dicts = []
    for t in pending_tasks:
        r = by_id.get(t.id)
        if r:
            d = r.to_dict()
            d["repo"] = t.repo
            worker_dicts.append(d)

    findings = FindingsSummary(
        confirmed=state.confirmed,
        dismissed=state.dismissed,
        manual_review=len([d for d in state.decisions]),
        top=top_findings_from_worker_results(worker_dicts),
    )
    # Attach a PR url only to the finding that PR was opened for (never a dry-run placeholder).
    for tf in findings.top:
        url = state.draft_pr_by_finding.get((tf.repo, tf.finding_id or ""))
        if url:
            tf.pr_url = url

    window = RestWindowInfo(
        start=rest.start.strftime("%H:%M"),
        end=rest.end.strftime("%H:%M"),
        timezone=rest.timezone,
    )
    _refresh_pr_intel(out)
    status = build_status(
        run_id=run_id,
        ended_reason=state.ended_reason,
        window=window,
        repos=state.repos,
        scanner_counts=state.scanner_counts,
        findings=findings,
        draft_prs=state.draft_prs,
        decisions_needed=state.decisions,
        worker_stats={
            "tasks": len(state.tasks_done),
            "completed": sum(1 for r in state.tasks_done if r.status == "COMPLETED"),
            "failed": sum(1 for r in state.tasks_done if r.status == "FAILED"),
            "escalated": sum(1 for r in state.tasks_done if r.status == "ESCALATE"),
            "autonomy_held": state.autonomy_held,
            "unverified_held": state.unverified_held,
            "scanner_errors": list(state.scanner_errors),
            "repos_deferred": list(state.repos_deferred),
            "secret_scan_only": list(state.secret_scan_only),
        },
        next_rest_window=next_window_start_label(rest),
        scanner_errors=list(state.scanner_errors),
        previous_scanner_errors=previous_night_errors(out, run_id, rest.timezone),
    )

    packs = emit_packs_from_worker_results(
        output_dir=out,
        run_id=run_id,
        tasks=pending_tasks,
        results_by_id=by_id,
        # Only the pack the draft PR targets is in_progress (not every pack in the repo).
        draft_pr_by_pack=state.draft_pr_by_pack,
        public_base_url=public_base_url(),
        ingest_rag=pack_rag_ingest_enabled(ingest_rag),
    )
    logger.info("emitted %d agent coding packs for run %s", len(packs), run_id)

    wrapped = wrap_up(
        status,
        output_dir=out,
        send_webhook=send_webhook,
        ingest_rag=ingest_rag,
    )
    wrapped["agent_packs"] = {
        "count": len(packs),
        "ids": [p.work_item_id for p in packs],
        "index": "agent_packs/INDEX.json",
        "list_url": f"{public_base_url()}/audit/packs",
    }
    return wrapped


def _refresh_pr_intel(output_dir: str | Path) -> None:
    """Best-effort: fresh blocked-PR intel for the briefing (wrap_up reads the cache)."""
    from auditor.pr_intel import pr_intel_enabled, refresh

    if not pr_intel_enabled():
        return
    try:
        refresh(output_dir=output_dir)
    except Exception as exc:  # best-effort: the briefing falls back to the hourly cache
        logger.warning("pr intel refresh failed: %s", exc, exc_info=True)
