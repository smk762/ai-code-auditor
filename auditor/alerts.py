"""What is down or failing now, for the web app (``GET /audit/alerts.json``): the Overview, the Timers page and the bar
across every page.

It reads the watchdog's last report (``watchdog.json``), which until 2026-12-19 reached only the status webhooks. Every
failure is an alert; of the warnings, only a service's (a job goes on without it, but loses something) and the jobs'
(there was no timers snapshot, so none was checked). The rest (a model with no price, a key to rotate) are notices the
webhooks send once. What a reader without login may not see (``watchdog_report.PRIVATE_FAMILIES``) is left out unless the
caller asks for *detail*, which it does only for a person's credential.

The watchdog can't report its own death, so its report's age is judged here: past ``STALE_S``, "nothing is failing" is
not known, and that is the first alert. A publisher clock up to ``SKEW_S`` ahead of this host is still fresh; further
ahead is not a running watchdog.
"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

STALE_S = 3 * 3600.0  # it runs hourly
SKEW_S = 60.0  # a publisher clock this far ahead is still running

_RANK = {"watchdog": 0, "service": 1, "job": 2, "check": 3}


def _kind(name: str) -> str:
    """``service`` (something a job needs), ``job`` (a schedule) or ``check`` (any other failing check)."""
    family = name.split(": ", 1)[-1].split(":", 1)[0]  # a check that crashed is named for its family alone
    if name.endswith(": reachable") or family in ("services", "model"):
        return "service"
    return "job" if family == "jobs" else "check"


def _stopped(ran_at: str, now: datetime) -> dict[str, Any] | None:
    try:
        at = datetime.fromisoformat(ran_at)
    except ValueError:
        at = None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if at is not None and -SKEW_S <= (now - at).total_seconds() <= STALE_S:
        return None
    return {"name": "watchdog", "kind": "watchdog", "level": "critical", "since": ran_at,
            "text": f"The hourly watchdog last ran {ran_at or 'at an unknown time'}: nothing has been checked since",
            "next_step": "See why it stopped", "affects": [],
            "commands": ["systemctl --user status ai-audit-watchdog.timer ai-audit-watchdog.service --no-pager"]}


def alert_sort_key(a: dict[str, Any]) -> tuple[bool, bool, int]:
    return (a["level"] != "critical", a["kind"] != "watchdog", _RANK[a["kind"]])


def open_alerts(output_dir: str | Path, *, now: datetime | None = None, detail: bool = False) -> dict[str, Any]:
    """``{"ran_at", "alerts"}``, worst first. Before the watchdog's first run ``ran_at`` is None and nothing is listed;
    a report that can't be read raises, so a page never takes it for all clear."""
    from auditor.watchdog_report import REPORT_NAME, read_report

    if not (Path(output_dir) / REPORT_NAME).is_file():
        return {"ran_at": None, "alerts": []}
    rep = read_report(output_dir, detail=detail)
    ran_at = str(rep.get("ran_at") or "")
    out: list[dict[str, Any]] = []
    for c in rep["checks"]:
        name, kind = str(c["name"]), _kind(str(c["name"]))
        if c["status"] == "fail" or (c["status"] == "warn" and name.startswith(("services:", "jobs:"))):
            text = str(c.get("detail") or "")
            if not name.startswith(("services:", "jobs:")):  # the others' details don't say what they are about
                text = f"{name}: {text}" if text else name
            out.append({"name": name, "kind": kind, "level": "critical" if c["status"] == "fail" else "warn",
                        "text": text or name, "next_step": str(c.get("next_step") or ""),
                        "commands": [str(x) for x in c.get("commands") or []],
                        "affects": [str(a) for a in c.get("affects") or []], "since": str(c.get("since") or ran_at)})
    ran = {str(c["name"]).split(":", 1)[0] for c in rep["checks"]}
    for family, kind in (("services", "service"), ("jobs", "job")):
        if family not in ran:  # a host checkout older than this API, or only --only runs so far
            out.append({"name": family, "kind": kind, "level": "warn", "affects": [], "since": ran_at,
                        "text": f"The last watchdog report has no {family} check, so no {kind} was checked",
                        "next_step": "Update the host's checkout if it is behind, then run the watchdog there",
                        "commands": ["ai-audit watchdog"]})
    if stopped := _stopped(ran_at, now or datetime.now(UTC)):
        out.append(stopped)
    out.sort(key=alert_sort_key)
    return {"ran_at": ran_at, "alerts": out}
