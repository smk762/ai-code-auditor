"""Manual harness-change metrics this host can compute from its own logs (``auditor/harness_changes.py``).

A ``manual:<name>`` metric was read by whoever recorded the change, so most were never read again. Those in
:data:`METRICS` are computed from the pack loop's run logs (``pack_loop/<date>.jsonl``), its archived session transcripts and the action
log.

A name is not a definition: ``pack_loop_resolve_rate`` was recorded once over every session and once over API-billed
Claude sessions only. So a formula may judge a change only when it gives the change's own recorded baseline, over the
7 or 14 days before it, to within :data:`TOLERANCE` (:func:`baseline`). Any other change stays a person's to observe.
A change recorded without a baseline gets the formula's value at that moment (``harness_changes.add``), so it
can be judged later.

Only rates, costs and percentiles over rows belong here. A count per night doesn't: a window that ends during a night
counts an unfinished one as whole, so a steady loop reads as a falling one.

**Noise.** Two weeks with no change between them still differ, and one night's rows rise and fall together (a refused
provider, a bad batch), so a margin from the row count is far too small. :func:`margin` resamples whole days. Tried on
14 real days dealt at random into two weeks (2026-12-20), where any verdict is a false alarm: with no margin about
half were "worse", with a margin from the rows 23 to 42%, from the days 2.5 to 5%. A metric is listed here only if it
passes that test at 10%: ``validate_patch_p95_s`` (13 to 20%) and ``validate_patch_429_and_422_share`` (9 to 11%) stay
a person's to read.
"""
from __future__ import annotations

import gzip
import json
import math
import random
import re
import zlib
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

    def sessions(self, since: datetime, until: datetime) -> list[Row]:
        """Pack sessions that ran."""
        if "sessions" not in self._kept:
            self._kept["sessions"] = [(at, r) for f in sorted((self.out / "pack_loop").glob("[0-9]*.jsonl"))
                                      for at, r in _rows(f, "started_at") if _ran(r)]
        return [r for at, r in self._kept["sessions"] if since <= at < until]

    def validations(self, since: datetime, until: datetime) -> list[Row]:
        from auditor.action_log import LOG_NAME

        if "validations" not in self._kept:
            self._kept["validations"] = [(at, r) for at, r in _rows(self.out / LOG_NAME, "at")
                                         if r.get("route") == "/audit/validate_patch"]
        return [r for at, r in self._kept["validations"] if since <= at < until]

    def transcripts(self, since: datetime, until: datetime) -> list[Row]:
        """Archived Claude Code sessions (``auditor/session_archive.py``), one row each, at the session's first dated
        line. The fix loop's sessions have no shell and are no rows."""
        if "transcripts" not in self._kept:
            files = sorted((self.out / "pack_loop" / "transcripts").glob("*.jsonl.gz"))
            self._kept["transcripts"] = [got for f in files if (got := _transcript(f)) is not None]
        return [r for at, r in self._kept["transcripts"] if since <= at < until]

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


# `ai-audit prompt-gate <dir>` or `python -m auditor.prompt_gate <dir>` as a command, not as text a grep looks for
_GATE_RUN = re.compile(r"(?:^|[;&|(\s])(?:\S*/)?(?:ai-audit\s+prompt-gate|python[\d.]*\s+-m\s+auditor\.prompt_gate)\b"
                       r"(?![^;&|\n]*\s(?:-h|--help)\b)")
_GATE_REFUSED = "an agent session can't do this"  # agent_tokens.refuse_agent_session


def _transcript(path: Path) -> tuple[datetime, Row] | None:
    """One archived session: whether it ran the prompt gate from its shell and wasn't refused (so it got a verdict, or
    an error on the way to one). A file that can't be read, or holds no dated line, is no session."""
    at, ran, refused = None, set(), set()
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if (at is not None and "prompt-gate" not in line
                        and "prompt_gate" not in line and _GATE_REFUSED not in line):
                    continue  # the only lines that can hold a run or refusal of the gate
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                at = at or _time(row.get("timestamp") or "")
                message = row.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                for part in content if isinstance(content, list) else []:
                    if not isinstance(part, dict):
                        continue
                    command = part.get("input", {}).get("command") if isinstance(part.get("input"), dict) else None
                    if part.get("type") == "tool_use" and isinstance(command, str) and _GATE_RUN.search(command):
                        ran.add(part.get("id"))
                    elif part.get("type") == "tool_result" and _GATE_REFUSED in json.dumps(part.get("content")):
                        refused.add(part.get("tool_use_id"))
    except (OSError, EOFError, ValueError, zlib.error):  # zlib.error: a valid header over damaged deflate data
        return None
    return None if at is None else (at, {"session": path.name, "gate_verdict": bool(ran - refused)})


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
    # An event that should never happen, read 0 before the change: one after it is the finding, however rare. Chance
    # explains none of it, so its margin is 0 (it still needs both windows' days)
    tripwire: bool = False


_RESOLVE_USD = Metric("sessions", "down", 30, "API spend per pack resolved; n is resolved packs", _usd_per_resolve)
METRICS: dict[str, Metric] = {
    "pack_loop_resolve_rate": Metric("sessions", "up", 30, "share of all pack sessions that end resolved",
                                     lambda r, _s, _u: _share(r, _resolved)),
    "pack_loop_hit_rate": Metric("sessions", "up", 30, "share of all pack sessions that are a hit (the run log's)",
                                 lambda r, _s, _u: _share(r, lambda x: bool(x.get("hit")))),
    "pack_loop_usd_per_session": Metric("sessions", "down", 10, "API spend per API-billed session", _usd_per_session),
    "pack_loop_usd_per_resolve": _RESOLVE_USD,
    "pack_loop_usd_per_resolved_pack": _RESOLVE_USD,
    # An agent session is refused the gate (prompt_gate.main), so this reads 0 unless one got past the refusal
    "prompt_gate_agent_verdict_share": Metric(
        "transcripts", "down", 100, "share of archived agent sessions that ran prompt-gate and were not refused",
        lambda r, _s, _u: _share(r, lambda x: bool(x.get("gate_verdict"))), tripwire=True),
    "validate_patch_hours_per_week": Metric("validations", "down", 500, "hours of validate_patch a week",
                                            _hours_per_week),
}


def _starts(since: datetime, until: datetime) -> list[datetime]:
    day = timedelta(days=1)
    return [since + i * day for i in range((until - since) // day)]


def _whole(logs: Logs, kind: str, at: datetime) -> bool:
    """Whether the log already ran at both ends of the day starting at *at*. One it begins partway through is a
    truncated sample, not a day."""
    day = timedelta(days=1)
    return logs.covers(kind, at) and logs.covers(kind, at + day - timedelta(microseconds=1))


def read(logs: Logs, name: str, since: datetime, until: datetime) -> dict[str, Any]:
    """The metric over [*since*, *until*), from the first whole day the log covers. A day the log begins partway
    through is not a day (:func:`_days`), and its rows are not in the reading: left in, they move the value while the
    margin, taken from the whole days, stays 0."""
    m = METRICS[name]
    whole = [at for at in _starts(since, until) if _whole(logs, m.kind, at)]
    since = whole[0] if whole else until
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
    # with too few days there is no margin to judge by: a person's to read, not a verdict that can only be insufficient
    if found and not _enough(_days(logs, name, at - timedelta(days=found["days"]), at)):
        return None
    return found


MIN_DAYS = 3  # a side with fewer days of work has no spread to speak of
RESAMPLES = 400
# Student's t, one-sided 95%, by degrees of freedom: with a week a side the normal's 1.645 is too small
_T95 = {4: 2.132, 5: 2.015, 6: 1.943, 7: 1.895, 8: 1.860, 9: 1.833, 10: 1.812, 12: 1.782, 15: 1.753, 20: 1.725, 30: 1.697}


def _days(logs: Logs, name: str, since: datetime, until: datetime) -> list[list[Row]]:
    """A window's rows by whole 24-hour day (a part day at its end isn't one). A day before the log began, or one it
    begins partway through, is no day; a later one with no rows is."""
    kind, day = METRICS[name].kind, timedelta(days=1)
    return [getattr(logs, kind)(at, at + day) for at in _starts(since, until) if _whole(logs, kind, at)]


def _enough(days: list[list[Row]]) -> bool:
    return sum(map(bool, days)) >= MIN_DAYS


def _spread(logs: Logs, name: str, since: datetime, until: datetime) -> tuple[float, int] | None:
    """(the standard error of a window's reading, its days), from resampling its days; None with fewer than
    :data:`MIN_DAYS` that have rows."""
    m, days = METRICS[name], _days(logs, name, since, until)
    if not _enough(days):
        return None
    rng, values = random.Random(0), []  # seeded: the same logs give the same verdict
    start, end = since, since + timedelta(days=len(days))
    for _ in range(RESAMPLES):
        value, _n = m.read([r for d in rng.choices(days, k=len(days)) for r in d], start, end)
        if value is not None:
            values.append(value)
    if len(values) < RESAMPLES / 2:
        return None
    mean = sum(values) / len(values)
    k = len(days)
    # resampling k days understates the spread by (k - 1) / k
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1) * k / (k - 1)), k


def margin(logs: Logs, name: str, before: tuple[datetime, datetime], after: tuple[datetime, datetime]) -> float | None:
    """The largest difference between the two windows that chance alone explains (one-sided 95%), or None when either
    has too few days to tell."""
    a, b = _spread(logs, name, *before), _spread(logs, name, *after)
    if a is None or b is None:
        return None
    if METRICS[name].tripwire:
        return 0.0
    df = a[1] + b[1] - 2
    return round(_T95[max(k for k in _T95 if k <= max(df, 4))] * math.hypot(a[0], b[0]), 4)
