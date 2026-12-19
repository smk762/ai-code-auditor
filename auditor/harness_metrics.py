"""Manual harness-change metrics this host can compute from its own logs (``auditor/harness_changes.py``).

A ``manual:<name>`` metric was read by whoever recorded the change, so most were never read again. Those in
:data:`METRICS` are computed from the pack loop's run logs (``pack_loop/<date>.jsonl``) and the action log.

A name is not a definition: ``pack_loop_resolve_rate`` was recorded once over every session and once over API-billed
Claude sessions only. So a formula may judge a change only when it gives the change's own recorded baseline, over the
7 or 14 days before it, to within :data:`TOLERANCE` (:func:`baseline`). Any other change stays a person's to observe.
A change recorded without a baseline gets the formula's value at that moment (``harness_changes.add``), so it
can be judged later.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor.textio import read_text_lenient

TOLERANCE = 0.05  # relative; five of the recorded metrics reproduce within 3.6% (2026-12-19)
BASELINE_DAYS = (7, 14)
Row = dict[str, Any]


def _time(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _rows(path: Path, key: str) -> Iterator[tuple[datetime, Row]]:
    try:
        text = read_text_lenient(path)
    except OSError:
        return
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (at := _time(row.get(key))) is not None:
            yield at, row


@dataclass
class Logs:
    """The logs under one output dir, each read once."""

    out: Path
    _kept: dict[str, list[tuple[datetime, Row]]] = field(default_factory=dict)

    def picks(self, since: datetime, until: datetime) -> list[Row]:
        """Every pick the pack loop logged: the sessions, and those skipped or refused before one ran (not a CI fix)."""
        if "picks" not in self._kept:
            self._kept["picks"] = [(at, r) for f in sorted((self.out / "pack_loop").glob("[0-9]*.jsonl"))
                                   for at, r in _rows(f, "started_at")]
        return [r for at, r in self._kept["picks"] if since <= at < until]

    def sessions(self, since: datetime, until: datetime) -> list[Row]:
        """Pack sessions that ran."""
        if "sessions" not in self._kept:
            self.picks(since, since)
            self._kept["sessions"] = [(at, r) for at, r in self._kept["picks"] if _ran(r)]
        return [r for at, r in self._kept["sessions"] if since <= at < until]

    def validations(self, since: datetime, until: datetime) -> list[Row]:
        from auditor.action_log import LOG_NAME

        if "validations" not in self._kept:
            self._kept["validations"] = [(at, r) for at, r in _rows(self.out / LOG_NAME, "at")
                                         if r.get("route") == "/audit/validate_patch"]
        return [r for at, r in self._kept["validations"] if since <= at < until]

    def covers(self, kind: str, since: datetime) -> bool:
        """Whether the log already ran at *since*: a window that starts before it is part empty."""
        getattr(self, kind)(since, since)
        return bool(self._kept[kind]) and min(at for at, _ in self._kept[kind]) <= since


Reading = tuple[float | None, int]


def _share(rows: list[Row], test: Callable[[Row], bool]) -> Reading:
    return (sum(map(test, rows)) / len(rows) if rows else None), len(rows)


def _ran(r: Row) -> bool:
    """Whether a session ran for this pick. One that timed out, or whose output didn't parse, has no id: it failed all
    the same, and an API-billed one is charged at its cap (``pack_loop._unpriced``)."""
    if r.get("preflight"):
        return False
    return bool(r.get("session_id") or r.get("is_error") and (
        r.get("cost_usd") or str(r.get("error") or "").startswith("session timed out")))


def _resolved(r: Row) -> bool:
    return r.get("status_after") == "resolved"


def _usd(rows: list[Row]) -> float:
    """Money only: a plan-billed session's cost is Claude Code's estimate."""
    return sum(float(r.get("cost_usd") or 0) for r in rows if r.get("billing") != "plan")


def _usd_per_session(rows: list[Row], _since: datetime, _until: datetime) -> Reading:
    paid = [r for r in rows if r.get("billing") != "plan"]
    return (_usd(paid) / len(paid) if paid else None), len(paid)


def _usd_per_resolve(rows: list[Row], _since: datetime, _until: datetime) -> Reading:
    paid = [r for r in rows if r.get("billing") != "plan"]
    n = sum(map(_resolved, paid))
    return (_usd(paid) / n if n else None), n


def _per_night(rows: list[Row], since: datetime, _until: datetime) -> Reading:
    """Days of 24 hours from *since*, not dates: a window that opens at noon touches one date more than it has days,
    which would dilute a short window more than a long one. A day whose every pick was refused counts, with none."""
    nights = {(at - since) // timedelta(days=1) for r in rows if (at := _time(r["started_at"])) is not None}
    return (sum(_ran(r) and _resolved(r) for r in rows) / len(nights) if nights else None), len(nights)


def _p95_s(rows: list[Row], _since: datetime, _until: datetime) -> Reading:
    ms = sorted(float(r.get("ms") or 0) for r in rows if r.get("status") == 200)
    return (ms[int(0.95 * (len(ms) - 1))] / 1000 if ms else None), len(ms)


def _hours_per_week(rows: list[Row], since: datetime, until: datetime) -> Reading:
    weeks = (until - since) / timedelta(days=7)
    return (sum(float(r.get("ms") or 0) for r in rows) / 3.6e6 / weeks if rows and weeks else None), len(rows)


@dataclass(frozen=True)
class Metric:
    kind: str  # the Logs method that gives its rows
    better: str
    min_n: int
    what: str
    read: Callable[[list[Row], datetime, datetime], Reading]  # the rows of a window, its start and its end


_RESOLVE_USD = Metric("sessions", "down", 30, "API spend per pack resolved; n is resolved packs", _usd_per_resolve)
_NIGHT = Metric("picks", "up", 5, "packs resolved per 24 hours the loop ran in; n is those days", _per_night)
METRICS: dict[str, Metric] = {
    "pack_loop_resolve_rate": Metric("sessions", "up", 30, "share of all pack sessions that end resolved",
                                     lambda r, _s, _u: _share(r, _resolved)),
    "pack_loop_hit_rate": Metric("sessions", "up", 30, "share of all pack sessions that are a hit (the run log's)",
                                 lambda r, _s, _u: _share(r, lambda x: bool(x.get("hit")))),
    "pack_loop_usd_per_session": Metric("sessions", "down", 10, "API spend per API-billed session", _usd_per_session),
    "pack_loop_usd_per_resolve": _RESOLVE_USD,
    "pack_loop_usd_per_resolved_pack": _RESOLVE_USD,
    "pack_loop_resolved_per_night": _NIGHT,
    "resolved_packs_per_night": _NIGHT,
    "validate_patch_p95_s": Metric("validations", "down", 300, "95th percentile of answered runs, seconds", _p95_s),
    "validate_patch_429_and_422_share": Metric("validations", "down", 300, "share of requests refused 429 or 422",
                                               lambda r, _s, _u: _share(r, lambda x: x.get("status") in (422, 429))),
    "validate_patch_hours_per_week": Metric("validations", "down", 500, "hours of validate_patch a week",
                                            _hours_per_week),
}


def read(logs: Logs, name: str, since: datetime, until: datetime) -> dict[str, Any]:
    m = METRICS[name]
    value, n = m.read(getattr(logs, m.kind)(since, until), since, until)
    return {"value": None if value is None else round(value, 4), "n": n}


def now_reading(logs: Logs, name: str, at: datetime) -> dict[str, Any]:
    """The baseline for a change made *at*, over the longest window the log covers."""
    m = METRICS[name]
    for days in BASELINE_DAYS[::-1]:
        if logs.covers(m.kind, at - timedelta(days=days)):
            return {**read(logs, name, at - timedelta(days=days), at), "min_n": m.min_n}
    return {"value": None, "n": None, "min_n": m.min_n}


def baseline(logs: Logs, name: str, at: datetime, recorded: Any, min_n: int = 0) -> dict[str, Any] | None:
    """The reading before *at* that reproduces the *recorded* value, or None: then this formula isn't the one the
    change was recorded with, or the log doesn't reach back, and it may not judge it. When both windows do, the first
    with *min_n* rows, else the longer one: a thin week never hides a fortnight that is enough."""
    if not isinstance(recorded, int | float) or isinstance(recorded, bool):
        return None
    found = None
    for days in BASELINE_DAYS:
        got = read(logs, name, at - timedelta(days=days), at)
        if got["value"] is not None and abs(got["value"] - recorded) <= TOLERANCE * abs(recorded):
            found = {**got, "days": days}
            if got["n"] >= min_n:
                break
    return found
