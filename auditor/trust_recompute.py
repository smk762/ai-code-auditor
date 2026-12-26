"""Recompute what the tag route and the ranks read, after the nightly pack loop and just before the nightly tags (#641).

The batch review's tail computes the trust metrics, cost efficiency, the comparisons, the trust ranks and the action
record at about 03:41, before the pack loop merges the night's PRs; ``ai-audit tag nightly`` at 09:30 judged harm from
that ``trust.json``, hours old. :func:`run` (``ai-audit trust recompute``) recomputes the same five, in the tail's
order, then the fix records (``auditor/fix_records.py``, #713), which only people read, and nothing else. The pack loop's unit runs it when the loop ends (ExecStartPost) and the nightly tags' unit
runs it first (ExecStartPre), so a recompute that fails one of :data:`BLOCKING` (the trust report, the ranks) stops
the tags; the tag route also refuses on a trust report older than ``tag.trust_max_age_hours`` whatever the timers do
(``server_tag._fresh``). This file is merge policy (``autonomy.POLICY_PATHS``).

It calls no model: every step reads local state (pack YAMLs, the findings DB, the mirrors, the ledger, the action
log) and, with a GitHub token, lists agent PRs from GitHub and fetches dev of the repos a tag grant covers. It is idempotent: each step rewrites its report from those
inputs (a rank moves on the record, not on how often it is read); the trust and rank histories gain a row a run.

Unlike the batch review's tail, the trust metrics run strictly (``trust_metrics.refresh``): a refused or failed build
fails the run, and the ranks, which read it, are skipped rather than recomputed on the old report. The agent PR list
is re-listed from GitHub strictly too: with no token, or a listing that fails, the run fails rather than rebuild the
report on the cached list, which would date old PRs now (the tag route also reads the list's own ``prs_fetched_at``).

A mirror's ``origin/dev`` is as old as the nightly sync, and reverts are read from it. So dev of every repo a live
tag grant covers is fetched first (:func:`dev_tips`: into ``validate_base``'s cache, never into the mirror) and the
build reads reverts at that tip; a granted repo whose dev can't be fetched fails the run, and so that night's tags
(#825). The whole run holds ``trust_metrics.build_lock``, as the batch review's tail does over the same five steps,
so two builds never overlap.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STEPS = ("trust_metrics", "cost_efficiency", "comparisons", "autonomy", "action_record", "fix_records")
# The steps whose failure fails the run, and so stops the nightly tags: the trust report the tag route judges harm
# from, and the ranks computed on it. The others are read by people and the API, never by a tag or a rank: a
# malformed comparisons file must not cost a night's tags (#825).
BLOCKING = ("trust_metrics", "autonomy")


def _trust(out: Path) -> dict[str, Any]:
    from auditor import trust_metrics
    from auditor.merge_poll import github_token

    if not trust_metrics.trust_metrics_enabled():
        raise RuntimeError("AI_AUDIT_TRUST_METRICS is off: the trust report isn't recomputed")
    if not github_token():
        raise RuntimeError("no GitHub read token (GITHUB_TOKEN / GH_TOKEN): the agent PRs can't be re-listed, and "
                           "the cached list misses the night's merges")
    tips = dev_tips(out)  # raises: a tag must not be judged on the mirror's older dev
    trust_metrics.refresh_prs(out)  # raises: never fall back to the cached list here
    return trust_metrics.refresh(out, refresh_github=False, dev_tips=tips)["headline"]


def dev_tips(out: Path) -> dict[str, tuple[Path, str]]:
    """Dev as it is on the forge now, for every repo a live tag grant covers: repo → (git dir, commit). Fetched
    into ``validate_base``'s cache repo, which borrows the mirror's objects; the mirror is not written. Raises
    when one can't be fetched: the build would read reverts from the mirror's dev, hours old."""
    from auditor import tag_grants, trust_metrics
    from auditor.merge_hook import merge_branch
    from auditor.validate_base import resolve_base

    paths = trust_metrics.mirror_paths()
    tips: dict[str, tuple[Path, str]] = {}
    failed: list[str] = []
    for repo in sorted({str(g["repo"]) for g in tag_grants.live(out)}):
        path = paths.get(repo)
        if path is None:
            failed.append(f"{repo}: no mirror")
            continue
        base = resolve_base(path, branch=merge_branch(), output_dir=out, fetch=True, force=True)
        if base.source == "fetched" and base.git_dir is not None and base.sha:
            tips[repo] = (base.git_dir, base.sha)
        else:
            failed.append(f"{repo}: {base.fetch_error or base.source}")
    if failed:
        # every failing repo is named: slicing the joined message dropped the tail, so an operator could not tell
        # which other tag-granted repos also lack a fresh dev tip (each entry is already bounded by its own fetch
        # error, ``validate_base`` caps that at 300 characters)
        raise RuntimeError("dev couldn't be fetched for a repo with a tag grant, so a revert since the nightly "
                           f"mirror sync can't be ruled out: {'; '.join(failed)}")
    return tips


def _quiet(module: str, fn: str = "refresh_quietly") -> Callable[[Path], dict[str, Any]]:
    """A step whose module already answers ``{"error": ...}`` rather than raise; looked up at call time."""
    def step(out: Path) -> dict[str, Any]:
        import importlib

        return getattr(importlib.import_module(module), fn)(out)
    return step


def run(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Run every step (:data:`STEPS`) and say what each did. ``failed`` names the steps that errored or were
    skipped, ``blocking`` those of them in :data:`BLOCKING`; the run is a failure (``ok`` false) when that isn't
    empty."""
    from auditor import trust_metrics

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    with trust_metrics.build_lock(out):
        return _run(out)


def _run(out: Path) -> dict[str, Any]:
    from auditor import trust_metrics

    steps: dict[str, Any] = {}
    failed: list[str] = []
    try:
        steps["trust_metrics"] = _trust(out)
    except Exception as exc:  # noqa: BLE001 — reported, and the run fails: the tags must not read the old report
        logger.warning("trust recompute: trust metrics failed: %s", exc)
        steps["trust_metrics"] = {"error": f"{type(exc).__name__}: {exc}"[:trust_metrics.ERROR_CHARS]}
        failed.append("trust_metrics")
    later: tuple[tuple[str, Callable[[Path], dict[str, Any]]], ...] = (
        ("cost_efficiency", _quiet("auditor.cost_efficiency")),
        ("comparisons", _quiet("auditor.comparison_report")),
        ("autonomy", _quiet("auditor.autonomy")),
        ("action_record", _quiet("auditor.usage_store")),
        ("fix_records", _quiet("auditor.fix_records")),  # information only (#713): no other step reads it
    )
    for name, step in later:
        if name == "autonomy" and failed[:1] == ["trust_metrics"]:
            steps[name] = {"skipped": "the trust metrics failed: the ranks keep the last report's"}
            failed.append(name)
            continue
        try:
            got = step(out)
        except Exception as exc:  # noqa: BLE001 — every step runs; the failure is reported
            got = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        steps[name] = got
        if isinstance(got, dict) and got.get("error"):
            failed.append(name)
    return {"at": datetime.now(UTC).isoformat(timespec="seconds"), "output_dir": str(out), "steps": steps,
            "failed": failed, "blocking": [s for s in failed if s in BLOCKING],
            "ok": not any(s in BLOCKING for s in failed)}
