"""Recompute what the tag route and the ranks read, after the nightly pack loop and just before the nightly tags (#641).

The batch review's tail computes the trust metrics, cost efficiency, the comparisons, the trust ranks and the action
record at about 03:41, before the pack loop merges the night's PRs; ``ai-audit tag nightly`` at 09:30 judged harm from
that ``trust.json``, hours old. :func:`run` (``ai-audit trust recompute``) recomputes the same five, in the tail's
order, and nothing else. The pack loop's unit runs it when the loop ends (ExecStartPost) and the nightly tags' unit
runs it first (ExecStartPre), so a failed recompute stops the tags; the tag route also refuses on a trust report older
than ``tag.trust_max_age_hours`` whatever the timers do (``server_tag._fresh``).

It calls no model: every step reads local state (pack YAMLs, the findings DB, the mirrors, the ledger, the action
log) and, with a GitHub token, lists agent PRs from GitHub. It is idempotent: each step rewrites its report from those
inputs (a rank moves on the record, not on how often it is read); the trust and rank histories gain a row a run.

Unlike the batch review's tail, the trust metrics run strictly (``trust_metrics.refresh``): a refused or failed build
fails the run, and the ranks, which read it, are skipped rather than recomputed on the old report. The agent PR list
is re-listed from GitHub strictly too: with no token, or a listing that fails, the run fails rather than rebuild the
report on the cached list, which would date old PRs now (the tag route also reads the list's own ``prs_fetched_at``).
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STEPS = ("trust_metrics", "cost_efficiency", "comparisons", "autonomy", "action_record")


def _trust(out: Path) -> dict[str, Any]:
    from auditor import trust_metrics
    from auditor.merge_poll import github_token

    if not trust_metrics.trust_metrics_enabled():
        raise RuntimeError("AI_AUDIT_TRUST_METRICS is off: the trust report isn't recomputed")
    if not github_token():
        raise RuntimeError("no GitHub read token (GITHUB_TOKEN / GH_TOKEN): the agent PRs can't be re-listed, and "
                           "the cached list misses the night's merges")
    trust_metrics.refresh_prs(out)  # raises: never fall back to the cached list here
    return trust_metrics.refresh(out, refresh_github=False)["headline"]


def _quiet(module: str, fn: str = "refresh_quietly") -> Callable[[Path], dict[str, Any]]:
    """A step whose module already answers ``{"error": ...}`` rather than raise; looked up at call time."""
    def step(out: Path) -> dict[str, Any]:
        import importlib

        return getattr(importlib.import_module(module), fn)(out)
    return step


def run(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Run every step (:data:`STEPS`) and say what each did. ``failed`` names the steps that errored or were
    skipped; the run is a failure when it isn't empty."""
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    steps: dict[str, Any] = {}
    failed: list[str] = []
    try:
        steps["trust_metrics"] = _trust(out)
    except Exception as exc:  # noqa: BLE001 — reported, and the run fails: the tags must not read the old report
        logger.warning("trust recompute: trust metrics failed: %s", exc)
        steps["trust_metrics"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
        failed.append("trust_metrics")
    later: tuple[tuple[str, Callable[[Path], dict[str, Any]]], ...] = (
        ("cost_efficiency", _quiet("auditor.cost_efficiency")),
        ("comparisons", _quiet("auditor.comparison_report")),
        ("autonomy", _quiet("auditor.autonomy")),
        ("action_record", _quiet("auditor.usage_store")),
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
            "failed": failed, "ok": not failed}
