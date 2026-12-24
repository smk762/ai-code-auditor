"""Each plan window's burn rate against its time to reset (#1161): spare capacity, or running out before the reset.

A plan window is an allowance that starts again on its own clock: Antigravity's 5-hour and weekly quotas, a chat
plan's weekly limit. :mod:`auditor.provider_usage` keeps only the latest answer for each, and a rate needs more than
one, so every reading is also appended here, to ``plan_window_readings.jsonl`` beside the spend ledger (the timer's
process on the host writes it, the API container reads it, as with the ledger file itself):

- the Antigravity collector appends one line per window on every successful read (``source: collector``);
- a person records what a provider's own page says with ``ai-audit provider-usage reading`` (``source: person``): no
  provider gives us a plan's used share, so those windows have nothing else. :data:`EXPECTED` lists the windows that
  are shown as unknown until someone does.

A reading is dropped a day after its window reset (it can't be compared with anything after the reset), or after
:data:`KEEP_DAYS`; the newest of each window stays however old, so its row says "stale" instead of vanishing.

:func:`report` works out every figure the page shows; the page only prints them. Per window:

- ``used_pct``/``left_pct``: as last read; null when nothing was read, the provider didn't say, or the window has
  reset since (what was used before a reset says nothing now). Never 0 for "unknown".
- ``so_far``: used % divided by the hours since the window began (its reset time minus its length), when both are
  known. One reading is enough for it: it describes the window up to the reading, and projects nothing.
- ``recent``: the rate between the first and last reading of the last :data:`RECENT_HOURS` (the whole window for a
  shorter one, and for a person's readings, which are days apart; a monthly window, whose own length varies, counts
  as :data:`MONTH_HOURS` here). Only readings of the current window count: the
  chain stops at a reading whose reset time had passed by the next one, or where the used share fell. Below
  :data:`MIN_READINGS` readings, or a span under :data:`MIN_SPAN_SHARE` of that period (30 minutes at least), there
  is no rate: two readings a few minutes apart are not a forecast.
- ``projection``: the recent rate carried from the last reading to the reset: use at the reset, what would be left
  unused, the rate that would use it all, and when it runs out if that is before the reset. None, with
  ``no_projection`` saying why, when there is no recent rate, no reset time, a stale reading (older than
  :data:`STALE_AFTER_S` for its source) or a reset since the reading. ``at_so_far_rate`` is the check on it: the same
  reading carried on at the ``so_far`` rate instead, and whether that gives the same verdict. None when that rate is.
- ``verdict``: ``spare`` (projected to reset at or under :data:`SPARE_BELOW_PCT`), ``running_out`` (projected to
  reach 100% before the reset, or already there), ``on_track`` between them, ``spent`` at 100% already when nothing
  can be projected; None without a projection.
  Spare capacity is information, not a fault: nothing here raises an alert.

Not here yet: an estimate between a person's readings from the ledger's usage, and the monthly caps (the Budget
page projects those from the ledger).
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from auditor.decisions import locked
from auditor.fsutil import append_line, atomic_write_text
from auditor.provider_usage import iso
from auditor.spend_ledger import DEFAULT_PATH
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

HISTORY_NAME = "plan_window_readings.jsonl"
HOUR = 3600
DAY = 86400
KEEP_DAYS = 40
KEEP_AFTER_RESET_S = DAY
TIME_BELOW = 32_503_680_000.0  # the year 3000: a stored time at or past it is not one a reading can have
PRUNE_BATCH = 200  # rewrite the file only once this many lines can go; otherwise append

WINDOW_HOURS: dict[str, float] = {"5h": 5.0, "weekly": 168.0}  # a window's length; any other is unknown
# A month's length varies, so nothing is placed by it (no start, no share of the window to come). It still sets the
# period of a monthly window's rate, and so the least span its readings must cover.
MONTH_HOURS = 720.0
RECENT_HOURS = 24.0  # a whole day, so one busy night or one idle afternoon alone doesn't set the rate
MIN_READINGS = 3
MIN_SPAN_SHARE = 0.25
MIN_SPAN_HOURS = 0.5
SPARE_BELOW_PCT = 80.0
STALE_AFTER_S = {"collector": HOUR, "person": DAY}
RESET_DROP_PCT = 0.5  # the used share falling by more than this between two readings is a reset, not rounding

# A person's readings: the provider accounts with a plan, and the name each plan's windows are grouped under.
PLAN_GROUPS = {"anthropic": "Claude plan", "xai": "Grok plan", "gemini": "Gemini plan", "openai": "OpenAI plan"}
PERSON_WINDOWS = ("5h", "weekly", "monthly")
# The furthest away a person's reading may put the reset: the window's length (the longest month), and an hour for a
# page that rounds its time. Further than that is a wrong day, month or year, and every figure would follow it.
RESET_WITHIN_HOURS = {"5h": 5.0 + 1, "weekly": 168.0 + 1, "monthly": 31 * 24.0 + 1}
# Shown as unknown until a person records a reading.
EXPECTED = (("anthropic", "Claude plan", "5h"), ("anthropic", "Claude plan", "weekly"), ("xai", "Grok plan", "weekly"))

NO_PROJECTION = {
    "no_reading": "no reading yet",
    "not_reported": "the provider didn't say how much is used",
    "reset_since_reading": "the window has reset since it was read",
    "stale": "the last reading is too old to project from",
    "no_reset_time": "no reset time: the window hasn't started, or the provider didn't give one",
    "too_few_readings": "too few readings of this window for a rate",
    "span_too_short": "the readings of this window cover too short a time for a rate",
    "spent": "all of it is used",
}


@dataclass(frozen=True, slots=True)
class Reading:
    at: float
    provider: str
    group: str
    window: str
    used_pct: float | None  # None: the provider didn't say
    resets_at: float | None  # None: an unused window has no reset
    source: str = "collector"
    note: str = ""

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.provider, self.group, self.window)


def history_path(ledger_path: str | Path | None = None) -> Path:
    """The history file beside the spend ledger at *ledger_path* (default: the configured ledger)."""
    return Path(ledger_path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH).with_name(HISTORY_NAME)


def _num(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("not a number")
    try:
        value = float(v)
    except OverflowError as exc:  # an integer past what a float holds
        raise ValueError("not a number") from exc
    if not math.isfinite(value):
        raise ValueError("not a number")
    return value


def _time(v: Any) -> float:
    """*v* as a time in seconds. One no date can show (milliseconds, a year past 9999) would break every row, so it
    is refused here, with its line."""
    ts = _num(v)
    if not 0 <= ts < TIME_BELOW:
        raise ValueError("not a time")
    return ts


def load(path: str | Path | None = None) -> list[Reading]:
    """Every stored reading, oldest first. A line that can't be read is skipped (and logged), never guessed."""
    p = Path(path) if path else history_path()
    try:  # lenient: a bad byte spoils its own line (skipped below), not the whole history
        text = read_text_lenient(p)
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("plan window readings %s unreadable: %s", p, exc)
        return []
    out, bad = [], 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            out.append(Reading(at=_time(d["at"]), provider=str(d["provider"]), group=str(d["group"]),
                               window=str(d["window"]), used_pct=None if d["used_pct"] is None else _num(d["used_pct"]),
                               resets_at=None if d["resets_at"] is None else _time(d["resets_at"]),
                               source=str(d.get("source") or "collector"), note=str(d.get("note") or "")))
        except (ValueError, KeyError, TypeError):
            bad += 1
    if bad:
        logger.warning("plan window readings %s: %d unreadable line(s) skipped", p, bad)
    return sorted(out, key=lambda r: r.at)


def _line(r: Reading) -> str:
    return json.dumps(asdict(r), separators=(",", ":"), ensure_ascii=False)


def _prunable(readings: list[Reading], now: float) -> set[int]:
    """Indexes of the readings no figure can use any more (module docstring). The newest of each window stays."""
    newest: dict[tuple[str, str, str], int] = {}
    for i, r in enumerate(readings):
        newest[r.key] = i
    out = set()
    for i, r in enumerate(readings):
        over = (r.resets_at if r.resets_at is not None else r.at) < now - KEEP_AFTER_RESET_S
        if i != newest[r.key] and (over or r.at < now - KEEP_DAYS * DAY):
            out.add(i)
    return out


def record(readings: list[Reading], *, path: str | Path | None = None, now: float | None = None) -> None:
    """Append *readings* to the history, and drop what has aged out once enough has."""
    if not readings:
        return
    p = Path(path) if path else history_path()
    at = time.time() if now is None else now
    with locked(p):
        have = load(p)
        gone = _prunable(have + readings, at)
        if len(gone) >= PRUNE_BATCH:
            keep = [r for i, r in enumerate(have + readings) if i not in gone]
            atomic_write_text(p, "".join(_line(r) + "\n" for r in keep))
            return
        for r in readings:
            append_line(p, _line(r))


def record_person(provider: str, window: str, used_pct: float, resets_at: str, *, group: str = "", note: str = "",
                  path: str | Path | None = None, now: float | None = None) -> Reading:
    """Store what a person read on a provider's own page, taken now. Raises ValueError on anything it can't use."""
    at = time.time() if now is None else now
    if provider not in PLAN_GROUPS:
        raise ValueError(f"provider must be one of {', '.join(PLAN_GROUPS)}")
    if window not in PERSON_WINDOWS:
        raise ValueError(f"window must be one of {', '.join(PERSON_WINDOWS)}")
    if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)) or not 0 <= used_pct <= 100:
        raise ValueError("used % must be a number from 0 to 100")
    try:
        when = datetime.fromisoformat(resets_at.strip())
    except ValueError as exc:
        raise ValueError("the reset time must be an ISO date and time, e.g. 2026-12-28T09:00:00+00:00") from exc
    if when.tzinfo is None:
        raise ValueError("the reset time needs its UTC offset (or Z): a bare time could be any zone")
    if when.timestamp() <= at:
        raise ValueError("the reset time is in the past: read the window again after its reset")
    if when.timestamp() - at > RESET_WITHIN_HOURS[window] * HOUR:
        raise ValueError(f"the reset time is further away than a {window} window is long: check its date")
    group = " ".join(group.split())[:80] or PLAN_GROUPS[provider]
    reading = Reading(at=at, provider=provider, group=group, window=window, used_pct=round(float(used_pct), 2),
                      resets_at=when.timestamp(), source="person", note=" ".join(note.split())[:200])
    record([reading], path=path, now=at)
    return reading


# ── the figures ──────────────────────────────────────────────────────────────

def _r(v: float, places: int = 2) -> float:
    return round(v, places) + 0.0  # no -0.0


def _span(hours: float) -> str:
    return f"{hours / 24:.1f} days" if hours >= 48 else f"{hours:.1f} h"


def _pct(v: float) -> str:
    return f"{v:.0f}%" if abs(v - round(v)) < 0.05 else f"{v:.1f}%"


def _current(known: list[tuple[Reading, float]]) -> list[tuple[Reading, float]]:
    """The readings of the window the last of *known* (oldest first, each with its used share) is in."""
    out = [known[-1]]
    for r, used in reversed(known[:-1]):
        after, after_used = out[-1]
        if (r.resets_at is not None and r.resets_at <= after.at) or used > after_used + RESET_DROP_PCT:
            break
        out.append((r, used))
    return out[::-1]


def _recent(chain: list[tuple[Reading, float]], length: float | None) -> tuple[dict[str, Any], str | None]:
    """The recent rate of *chain* (one window's readings, oldest first), and the code of why there is none."""
    last, used = chain[-1]
    whole = last.source == "person"
    if whole:
        period = length or (MONTH_HOURS if last.window == "monthly" else RECENT_HOURS)
    else:
        period = min(RECENT_HOURS, length or RECENT_HOURS)
    picked = chain if whole else [c for c in chain if c[0].at >= last.at - period * HOUR]
    first, used_first = picked[0]
    need = max(MIN_SPAN_HOURS, MIN_SPAN_SHARE * period)
    span = (last.at - first.at) / HOUR
    out = {"pct_per_hour": None, "readings": len(picked), "span_hours": _r(span), "since": iso(first.at),
           "until": iso(last.at), "used_from_pct": used_first, "used_to_pct": used,
           "period_hours": period, "min_readings": MIN_READINGS, "min_span_hours": _r(need), "reason": None}
    code = "too_few_readings" if len(picked) < MIN_READINGS else "span_too_short" if span < need else None
    if code == "too_few_readings":
        out["reason"] = f"{len(picked)} reading{'' if len(picked) == 1 else 's'} of this window, {MIN_READINGS} needed"
    elif code:
        out["reason"] = f"the readings cover {_span(span)}, {_span(need)} needed"
    else:
        out["pct_per_hour"] = _r(max(used - used_first, 0.0) / span, 4)
    return out, code


def _carry(last: Reading, used: float, rate: float, resets_at: float) -> tuple[float, float | None, str]:
    """*rate* carried from the last reading to the reset: the use at the reset, when it runs out if that comes first,
    and the verdict. Already at or over 100% ran out at the reading, even if the rate has since stopped."""
    projected = used + rate * (resets_at - last.at) / HOUR
    if used >= 100:
        # Clamp to the reading: a stopped rate must not say on_track, and a positive rate must not date it earlier.
        return projected, last.at, "running_out"
    if rate > 0 and projected >= 100:
        return projected, last.at + (100 - used) / rate * HOUR, "running_out"
    return projected, None, "spare" if projected <= SPARE_BELOW_PCT else "on_track"


def _row(key: tuple[str, str, str], readings: list[Reading], now: float) -> dict[str, Any]:
    provider, group, window = key
    length = WINDOW_HOURS.get(window)
    row: dict[str, Any] = {
        "provider": provider, "group": group, "window": window, "window_hours": length, "used_pct": None,
        "left_pct": None, "resets_at": None, "resets_in_hours": None, "window_left_pct": None, "stale": False,
        "reading": None, "so_far": None, "recent": None, "projection": None, "no_projection": None, "verdict": None,
        "summary": ""}

    def without(code: str, detail: str = "") -> dict[str, Any]:
        row["no_projection"] = {"code": code, "text": detail or NO_PROJECTION[code]}
        state = "Unknown" if row["used_pct"] is None else f"{_pct(row['left_pct'])} left"
        if row["used_pct"] is not None and row["window_left_pct"] is not None:
            state += f" with {_pct(row['window_left_pct'])} of the window to go"
        row["summary"] = f"{state}; no projection: {row['no_projection']['text']}."
        return row

    if not readings:
        row["summary"] = "Unknown: no reading yet."
        row["no_projection"] = {"code": "no_reading", "text": NO_PROJECTION["no_reading"]}
        return row
    last = readings[-1]
    row["reading"] = {"used_pct": last.used_pct, "resets_at": iso(last.resets_at), "read_at": iso(last.at),
                      "age_minutes": _r(max(now - last.at, 0.0) / 60, 1), "source": last.source, "note": last.note}
    if last.resets_at is not None and last.resets_at <= now:
        row["stale"] = True
        return without("reset_since_reading")
    row["stale"] = now - last.at > STALE_AFTER_S.get(last.source, HOUR)
    if last.resets_at is not None:
        row["resets_at"] = iso(last.resets_at)
        row["resets_in_hours"] = _r((last.resets_at - now) / HOUR)
        if length:
            row["window_left_pct"] = _r(min(max((last.resets_at - now) / (length * HOUR), 0.0), 1.0) * 100, 1)
    if last.used_pct is None:
        return without("not_reported")
    row["used_pct"], row["left_pct"] = last.used_pct, _r(100 - last.used_pct)

    so_far = None  # unrounded, for the projection
    if length and last.resets_at is not None:
        started = last.resets_at - length * HOUR
        elapsed = (last.at - started) / HOUR
        ok = 0.1 <= elapsed <= length
        so_far = last.used_pct / elapsed if ok else None
        row["so_far"] = {"pct_per_hour": None if so_far is None else _r(so_far, 4),
                         "started_at": iso(started), "elapsed_hours": _r(elapsed),
                         "reason": None if ok else "the reset time and the window's length don't place its start"}
    row["recent"], why = _recent(_current([(r, r.used_pct) for r in readings if r.used_pct is not None]), length)

    # Already used up, but a forecast still has to say when. Carrying it (including a stopped rate) is what reports
    # running_out at the reading; without that, a full window that can be projected never gets a run-out time.
    if last.used_pct >= 100 and (row["stale"] or last.resets_at is None or why):
        row["verdict"] = "spent"
        return without("spent")
    if row["stale"]:
        return without("stale", f"the last reading is {_span((now - last.at) / HOUR)} old")
    if last.resets_at is None:
        return without("no_reset_time")
    if why:
        return without(why, row["recent"]["reason"])

    rate = row["recent"]["pct_per_hour"]
    to_reset = (last.resets_at - last.at) / HOUR
    projected, runs_out, row["verdict"] = _carry(last, last.used_pct, rate, last.resets_at)
    other = None
    if so_far is not None:
        p, out, verdict = _carry(last, last.used_pct, so_far, last.resets_at)
        other = {"projected_used_pct": _r(p), "runs_out_at": iso(out), "verdict": verdict,
                 "agrees": verdict == row["verdict"]}
    row["projection"] = {
        "basis": "recent", "hours_to_reset": _r(to_reset), "projected_used_pct": _r(projected),
        "spare_pct": _r(max(100 - projected, 0.0)), "use_all_pct_per_hour": _r((100 - last.used_pct) / to_reset, 4),
        "runs_out_at": iso(runs_out),
        "runs_out_hours_before_reset": None if runs_out is None else _r((last.resets_at - runs_out) / HOUR),
        "at_so_far_rate": other}
    basis = f"({row['recent']['readings']} readings over {_span(row['recent']['span_hours'])})"
    if runs_out is not None:
        row["summary"] = (f"At the recent rate this window runs out "
                          f"{_span(row['projection']['runs_out_hours_before_reset'])} before it resets {basis}.")
    elif row["verdict"] == "spare":
        row["summary"] = (f"At the recent rate {_pct(100 - projected)} is left unused at the reset; "
                          f"{row['projection']['use_all_pct_per_hour']:.2f}% an hour would use it all {basis}.")
    else:
        row["summary"] = f"At the recent rate it reaches {_pct(projected)} by the reset {basis}."
    return row


def report(path: str | Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Every plan window with a reading, and each of :data:`EXPECTED` without one, with the figures above."""
    at = now.timestamp() if now else time.time()
    by_key: dict[tuple[str, str, str], list[Reading]] = {key: [] for key in EXPECTED}
    for r in load(path):
        if r.at <= at:  # a reading dated after "now" (a clock set back) is not evidence yet
            by_key.setdefault(r.key, []).append(r)
    return {"generated_at": iso(at),
            "rules": {"min_readings": MIN_READINGS, "min_span_share": MIN_SPAN_SHARE, "min_span_hours": MIN_SPAN_HOURS,
                      "recent_hours": RECENT_HOURS, "spare_below_pct": SPARE_BELOW_PCT,
                      "stale_after_minutes": {k: v / 60 for k, v in STALE_AFTER_S.items()}},
            "windows": [_row(key, by_key[key], at) for key in sorted(by_key)]}


def lines(rep: dict[str, Any]) -> list[str]:
    """Plain text for ``ai-audit provider-usage windows``."""
    out = []
    for w in rep["windows"]:
        read = w["reading"]
        when = f" (read {read['read_at']}{', stale' if w['stale'] else ''})" if read else ""
        out.append(f"{w['provider']} · {w['group']} · {w['window'] or '(window not given)'}: {w['summary']}{when}")
    return out
