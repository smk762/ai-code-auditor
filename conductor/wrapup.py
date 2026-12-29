"""Rest-session wrap-up: atomic publish, webhook, slim RAG ingest."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor import secret_screen
from conductor.briefing import build_briefing
from conductor.publish import latest_urls, publish_status
from conductor.scanner_failures import describe, repeated_scanners
from conductor.schemas import (
    _SEV_RANK,
    DecisionNeeded,
    DraftPr,
    FindingsSummary,
    MithrandirStatus,
    RestWindowInfo,
    TopFinding,
)
from conductor.webhook import (
    default_expires_at,
    notify_extra_targets,
    notify_mithrandir,
)

logger = logging.getLogger(__name__)


def build_status(
    *,
    run_id: str,
    ended_reason: str,
    window: RestWindowInfo,
    repos: list[str],
    scanner_counts: dict[str, int],
    findings: FindingsSummary,
    draft_prs: list[DraftPr],
    decisions_needed: list[DecisionNeeded],
    worker_stats: dict[str, Any],
    cost_usd_est: float = 0.0,
    next_rest_window: str = "",
    summary_one_liner: str | None = None,
    scanner_errors: list[str] | None = None,
    previous_scanner_errors: list[str] | None = None,
) -> MithrandirStatus:
    """*previous_scanner_errors*: the night before's (``scanner_failures.previous_night_errors``); None when unknown."""
    json_url, md_url = latest_urls()
    if scanner_errors is None:
        scanner_errors = [str(e) for e in (worker_stats or {}).get("scanner_errors") or []]
    repeated = repeated_scanners(scanner_errors, previous_scanner_errors)
    one = summary_one_liner or _default_one_liner(ended_reason, findings, draft_prs, decisions_needed,
                                                  scanner_errors, repeated)
    status = MithrandirStatus(
        run_id=run_id,
        generated_at=datetime.now(timezone.utc).isoformat(),
        ended_reason=ended_reason,  # type: ignore[arg-type]
        summary_one_liner=one,
        speakable=True,
        latest_url=json_url,
        latest_md_url=md_url,
        window=window,
        repos=repos,
        scanner_counts=scanner_counts,
        findings=findings,
        draft_prs=draft_prs,
        decisions_needed=decisions_needed,
        worker_stats=worker_stats,
        cost_usd_est=cost_usd_est,
        next_rest_window=next_rest_window,
        scanner_errors=list(scanner_errors),
        scanner_repeated=repeated,
    )
    # Set here, not only in the webhook payload, so LATEST.json says the same: mithrandir also polls that file, and a
    # copy without the expiry would replace the pushed one.
    status.expires_at = default_expires_at(requires_ack=bool(status.requires_ack))
    return status


def _default_one_liner(
    ended_reason: str,
    findings: FindingsSummary,
    draft_prs: list[DraftPr],
    decisions: list[DecisionNeeded],
    scanner_errors: list[str] | None = None,
    scanner_repeated: list[str] | None = None,
) -> str:
    parts = [
        f"Rest {ended_reason}: {findings.confirmed} confirmed, {len(draft_prs)} draft PRs",
    ]
    if scanner_errors and not scanner_repeated:
        # A scanner's silence is not a clean result: say the scan is incomplete.
        parts.append(f"static scan incomplete ({len(scanner_errors)} scanner error(s))")
    if decisions:
        parts.append(f"{len(decisions)} decision(s)")
    line = ", ".join(parts)
    if scanner_repeated:
        # The warning's reason leads, so the 120-character cut never takes it.
        line = f"{describe(scanner_repeated, scanner_errors or [])}: static scan incomplete. {line}"
    return line[:120]


def wrap_up(
    status: MithrandirStatus,
    *,
    output_dir: str | Path = "reports",
    send_webhook: bool = True,
    ingest_rag: bool = True,
) -> dict[str, Any]:
    if not status.pr_brief:
        status.pr_brief = _cached_pr_brief(output_dir)
    md, speakable = build_briefing(status)
    status.speakable = speakable
    status.body_md = md
    published = publish_status(status, md, output_dir=output_dir)

    webhook_result: dict[str, Any] = {"sent": False, "skipped": True}
    extra_webhooks: list[dict[str, Any]] = []
    if send_webhook:
        webhook_result = notify_mithrandir(status=published.status)
        extra_webhooks = notify_extra_targets(status=published.status)

    rag_result: dict[str, Any] = {"ingested": False, "skipped": True}
    if ingest_rag:
        rag_result = ingest_latest_to_rag(published.status, md)

    return {
        "json_path": str(published.json_path),
        "md_path": str(published.md_path),
        "status": published.status,
        "webhook": webhook_result,
        "webhooks": extra_webhooks,
        "rag": rag_result,
    }


def _cached_pr_brief(output_dir: str | Path) -> str:
    """Spoken blocked-PR summary from the PR-intel cache, if it is under 6 hours old."""
    from auditor.pr_intel import load_report, pr_intel_enabled

    if not pr_intel_enabled():
        return ""
    report = load_report(output_dir, max_age_h=6)
    return str((report or {}).get("spoken") or "")


def ingest_latest_to_rag(status: dict[str, Any], body_md: str) -> dict[str, Any]:
    """Ingest LATEST.md + short JSON summary only — not full SARIF.

    Embeddings use the Ollama that rag-ingest's ``OLLAMA_BASE_URL`` names (see ``.env.example``).
    """
    import json

    from auditor.rag_client import post_documents

    short = {
        "event_id": status.get("event_id"),
        "run_id": status.get("run_id"),
        "severity": status.get("severity"),
        "requires_ack": status.get("requires_ack"),
        "summary_one_liner": status.get("summary_one_liner"),
        "ended_reason": status.get("ended_reason"),
        "findings": status.get("findings"),
        "draft_prs": [
            {"repo": p.get("repo"), "url": p.get("url"), "action": p.get("action")}
            for p in (status.get("draft_prs") or [])
        ],
    }
    text = body_md.strip() + "\n\n---\n" + json.dumps(short, indent=2)
    # A missing or null run_id must not give every such run the same id (and overwrite it).
    doc_key = status.get("run_id") or status.get("event_id") or f"unknown-{uuid.uuid4().hex[:12]}"
    doc = {"id": f"auditor-rest-{doc_key}",
           "title": f"Night conductor: {status.get('summary_one_liner') or status.get('run_id') or ''}", "text": text}
    r = post_documents([doc], tags=["kind:mithrandir_latest"])
    return {k: v for k, v in r.items() if k in ("ingested", "skipped", "status_code", "error")}


def top_findings_from_worker_results(results: list[dict[str, Any]], limit: int = 3) -> list[TopFinding]:
    """The *limit* most severe findings across all workers (CRITICAL first; ties keep the
    order they were found in)."""
    tops: list[TopFinding] = []
    for r in results:
        for f in r.get("findings") or []:
            if not isinstance(f, dict):
                continue
            tops.append(
                TopFinding(
                    repo=str(f.get("repo") or r.get("repo") or ""),
                    severity=str(f.get("severity") or "MEDIUM").strip().upper() or "MEDIUM",
                    # worker prose, sent in the night status, briefing and webhook: screened before it is cut (#759)
                    title=secret_screen.redact(str(f.get("title") or f.get("symbol") or "finding"),
                                               where="night top finding")[:160],
                    finding_id=str(f.get("pack_id") or f.get("id") or "") or None,
                    pr_url=f.get("pr_url"),
                )
            )
    tops.sort(key=lambda t: -_SEV_RANK.get(t.severity, _SEV_RANK["MEDIUM"]))
    return tops[:limit]
