"""What became of each session that tried to unblock an agent PR: the record behind the fixed PRs page.

A fix or review session (the PR scanner's, the pack loop's CI pass) ends when it pushes. Whether the PR then got past
its block is known only later, so it is read from two logs:

* ``pack_loop/ci-<date>.jsonl``: one line per session (:func:`auditor.pack_loop._append_ci`).
* ``pack_loop/pr_states.jsonl``: one line each time an agent PR's state changes, written by :func:`note_states`
  whenever :mod:`auditor.unblock` reads the forge (at least hourly while the scanner's timers run).

:func:`judge` gives a session one of :data:`OUTCOMES`. ``cleared`` needs the forge to show it: the PR merged, or stayed
green for :data:`HELD` (a PR shows no checks for a moment after a push, which reads as green), or a red or conflicting
one got as far as waiting only on its review. A session is judged up to the start of the PR's next one, or until the PR
shows the same block again after it ended, so what a later session or anyone else did is never an earlier one's. Sessions from before the state log are ``unknown``, unless the PR merged
and no session came after. So is one its provider refused before it cost anything: nobody worked on the PR, and it is
retried for as long as the provider refuses, so counted as failures they would swamp the agent's clear rate.

**Who reads it.** ``GET /audit/prs/fixes.json`` (the page), :mod:`auditor.cost_efficiency` (a push that left the PR
blocked is waste, not a success) and :mod:`auditor.trust_metrics` (the clear rate per agent, in the report and its
history). It moves no rank and no merge decision. Nothing here that trust reads carries a cost, and this module
reads the loop's files without importing the loop, so trust reaches no spend or comparison code through it.
"""
from __future__ import annotations

import json
import re
import statistics
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.model_outage import worked_usd
from auditor.textio import read_text_lenient

REPORT_DIR = "pack_loop"  # pack_loop.REPORT_DIR, which is this
STATES_NAME = "pr_states.jsonl"
PRS_NAME = "prs.json"  # pack_loop.PRS_NAME
BLOCKED = ("red", "conflict", "review")
ENDED = ("merged", "closed")
HELD = timedelta(minutes=5)
SETTLES = timedelta(hours=1)  # how long after a push a PR still showing its block is only waiting for CI
DAYS = 30
OUTCOMES = ("cleared", "still_blocked", "handed_over", "failed", "closed", "waiting", "unknown")
JUDGED = ("cleared", "still_blocked", "handed_over", "failed")  # the outcomes a clear rate counts
_PR = re.compile(r"/pull/(\d+)\Z")
_RESULT = re.compile(r"RESULT:\s*([a-z_]+)")

Line = list[tuple[datetime, str]]


def _at(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _rows(file: Path) -> list[dict[str, Any]]:
    out = []
    for line in read_text_lenient(file, default="").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a bad line spoils only itself
        if isinstance(row, dict):
            out.append(row)
    return out


def _json(file: Path) -> dict[str, Any]:
    try:
        got = json.loads(read_text_lenient(file))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


# ── the state log ────────────────────────────────────────────────────────────

def note_states(output_dir: str | Path, rows: Mapping[str, Mapping[str, Any]], now: datetime) -> None:
    """Append the PRs whose state in *rows* (url → row) isn't the last one logged: a PR's first read is always one. A
    PR the forge couldn't show is no change. The caller holds the state cache's lock, so two reads never interleave."""
    logged = {url: line[-1][1] for url, line in timelines(output_dir).items()}
    lines = [json.dumps({"at": now.isoformat(timespec="seconds"), "url": url, "state": r.get("state")})
             for url, r in sorted(rows.items())
             if r.get("state") not in ("unknown", logged.get(url))
             # GitHub not knowing yet whether it merges is no sign a conflict went
             and not (logged.get(url) == "conflict" and r.get("merge_unknown"))]
    if lines:
        file = Path(output_dir) / REPORT_DIR / STATES_NAME
        with file.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")


def timelines(output_dir: str | Path) -> dict[str, Line]:
    """``{url: [(when, state), …]}``, oldest first, each entry a change."""
    got: dict[str, Line] = {}
    for row in _rows(Path(output_dir) / REPORT_DIR / STATES_NAME):
        at = _at(row.get("at"))
        if at is not None and row.get("state"):
            got.setdefault(str(row.get("url") or ""), []).append((at, str(row["state"])))
    out = {}
    for url, line in got.items():
        line.sort(key=lambda x: x[0])
        out[url] = [x for i, x in enumerate(line) if i == 0 or line[i - 1][1] != x[1]]
    return out


def _clear(state: str, since: datetime, until: datetime, was: str) -> bool:
    """Whether *state*, shown from *since* to *until*, means a PR blocked as *was* got past it."""
    return state == "merged" or (state == "green" and until - since >= HELD) or (state == "review" and was in (
        "red", "conflict"))


def episodes(line: Line, now: datetime) -> list[tuple[datetime, datetime | None]]:
    """The stretches a PR stayed blocked: from when it was first seen blocked to when it was green or merged (None:
    not yet). Going from one block to another, or pending between, is one stretch."""
    out: list[tuple[datetime, datetime | None]] = []
    start: datetime | None = None
    for i, (at, state) in enumerate(line):
        until = line[i + 1][0] if i + 1 < len(line) else now
        if state in BLOCKED:
            start = start or at
        elif start and _clear(state, at, until, "review"):
            out.append((start, at))
            start = None
        elif start and state == "closed":  # given up, not unblocked
            start = None
    return [*out, (start, None)] if start else out


# ── one session ──────────────────────────────────────────────────────────────

def judge(run: Mapping[str, Any], line: Line, *, next_start: datetime | None, pr: Mapping[str, Any],
          now: datetime) -> tuple[str, datetime | None]:
    """One session's outcome, and when the PR cleared. *next_start* is the PR's next session, *pr* its entry in
    ``prs.json``."""
    word = m.group(1) if (m := _RESULT.match(str(run.get("result_line") or ""))) else ""
    if run.get("action") == "needs_human" or word == "cant_fix":
        return "handed_over", None
    if word == "blocked_by_dev":  # it found nothing of the PR's to fix (auditor/dev_blocked.py)
        return "unknown", None
    if (run.get("refused") or run.get("limited") or run.get("box_refused")) and not worked_usd(run):
        # pack_loop.CiResult.untried
        return "unknown", None
    if run.get("error") or not word:
        return "failed", None
    start = _at(run.get("started_at"))
    if start is None:
        return "unknown", None
    end = start + timedelta(seconds=float(run.get("duration_s") or 0))
    limit = min(next_start or now, now)
    was = str(run.get("state") or "")
    last = ""
    for i, (at, state) in enumerate(line):
        until = min(line[i + 1][0] if i + 1 < len(line) else limit, limit)
        if until <= start or at >= limit:
            continue
        # what it showed when the session started is the old head's: only a change since speaks for the push
        if at > start and _clear(state, at, until, was):
            return "cleared", at
        if at > end and state == was:  # blocked the same way again: what cleared it later wasn't this session
            return "still_blocked", None
        last = state
    if last == "closed":
        return "closed", None
    if next_start is None and pr.get("state") in ENDED:
        return ("cleared" if pr["state"] == "merged" else "closed"), None
    if not last:  # from before the state log
        return "unknown", None
    if next_start is not None:  # the loop starts another session only on a PR that is still blocked
        return "still_blocked", None
    return ("still_blocked" if last in BLOCKED and now - end > SETTLES else "waiting"), None


def sessions(output_dir: str | Path, *, now: datetime | None = None, lines: dict[str, Line] | None = None
             ) -> list[dict[str, Any]]:
    """Every fix and review session on an agent PR with its outcome, newest first."""
    from auditor.trailers import session_agent

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    lines = timelines(out) if lines is None else lines
    prs = _json(out / REPORT_DIR / PRS_NAME)
    runs = [r for f in (out / REPORT_DIR).glob("ci-[0-9]*.jsonl") for r in _rows(f) if r.get("url") and _at(r.get("started_at"))]
    runs.sort(key=lambda r: _at(r["started_at"]) or now)
    later: dict[str, datetime] = {}
    got = []
    for r in reversed(runs):
        url, start = str(r["url"]), _at(r["started_at"])
        line, pr = lines.get(url, []), prs.get(url) or {}
        outcome, cleared_at = judge(r, line, next_start=later.get(url), pr=pr, now=now)
        if start is not None:
            later[url] = start
        blocked = next((a for a, b in episodes(line, now) if start and a <= start and (b is None or b >= start)), None)
        model = str(r.get("model") or "")
        number = _PR.search(url)
        got.append({
            "url": url, "repo": str(r.get("repo") or ""), "number": int(number.group(1)) if number else 0,
            "was": str(r.get("state") or ""), "kind": "review" if r.get("action") == "review" else "fix",
            "agent": str(r.get("agent") or "") or (session_agent(model) if model else ""),
            "author": str(pr.get("author") or ""), "started_at": str(r["started_at"]),
            "minutes": round(float(r.get("duration_s") or 0) / 60, 1),
            "usd": round(float(r.get("cost_usd") or 0), 4), "billing": str(r.get("billing") or "api"),
            "outcome": outcome, "cleared_at": cleared_at.isoformat(timespec="seconds") if cleared_at else None,
            "blocked_hours": round((cleared_at - blocked).total_seconds() / 3600, 2) if cleared_at and blocked else None,
            "pr_state": line[-1][1] if line else str(pr.get("state") or ""),
            "result": (str(r.get("result_line") or "").removeprefix("RESULT: ") or str(r.get("error") or ""))[:300],
            "session_id": str(r.get("session_id") or ""), "bot": str(r.get("bot") or ""),
        })
    return got


def outcomes(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, str]:
    """``{session id: outcome}``, for the cost report. A merge with dev that needed no model has no session id: its
    key is when it started, as the action record writes it."""
    return {s["session_id"] or at.astimezone(UTC).isoformat(timespec="seconds"): s["outcome"]
            for s in sessions(output_dir, now=now) if (at := _at(s["started_at"])) is not None}


# ── the summaries ────────────────────────────────────────────────────────────

def tally(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Sessions counted by outcome, and the share of the judged ones that cleared their PR. No cost: trust reads it."""
    rows = list(rows)
    n = Counter(str(r["outcome"]) for r in rows)
    judged = sum(n[o] for o in JUDGED)
    return {"sessions": len(rows), "prs": len({r["url"] for r in rows}), **{o: n[o] for o in OUTCOMES},
            "judged": judged, "cleared_rate": round(n["cleared"] / judged, 4) if judged else None}


def _since(rows: Iterable[dict[str, Any]], since: datetime) -> list[dict[str, Any]]:
    return [r for r in rows if (at := _at(r["started_at"])) is not None and at >= since]


def trust(output_dir: str | Path, *, now: datetime | None = None, days: int = DAYS) -> dict[str, Any]:
    """The trust report's block: the clear rate over the last *days* days, in all and per agent."""
    now = now or datetime.now(UTC)
    rows = _since(sessions(output_dir, now=now), now - timedelta(days=days))
    return {"days": days, **tally(rows),
            "by_agent": {a: tally(r for r in rows if r["agent"] == a) for a in sorted({r["agent"] for r in rows})}}


def _money(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """API dollars, and per PR cleared. A plan-billed session's figure is no money spent, so it isn't in either."""
    paid = [r for r in rows if r["billing"] == "api"]
    cleared = len({r["url"] for r in paid if r["outcome"] == "cleared"})
    usd = sum(r["usd"] for r in paid)
    return {"usd": round(usd, 4), "usd_per_cleared": round(usd / cleared, 4) if cleared else None}


def _median(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 2) if xs else None


def scanner_status(bot: str) -> str:
    """The file in ``pack_loop/`` that holds *bot*'s last pass (:mod:`auditor.pr_scanner`)."""
    return f"pr_scanner-{bot}.json"


def last_pass(output_dir: str | Path, bot: str) -> dict[str, Any] | None:
    """*bot*'s last pass, and why each PR it left or put off has no session."""
    if not (d := _json(Path(output_dir) / REPORT_DIR / scanner_status(bot))):
        return None
    return {"started_at": str(d.get("started_at") or ""), "looked_at": int(d.get("looked_at") or 0),
            "stopped": str(d.get("stopped") or ""), "held": len(d.get("leased") or []),
            "merged": [str(u) for u in d.get("merged") or []],
            "closable": [str(u) for u in d.get("closable") or []],
            "waiting": [{"url": str(u), "why": str(w)} for k in ("left", "later") for u, w in (d.get(k) or {}).items()]}


def report(output_dir: str | Path, *, days: int = DAYS, agent: str = "", outcome: str = "", limit: int = 50,
           offset: int = 0, now: datetime | None = None) -> dict[str, Any]:
    """What ``GET /audit/prs/fixes.json`` answers: totals and agents over *days*, and one page of the sessions."""
    out = Path(output_dir)
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    lines = timelines(out)
    rows = _since(sessions(out, now=now, lines=lines), since)
    worked = {r["url"] for r in rows}
    prs = _json(out / REPORT_DIR / PRS_NAME)
    spans = []
    for u, line in lines.items():
        for a, b in episodes(line, now):
            pr = prs.get(u) or {}
            if b is None and pr.get("state") == "merged":  # the loop's pass saw the merge, so the log never did
                b = max(_at(pr.get("checked_at")) or a, a)
            elif b is None and (pr.get("state") == "closed" or (
                    pr.get("needs_human") and pr.get("source") != "registered")):
                continue  # closed, or handed to a person: no longer read (unblock.tracked), so not known to be blocked
            if b is None or b >= since:
                spans.append((u, a, b))
    shown = [r for r in rows if (not agent or r["agent"] == agent) and (not outcome or r["outcome"] == outcome)]
    agents = []
    for a in sorted({r["agent"] for r in rows}):
        mine = [r for r in rows if r["agent"] == a]
        agents.append({"agent": a, **tally(mine), **_money(mine),
                       "blocked_hours_median": _median([r["blocked_hours"] for r in mine if r["blocked_hours"] is not None])})
    return {
        "generated_at": now.isoformat(timespec="seconds"), "days": days,
        "totals": {**tally(rows), **_money(rows)},
        "blocked": {"cleared": sum(1 for *_, b in spans if b), "open": sum(1 for *_, b in spans if not b),
                    "cleared_without_session": sum(1 for u, _, b in spans if b and u not in worked),
                    "hours_median": _median([(b - a).total_seconds() / 3600 for _, a, b in spans if b])},
        "agents": agents,
        "fixes": shown[offset:offset + limit], "total": len(shown), "limit": limit, "offset": offset,
    }
