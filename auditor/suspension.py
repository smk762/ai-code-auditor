"""The autonomy kill switch (#273): suspend autonomous work, tell someone, resume once no checker is broken.

A threshold breach demotes one autonomy scope a level (``auditor/autonomy.py``) and the lane budgets stop
spend, but nothing stopped autonomous work across the board, nobody was told, and nothing had to pass before
a scope rose again. A suspension covers a scope (repo, finding class, agent; ``*`` for any of them):

- ``autonomy.decide`` answers ``report`` for it, so the conductor opens no PR there, and the conductor builds
  no missions for a repo a suspension covers whole (any class) for its agent;
- a write from a per-agent token (#270) whose agent and repo it covers is refused with 423, while reads,
  and a person on the shared token, keep working;
- after the nightly gates, a failed zero-tolerance gate (``<= 0%`` or ``>= 100%``, not informational) suspends
  every scope (``auto:<gate>``) and sends the status webhooks;
- an automatic suspension is a P0: a P0 issue says what failed, how it lifts and by when (``DEADLINE``, three days
  from the suspension; ``auditor/suspension_issues.py``), the evals behind its gates re-run every night while it
  holds (``trust_eval.evaluate_quietly``), the watchdog fails once it is overdue, and the Overview page shows it;
- the night after its gates pass, an automatic suspension lifts by itself (``auto_resume``): through ``resume``, on
  that night's fresh gates, and only once each gate it names was measured after the suspension, so the data that
  suspended it can't lift it. Its P0 issue is closed with the run that proved it. A suspension a person made is
  lifted only by a person;
- ``resume`` needs a reason (20+ characters) and a fresh gate evaluation (it lists gates, and ran within
  ``MAX_GATES_AGE`` and after the suspension) in which no zero-tolerance gate fails, and every gate an
  automatic suspension names passes. A threshold gate failing (a rate past its bar, such as ``gc.reopen_rate``)
  doesn't hold a resume: it can't suspend anything, and it stays red on the trust page. Nothing else acts on it
  (the ranks in ``auditor/autonomy.py`` read harm and recurrence, not gates), so once resumed it is a person's to
  watch. The kill switch is for a broken checker, and it lifts when no checker is broken.

``reports/autonomy_suspensions.jsonl`` is the record: one line per suspend or resume, only ever appended. The
current state is the fold of it. While a line of it can't be read, everything is suspended until a person repairs the
log (``auditor/authority_log.py``): that line may be a suspension.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import authority_log

logger = logging.getLogger(__name__)

LOG_NAME = "autonomy_suspensions.jsonl"
ANY = "*"
UNREADABLE = "sus-unreadable-log"  # the suspension a damaged log stands for; no resume lifts it, repairing the log does
_ABOUT = {"suspend": "id", "resume": "suspension"}  # each action and the field naming its suspension
MIN_REASON = 20
DEADLINE = timedelta(days=3)  # an automatic suspension should be lifted by then; past it the watchdog fails
AUTO_RESUME_BY = "auto:gates-passed"
MAX_GATES_AGE = timedelta(hours=1)  # `autonomy resume` evaluates the gates just before it asks
CLOCK_SKEW = timedelta(minutes=5)  # how far a gate report may be stamped ahead of this clock; not a freshness window
GATE_STATUSES = frozenset({"pass", "fail", "insufficient", "pending"})  # trust_eval.Gate.status


class ResumeRefused(Exception):
    pass


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _append(output_dir: str | Path | None, row: dict[str, Any]) -> None:
    authority_log.append(_out(output_dir) / LOG_NAME, row)


def active(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Suspensions not yet resumed, oldest first. A log that doesn't read whole adds one over everything
    (:data:`UNREADABLE`): the line that can't be read may be a suspension."""
    log = authority_log.read(_out(output_dir) / LOG_NAME, _ABOUT)
    # a line completed by hand may lack a field, or hold it empty or in another type: such a scope covers everything,
    # and every reader finds each field
    blank = {"action": "suspend", "id": "", "at": "", "repo": ANY, "finding_class": ANY, "agent": ANY, "reason": "",
             "by": "", "gates": []}
    live: dict[str, dict[str, Any]] = {}
    for row in log.rows:
        if row.get("action") == "suspend":
            usable = {k: v for k, v in row.items() if type(v) is type(blank.get(k, v)) and str(v).strip()}
            live[str(row.get("id"))] = {**blank, **usable}
        elif row.get("action") == "resume":
            live.pop(str(row.get("suspension")), None)
    out = list(live.values())
    if log.damage:
        out.append({**blank, "id": UNREADABLE, "reason": log.damage, "by": "unreadable-log"})
    return out


def _field_covers(field: str, value: str) -> bool:
    return field == ANY or (bool(value) and field == value)


def _agent(value: str) -> str:
    """*value* as the canonical agent id (``trailers.parse_agent``: claude-opus-5-5 and claude-opus-5.5 are one
    agent), or itself when it can't be one (``*``, "")."""
    from auditor.trailers import parse_agent

    return value if value == ANY else (parse_agent(value) or value)


def covering(repo: str = "", finding_class: str = "", agent: str = "", *,
             output_dir: str | Path | None = None) -> dict[str, Any] | None:
    """The first active suspension covering this scope. An empty value is unknown and is covered only by ``*``.
    Agent ids compare canonically, so a suspension typed in a model id's dashed form still covers the agent."""
    want = _agent(agent)
    for s in active(output_dir):
        if (_field_covers(str(s.get("repo", ANY)), repo) and _field_covers(str(s.get("finding_class", ANY)), finding_class)
                and _field_covers(_agent(str(s.get("agent", ANY))), want)):
            return s
    return None


def suspend(*, reason: str, repo: str = ANY, finding_class: str = ANY, agent: str = ANY, by: str | None = "cli",
            gates: list[str] | None = None, output_dir: str | Path | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    norm_by = by or "cli"
    if len((reason or "").strip()) < MIN_REASON and not norm_by.startswith("auto:"):
        raise ValueError(f"a suspension needs a reason of at least {MIN_REASON} characters")
    row = {"action": "suspend", "id": "sus-" + uuid.uuid4().hex[:10],
           "at": (now or datetime.now(UTC)).isoformat(timespec="seconds"),
           "repo": repo or ANY, "finding_class": finding_class or ANY, "agent": agent or ANY,
           "reason": (reason or "").strip(), "by": norm_by,
           "gates": [gates] if isinstance(gates, str) else list(gates or [])}
    _append(output_dir, row)
    logger.warning("autonomy suspended %s (%s/%s/%s): %s", row["id"], row["repo"], row["finding_class"],
                   row["agent"], row["reason"])
    return row


def _parse_at(ts: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _check_fresh(gates_report: dict[str, Any], sus: dict[str, Any], now: datetime) -> None:
    """Refuse a gate report that proves nothing: no gates, no parseable time, older than ``MAX_GATES_AGE``, or
    from before the suspension (or a suspension with no parseable time). An empty or stale report must not lift a suspension."""
    gates = gates_report.get("gates") if isinstance(gates_report, dict) else None
    if not isinstance(gates, list) or not any(isinstance(g, dict) for g in gates):
        raise ResumeRefused("the gate report lists no gates: run a fresh gate evaluation")
    # Every entry must be a judged gate (``trust_eval.Gate``): a ``{}`` or an entry with no verdict is a
    # placeholder, and a report where no exit gate passed (all insufficient or pending) measured nothing.
    if any(not isinstance(g, dict) or not g.get("id") or g.get("status") not in GATE_STATUSES for g in gates):
        raise ResumeRefused("the gate report has an entry with no gate id or verdict: run a fresh gate evaluation")
    if not any(g["status"] == "pass" and not g.get("informational") for g in gates):
        raise ResumeRefused("no exit gate passed in the gate report: nothing shows the scope is safe again")
    at = _parse_at(gates_report.get("at"))
    if at is None:
        raise ResumeRefused("the gate report has no evaluation time: run a fresh gate evaluation")
    if now - at > MAX_GATES_AGE or at - now > CLOCK_SKEW:
        raise ResumeRefused(f"the gate report ({at.isoformat()}) is not fresh: run a gate evaluation now")
    since = _parse_at(sus.get("at"))
    if since is None:
        # Without the suspension's time nothing shows the report came after it: refuse rather than skip.
        raise ResumeRefused("the suspension has no readable time, so no gate report can be shown to postdate it")
    if at < since:
        raise ResumeRefused(f"the gate report ({at.isoformat()}) is older than the suspension ({since.isoformat()})")


def resume(suspension_id: str, *, reason: str, gates_report: dict[str, Any], by: str = "cli",
           output_dir: str | Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Lift one suspension. *gates_report* must be a fresh ``trust_eval.evaluate`` result."""
    if len((reason or "").strip()) < MIN_REASON:
        raise ResumeRefused(f"resuming needs a reason of at least {MIN_REASON} characters")
    held = active(output_dir)
    if any(s["id"] == UNREADABLE for s in held):
        raise ResumeRefused("the suspension log doesn't read whole, so everything stays suspended whatever is resumed: "
                            "a person must repair it first (auditor/authority_log.py)")
    sus = next((s for s in held if s.get("id") == suspension_id), None)
    if sus is None:
        raise ResumeRefused(f"no active suspension {suspension_id!r}")
    _check_fresh(gates_report, sus, now or datetime.now(UTC))
    gates = {g.get("id"): g for g in gates_report.get("gates") or [] if isinstance(g, dict)}
    # What can suspend is what holds a resume: a zero-tolerance gate (a checker that is broken). A threshold gate
    # past its bar can't suspend, so it can't keep a suspension on either.
    red = sorted(zero_tolerance_breaches(gates_report))
    if red:
        raise ResumeRefused(f"zero-tolerance gates still failing on a fresh run: {', '.join(red)}")
    unproven = sorted(gid for gid in sus.get("gates") or [] if (gates.get(gid) or {}).get("status") != "pass")
    if unproven:
        raise ResumeRefused(f"the gate(s) that suspended it haven't passed on a fresh run: {', '.join(unproven)}")
    row = {"action": "resume", "id": "res-" + uuid.uuid4().hex[:10], "suspension": suspension_id,
           "at": (now or datetime.now(UTC)).isoformat(timespec="seconds"), "reason": reason.strip(), "by": by,
           "gates_at": gates_report.get("at")}
    _append(output_dir, row)
    return row


def zero_tolerance_breaches(gates_report: dict[str, Any]) -> list[str]:
    """Failed gates whose target is perfect (``<= 0`` or ``>= 1``), informational ones aside."""
    out = []
    for g in gates_report.get("gates") or []:
        perfect = (g.get("op") == "<=" and g.get("threshold") == 0) or (g.get("op") == ">=" and g.get("threshold") == 1)
        if perfect and g.get("status") == "fail" and not g.get("informational"):
            out.append(str(g.get("id")))
    return out


def resumed(output_dir: str | Path | None = None) -> dict[str, dict[str, Any]]:
    """Each lifted suspension's resume row, by suspension id."""
    log = authority_log.read(_out(output_dir) / LOG_NAME, _ABOUT)
    return {str(r.get("suspension")): r for r in log.rows if r.get("action") == "resume"}


def due(sus: dict[str, Any]) -> datetime | None:
    """When *sus* should be lifted by (``DEADLINE`` after it), or None when its time can't be read."""
    at = _parse_at(sus.get("at"))
    return at + DEADLINE if at else None


def held_gates(output_dir: str | Path | None = None) -> set[str]:
    """The gates the active automatic suspensions name: what has to pass before they lift."""
    return {str(g) for s in active(output_dir) if str(s.get("by", "")).startswith("auto:") for g in s.get("gates") or []}


def _measured_before(gate_id: str, sus: dict[str, Any], output_dir: str | Path | None) -> str:
    """Why *gate_id* in tonight's gates still shows the data from before *sus* ("" when it doesn't). A seeded eval
    runs weekly and its gate is judged from its last report: a report from before the suspension is the one that
    failed, not proof of a fix. A gate with no report of its own is measured afresh by each evaluation."""
    from auditor.gate_reports import GATE_REPORTS

    name = GATE_REPORTS.get(gate_id)
    if not name:
        return ""
    try:
        at = _parse_at(json.loads((_out(output_dir) / name).read_text(encoding="utf-8")).get("at"))
    except (OSError, ValueError, AttributeError):
        return f"{name} can't be read"
    since = _parse_at(sus.get("at"))
    if at is None or since is None or at <= since:
        return f"{name} ({at.isoformat() if at else 'no time'}) is from before the suspension"
    return ""


def auto_resume(gates_report: dict[str, Any], *, output_dir: str | Path | None = None,
                now: datetime | None = None) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Lift each automatic suspension whose gates pass on *gates_report* (a fresh evaluation), each measured after
    it. Returns the resume rows, and for each one still held, why. A person's suspension is never lifted here."""
    lifted: list[dict[str, Any]] = []
    held: dict[str, str] = {}
    for sus in active(output_dir):
        if sus["id"] == UNREADABLE or not str(sus.get("by", "")).startswith("auto:"):
            continue
        stale = [w for g in sus.get("gates") or [] if (w := _measured_before(str(g), sus, output_dir))]
        if stale:
            held[sus["id"]] = "; ".join(stale)
            continue
        names = ", ".join(sus.get("gates") or []) or "its gates"
        try:
            lifted.append(resume(sus["id"], reason=f"{names} passed on a fresh run ({gates_report.get('at')}), "
                                 "measured after the suspension", gates_report=gates_report, by=AUTO_RESUME_BY,
                                 output_dir=output_dir, now=now))
        except ResumeRefused as exc:
            held[sus["id"]] = str(exc)
    return lifted, held


def auto_suspend(gates_report: dict[str, Any], *, output_dir: str | Path | None = None,
                 notify: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any] | None:
    """Suspend everything when a zero-tolerance gate fails, once per breach, and notify. Returns the suspension
    made, or None (nothing failed, or an automatic suspension for those gates is already active)."""
    breached = zero_tolerance_breaches(gates_report)
    if not breached:
        return None
    held = {g for s in active(output_dir) if str(s.get("by", "")).startswith("auto:") for g in s.get("gates") or []}
    new = [g for g in breached if g not in held]
    if not new:
        return None
    row = suspend(reason=f"zero-tolerance gate(s) failed: {', '.join(new)}", by=f"auto:{','.join(new)}",
                  gates=new, output_dir=output_dir)
    try:
        (notify or _notify)(row)
    except Exception:  # the suspension stands; a failed notice must not undo or stop it
        logger.exception("autonomy suspension %s: notifying failed", row["id"])
    return row


def _notify(row: dict[str, Any]) -> list[dict[str, Any]]:
    from conductor.webhook import notify_extra_targets

    way_out = ("No resume lifts it, repairing the log does (auditor/authority_log.py)" if row["id"] == UNREADABLE
               else f"It lifts by itself the first night its gates pass on a fresh run (due "
               f"{(due(row) or datetime.now(UTC)).date().isoformat()}); by hand: ai-audit autonomy resume --id {row['id']}")
    summary = f"Autonomy suspended ({row['id']}): {row['reason']}. {way_out}"
    return notify_extra_targets(status={"type": "autonomy_suspended", "source": "ai-code-auditor",
                                        "summary": summary, "summary_one_liner": summary, "suspension": row})


def _notify_resumed(row: dict[str, Any]) -> list[dict[str, Any]]:
    from conductor.webhook import notify_extra_targets

    summary = f"Autonomy resumed ({row['suspension']}): {row['reason']}"
    return notify_extra_targets(status={"type": "autonomy_resumed", "source": "ai-code-auditor",
                                        "summary": summary, "summary_one_liner": summary, "resume": row})


def auto_suspend_quietly(output_dir: str | Path) -> str:
    """The nightly step after the gates. Never raises. A log that doesn't read whole suspends everything without a
    row or a notice of its own, so this step sends one every night until it is repaired."""
    damaged = next((s for s in active(output_dir) if s["id"] == UNREADABLE), None)
    if damaged:
        try:
            _notify(damaged)
        except Exception:  # the suspension stands whether or not the notice went out
            logger.exception("autonomy suspension %s: notifying failed", UNREADABLE)
    also = f"suspended {UNREADABLE}: {damaged['reason']}; " if damaged else ""
    try:
        rep = json.loads((_out(output_dir) / "trust_eval.json").read_text(encoding="utf-8"))
        row = auto_suspend(rep, output_dir=output_dir)
        msg = also + (f"suspended {row['id']}: {row['reason']}" if row else "no zero-tolerance breach")
        lifted, _held = auto_resume(rep, output_dir=output_dir)
        for r in lifted:
            logger.warning("autonomy resumed %s automatically: %s", r["suspension"], r["reason"])
            try:
                _notify_resumed(r)
            except Exception:  # the resume stands whether or not the notice went out
                logger.exception("autonomy resume %s: notifying failed", r["suspension"])
        return msg + "".join(f"; resumed {r['suspension']}: {r['reason']}" for r in lifted)
    except Exception as exc:  # reported, never fatal to the nightly run
        logger.exception("autonomy auto-suspend failed")
        return f"{also}failed: {exc}"
