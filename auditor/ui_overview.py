"""The Overview page's data: the headline numbers (``ui.summary_data``) plus what needs a person's attention.

Everything here is read from what other jobs already wrote, so the page can poll it: the pack index, the hourly PR
report, the timers snapshot, the watchdog's failures (``auditor/alerts.py``), the newest rest session's record and the nightly merge reconciliation. A source that
isn't there yet adds nothing; one that can't be read is listed in ``errors``, so "nothing needs attention" is never
said over missing data.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import pack_decisions, ui
from auditor.page_section import section

BUDGET_WARN = 0.8  # share of the month's cap from which spend is called out
# status → (level, what the landing page says of a last run that ended with it)
BAD_RUN = {"failed": ("critical", "failed"), "timed_out": ("critical", "timed out"),
           "partial_success": ("warn", "finished with failures")}


def _read(path: Path) -> dict[str, Any] | None:
    """A job's JSON record, or None before its first run."""
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _prs(out: Path, errors: list[str]) -> dict[str, Any] | None:
    """The hourly report's counts. They leave out a repo GitHub didn't answer for, so those are named in *errors*."""
    from auditor.pr_intel import REPORT_NAME

    rep = _read(out / REPORT_NAME)
    if rep is None:
        return None
    if unread := [str(e["repo"]) for e in rep.get("errors") or []]:
        errors.append(f"pull requests: not read for {', '.join(unread[:3])}" + (f" and {len(unread) - 3} more" if len(unread) > 3 else ""))
    counts = rep.get("counts") or {}
    return {"generated_at": rep.get("generated_at"), **{k: int(counts.get(k) or 0) for k in ("open", "blocked", "ready", "p0")}}


def _night(out: Path) -> dict[str, Any] | None:
    rec = _read(out / "mithrandir" / "LATEST.json")
    if rec is None or not rec.get("run_id"):
        return None
    return {"run_id": str(rec["run_id"]), "generated_at": rec.get("generated_at"),
            "headline": str(rec.get("summary_one_liner") or ""), "decisions_needed": len(rec.get("decisions_needed") or [])}


def _failed_jobs(out: Path) -> list[str]:
    """The jobs whose last run failed. Not the watchdog: it exits 1 when it finds something, and what it found is listed."""
    from auditor.service_checks import WATCHDOG_UNIT

    snap = _read(out / "timers.json") or {}
    return [str(u["unit"]) for u in snap.get("units") or [] if u.get("health") == "fail" and u["unit"] != WATCHDOG_UNIT]


def _alert_text(a: dict[str, Any]) -> str:
    from auditor.service_checks import step_text

    step = step_text(a["next_step"], a["commands"])
    hit = f". Affects {', '.join(a['affects'])}" if a["affects"] else ""
    return f"{a['text']}{hit}" + (f". Next: {step}" if step else "")


def _alerts(out: Path, failed: list[str], *, detail: bool = False) -> list[dict[str, Any]]:
    """The watchdog's failures this page doesn't already list from their own source."""
    from auditor.alerts import open_alerts

    said = {f"jobs:{u}" for u in failed}
    return [a for a in open_alerts(out, detail=detail)["alerts"]
            if a["name"] not in said and not a["name"].startswith("suspension:")]


def _open_high(out: Path) -> Counter:
    """Open packs that are critical or high, by severity. World-model packs describe the code; they aren't work."""
    from auditor.agent_pack import index_path

    idx = _read(index_path(out)) or {}
    sevs = (str(e.get("severity") or "").upper() for e in idx.get("packs") or []
            if e.get("layer") != "world_model" and str(e.get("status") or "open") == "open")
    return Counter(s for s in sevs if s in ("CRITICAL", "HIGH"))


def _n(count: int, one: str, many: str) -> str:
    return f"{count:,} {one if count == 1 else many}"


def _suspensions(out: Path) -> list[dict[str, Any]]:
    from auditor import suspension

    return [{**s, "due": (d.isoformat() if (d := suspension.due(s)) else None)} for s in suspension.active(out)]


def _suspended_text(s: dict[str, Any]) -> str:
    """One active suspension, as the Overview says it: what stopped, why, and how it lifts."""
    from auditor.suspension import UNREADABLE

    if s["id"] == UNREADABLE:
        return f"All autonomy is suspended: the suspension log can't be read ({s['reason']})"
    scope = "/".join(str(s.get(k) or "*") for k in ("repo", "finding_class", "agent"))
    what = "every agent's PRs are held" if scope == "*/*/*" else f"{scope} is held"
    since, due = str(s.get("at") or "")[:10], str(s.get("due") or "")[:10]
    late = bool(due) and due < datetime.now(UTC).date().isoformat()
    gates = list(s.get("gates") or [])
    if str(s.get("by", "")).startswith("auto:"):
        # an empty gate list must not render as "the night  pass"
        how = (f"lifts by itself the night {', '.join(gates)} {'passes' if len(gates) == 1 else 'pass'}"
               if gates else "lifts by itself")
    else:
        # no due is indefinite: "until a person lifts it", not a dangling "due "
        how = "waits for a person to lift it" if due else "waits until a person lifts it"
    due_clause = (f"overdue since {due}" if late else f"due {due}") if due else ""
    return (f"Autonomy suspended since {since} ({s['id']}): {what}. {s.get('reason')}. It {how}"
            + (f", {due_clause}" if due_clause else ""))


def _merges_unread(out: Path) -> list[dict[str, str]]:
    """The repos the nightly merge reconciliation couldn't read every merge into dev of, each with its fix."""
    from auditor import merge_enforcement

    # Read here, not through load_reconciliation, which takes a corrupt report for none: that would read as all clear.
    rep = _read(out / merge_enforcement.REPORT_NAME)
    bad = merge_enforcement.unread(rep)
    return [{**u, "as_of": when} for u in bad] if (when := _stale_as_of(rep)) else bad


def _stale_as_of(rep: dict[str, Any] | None) -> str:
    """The day of a reconciliation the watchdog calls stale (merges:stale), so an item says how old it is; else ""."""
    at = _when(str((rep or {}).get("at") or ""))
    if at is not None and (datetime.now(UTC) - at).total_seconds() <= 2 * 86400:
        return ""
    return at.date().isoformat() if at else "an unknown time"


def _stale_text(as_of: str) -> str:
    return f" This is from the reconciliation of {as_of}, the last one written: it hasn't run since." if as_of else ""


def _merges_unproven(out: Path) -> tuple[list[str], str]:
    """The merges whose merge-route call ended in error with no merge identity configured, as ``repo#pr``, and the
    reconciliation's day when it is stale."""
    from auditor import merge_enforcement

    rep = _read(out / merge_enforcement.REPORT_NAME)
    return [f"{u.get('repo')}#{u.get('pr')}" for u in merge_enforcement.unproven(rep)], _stale_as_of(rep)


def _unproven_text(prs: list[str], as_of: str) -> str:
    from auditor.merge_enforcement import UNPROVEN_FIX, UNPROVEN_WHY

    named = ", ".join(prs[:5]) + (f" and {len(prs) - 5} more" if len(prs) > 5 else "")
    return f"{_n(len(prs), 'merge', 'merges')} into dev to settle ({named}): {UNPROVEN_WHY}.{_stale_text(as_of)} {UNPROVEN_FIX}."


def _when(stamp: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _unread_text(bad: list[dict[str, str]]) -> str:
    """The partial read as the Overview says it: which repos, why, and what to do."""
    from auditor.merge_enforcement import fixes_text

    repos = "; ".join(f"{u['repo']} ({u['error']})" for u in bad[:3]) + (f"; {len(bad) - 3} more" if len(bad) > 3 else "")
    return (f"The merge check couldn't read every merge into dev for {_n(len(bad), 'repo', 'repos')}, so merges there "
            f"went unchecked: {repos}.{_stale_text(bad[0].get('as_of', ''))} {fixes_text(bad)}")


def _attention(d: dict[str, Any], jobs: list[str], high: Counter,
               held: list[dict[str, Any]] | None = None,
               unread: list[dict[str, str]] | None = None,
               alerts: list[dict[str, Any]] | None = None,
               unproven: tuple[list[str], str] = ([], ""),
               refused: list[dict[str, Any]] | None = None) -> list[dict[str, str]]:
    """What to look at, worst first. Each ``kind`` is a page to go to."""
    out: list[dict[str, str]] = []

    def add(kind: str, level: str, text: str) -> None:
        out.append({"kind": kind, "level": level, "text": text})

    for s in held or []:  # first: while one holds, no agent PR opens, whatever else the page says
        add("suspended", "critical", _suspended_text(s))

    for a in alerts or []:
        add("alert", a["level"], _alert_text(a))

    run, spend, prs, night, packs = (d[k] for k in ("last_run", "spend", "prs", "night", "packs"))
    if run and run["status"] in BAD_RUN:
        level, says = BAD_RUN[run["status"]]
        add("run", level, f"The last run ({run['pipeline']}) {says}")
    if jobs:
        add("jobs", "critical", f"{_n(len(jobs), 'job', 'jobs')} failed on the host: {', '.join(jobs[:3])}"
            + (f" and {len(jobs) - 3} more" if len(jobs) > 3 else ""))
    if spend and spend["cap"] and spend["spent"] >= BUDGET_WARN * spend["cap"]:
        over = spend["spent"] >= spend["cap"]
        add("spend", "critical" if over else "warn",
            "This month's budget is spent" if over else f"{spend['spent'] / spend['cap']:.0%} of this month's budget is spent")
    if prs and prs["p0"]:
        add("prs_p0", "critical", _n(prs["p0"], "pull request or issue is", "pull requests or issues are") + " P0: other work waits on "
            + ("it" if prs["p0"] == 1 else "them"))
    if high:
        add("packs_high", "critical" if high["CRITICAL"] else "warn",
            f"{_n(high.total(), 'open pack is', 'open packs are')} critical or high")
    if night and night["decisions_needed"]:
        add("decisions", "warn", _n(night["decisions_needed"], "decision waits", "decisions wait") + " for you from the last night")
    if refused:
        add("pack_decisions", "warn", _refused_text(refused))
    if unread:
        add("merges_unread", "warn", _unread_text(unread))
    if unproven[0]:
        add("merges_unproven", "warn", _unproven_text(*unproven))
    if prs and prs["blocked"]:
        add("prs_blocked", "warn", f"{_n(prs['blocked'], 'pull request is', 'pull requests are')} blocked")
    if packs and (n := packs["status_counts"].get("unverified", 0)):
        add("packs_unverified", "warn", f"{_n(n, 'pack is', 'packs are')} fixed but unverified")
    return sorted(out, key=lambda a: a["level"] != "critical")  # stable: the suspension stays first


def _refused_text(rows: list[dict[str, Any]]) -> str:
    """How many packs wait for a person's decision, and what makes them urgent."""
    high = sum(r["severity"] in ("CRITICAL", "HIGH") for r in rows)
    old = sum(r["days"] > pack_decisions.LONG_WAIT_DAYS for r in rows)
    more = [f"{high} critical or high" if high else "", f"{old} for over {pack_decisions.LONG_WAIT_DAYS} days" if old else ""]
    return _n(len(rows), *(("refused pack waits", "refused packs wait")
                            if all(r["kind"] == pack_decisions.REFUSED for r in rows) else ("pack waits", "packs wait"))) + " for your decision" + "".join(f", {m}" for m in more if m)


def overview_data(output_dir: str | Path, *, detail: bool = False) -> dict[str, Any]:
    """The Overview. *detail* is for a person's credential only (``watchdog_report.read_report``)."""
    out = Path(output_dir)
    d = ui.summary_data(out)
    errors = d["errors"]
    d["prs"] = section("pull requests", lambda: _prs(out, errors), None, errors, page="summary")
    d["night"] = section("night", lambda: _night(out), None, errors, page="summary")
    jobs: list[str] = section("jobs", lambda: _failed_jobs(out), [], errors, page="summary")
    high: Counter = section("open packs", lambda: _open_high(out), Counter(), errors, page="summary")
    held: list[dict[str, Any]] = section("suspensions", lambda: _suspensions(out), [], errors, page="summary")
    no_merges: tuple[list[dict[str, str]], tuple[list[str], str]] = ([], ([], ""))
    unread, unproven = section("merge check", lambda: (_merges_unread(out), _merges_unproven(out)), no_merges, errors,
                               page="summary")
    alerts: list[dict[str, Any]] = section("watchdog", lambda: _alerts(out, jobs, detail=detail), [], errors, page="summary")
    refused: list[dict[str, Any]] = section("packs waiting for a decision", lambda: pack_decisions.waiting(out), [], errors, page="summary")
    d["attention"] = _attention(d, jobs, high, held, unread, alerts, unproven, refused)
    return d
