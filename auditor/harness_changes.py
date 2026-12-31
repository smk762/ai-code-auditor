"""Harness change log (#223): each change to the harness, the metric that should judge it, and what it did.

The harness is what agents and the scan run inside: the scan and class prompts, guards and their seeds, the
evidence bar, the autonomy thresholds. A change to any of them is a claim to be measured
(*Self-Improvement Memory*, arXiv:2611.18856). ``reports/harness_changes.jsonl`` is append-only and holds three
kinds of line:

- ``change``: what changed and why, the metric that judges it, the expected effect (``better``: the metric
  moves its good way; ``hold``: it doesn't get worse), the earliest date it can be judged (``judge_after``),
  a ``problem`` tag grouping changes aimed at the same recurring problem, the metric's value when the
  change was recorded (``before``), and optionally the ``gulf`` the change targets (#636, ``GULFS``):
  ``comprehension`` (we hadn't read enough real inputs or outputs), ``specification`` (the prompt or rule never
  said what we want) or ``generalization`` (it said so clearly and the model still slips: examples, a guard or a
  check). The report counts verdicts by gulf, so the log shows which kind of fix tends to work.
- ``observation``: the metric's value later, with its sample, and a verdict.
- ``spend``: a cost paid for the change after it was recorded, outside the spend ledger (``harness-change
  spend``), such as a model eval that doesn't write to the ledger.

Spend against gain: a change may also say what it costs and what it should buy. ``spend`` on the change line
is a ledger query (``lanes`` and/or ``note_prefix``, a ``since``/``until`` window defaulting to the change's
own, from ``at`` to ``judge_after``, and the ``profile`` it was recorded in), plus ``usd`` paid elsewhere.
The ledger is read when the log is read (:func:`spend_of`), so spend that accrues after the change is counted
without rewriting its line; a ``spend`` line adds a cost the ledger never saw. An entry that names no spend,
or whose ledger can't be read, has spend ``None`` (unknown), never $0. ``expected_effect`` is the gain hoped
for in the metric's units and ``expected_value`` what it is worth in words. The report's ``usd_per_unit`` is
spend over the observed gain, only when both exist, the gain is positive and the verdict isn't
``insufficient``.

How long to wait depends on how the metric is measured (``window``), because work arrives unevenly:
a fixed number of days is too long in a busy fortnight and too short in a quiet one.

- ``since_change``: the evidence gates are counts of timestamped resolutions, so the "after" side counts
  only the resolutions since the change. It is judged once that reaches the gate's minimum sample.
- ``point``: gates measured afresh by each run (seeded evals, fixtures, the class gold set). The "after"
  side is the first measurement taken after the change.
- ``rolling``: other gates read over a rolling window from other sources (reverts, recurrence, GC). They
  are judged ``GATE_WINDOW_DAYS`` after the change, when the window holds nothing from before it.

Scans run nightly, so nothing is judged before ``FLOOR`` has passed. A ``since_change`` or ``point``
change still short of its sample at ``CEILING`` is recorded as ``insufficient`` and not tried again.

A metric is a gate id from ``trust_eval.json`` (its good direction comes from the gate's ``op``, its sample
and minimum from the gate) or ``manual:<name>`` for something measured offline, such as a model eval, that is
observed by hand, unless this host's logs give it (:mod:`auditor.harness_metrics`): then the nightly step judges it
too, on the window from the change to its judge date, but only where the same formula reproduces the baseline the
change was recorded with. The nightly gates step observes due gate metrics. A verdict is ``insufficient`` whenever
either side is below its minimum sample or unmeasured, so a thin sample never reads as confirming a change.
Nothing here moves a status, a gate or an autonomy level.

A difference no larger than chance is none: an observation's ``margin`` is the largest one its two samples explain
(:func:`share_margin` for a share gate, :func:`auditor.harness_metrics.margin` for a computed metric). A metric read by
hand, and a gate that isn't a sampled share, has none, so there any move counts. Verdicts already recorded stand.

A gate whose formula changed (:data:`REDEFINED`) gives no verdict on a change whose baseline is another quantity than
the gate reads now. The report says so, and what the change did is a person's to work out.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import harness_metrics
from auditor.gate_reports import GATE_REPORTS

logger = logging.getLogger(__name__)

HISTORY_NAME = "harness_changes.jsonl"
COMPONENTS = ("scan_prompt", "class_prompt", "guard", "guard_seed", "evidence_bar", "autonomy", "other")
EXPECTS = ("better", "hold")
GULFS = ("comprehension", "specification", "generalization")
MANUAL = "manual:"
# An insufficient nightly observation of a rolling gate is tried again after this long, not every night.
RETRY_INSUFFICIENT = timedelta(days=7)
FLOOR = timedelta(days=3)     # nightly runs after a change before anything is judged
CEILING = timedelta(days=30)  # a counted or point change still short of its sample is called insufficient
# Gates counted from timestamped resolutions: (the count, out of all resolutions under the bar).
COUNTED = {"evidence.lint_only": "lint_only", "evidence.waiver_rate": "waived"}
# Gates measured afresh by each run, and the report whose ``at`` says when (None: trust_eval.json itself).
POINT = GATE_REPORTS
# Gates counted over everything so far, or a lookback far longer than a change's wait: the rows before a change are
# still in the reading that judges it.
RUNNING = frozenset({"trust.reverted", "gc.reopen_rate", "scan.persistence"})
# Gates whose formula changed: when the first reading under each new one was taken, and what it reads (the report's
# field, where the gate reads one). A baseline is compared only with a reading of the same quantity, so a gate switched
# and switched back keeps its earlier baselines. Changing what a gate counts means adding an entry here.
REDEFINED: dict[str, tuple[tuple[datetime, str], ...]] = {
    # #541: GC's own closures only, not hand closures
    "gc.reopen_rate": ((datetime(2026, 12, 8, 18, 44, tzinfo=UTC), "rate"),),
    # #558: reverts at any time, another maturity age
    "trust.reverted": ((datetime(2026, 12, 9, 19, 41, tzinfo=UTC), "mature_rate"),),
    "classes.precision": (
        (datetime(2026, 12, 11, 14, 59, tzinfo=UTC), "precision_family"),  # #651, #723: by family, unclear rows unscored
        (datetime(2026, 12, 25, 19, 29, tzinfo=UTC), "precision"),  # #2008: exact, by mistake
        # By family again. The time is a day's end after the switch back was due to be live: a reading by family taken
        # before it only waits, but an exact one taken after it would be judged as by family.
        (datetime(2026, 12, 31, tzinfo=UTC), "precision_family"),
    ),
    # #753: the same defect only
    "trust.regressed": (
        (datetime(2026, 12, 12, 6, 29, tzinfo=UTC), "rate x its measured same-defect share"),
        # Pack 2597140e05: a merge review's re-report is dated by the commit it read, not by when it ran. The time is a
        # few days after this was written: a new-style reading taken before it is live only waits.
        (datetime(2027, 1, 3, tzinfo=UTC), "rate by commit read x its measured same-defect share"),
        # Fixes 7 to 14 days old only, failed within 7 days (owner's decision, 2026-12-30). Dated as above.
        (datetime(2027, 1, 6, tzinfo=UTC), "recent rate x its measured same-defect share"),
    ),
}


class HarnessChangeError(ValueError):
    """A change or observation that can't be recorded as given."""


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _lines(out: Path) -> list[dict[str, Any]]:
    try:
        raw = (out / HISTORY_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for ln in raw:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue  # a bad line spoils only itself
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


@contextmanager
def _locked(out: Path) -> Iterator[None]:
    """Hold the log's exclusive lock (a sibling ``.lock`` file) across one read-and-append.

    Choosing a change's id reads the log and its append must follow in the same step: two writers running
    at once (two nightly steps, a CLI call during a scan) would otherwise read the same snapshot, choose the
    same ``hc-...`` id, and leave two changes sharing it, so observations would name the wrong one."""
    out.mkdir(parents=True, exist_ok=True)
    with open(out / (HISTORY_NAME + ".lock"), "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _append(out: Path, row: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / HISTORY_NAME).open("a", encoding="utf-8") as fh:  # append-only: nothing is ever rewritten
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _gates(out: Path) -> dict[str, dict[str, Any]]:
    from auditor.trust_eval import REPORT_NAME

    try:
        rep = json.loads((out / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(g.get("id")): g for g in rep.get("gates") or [] if isinstance(g, dict)}


def _gate_reading(g: dict[str, Any]) -> dict[str, Any]:
    return {"value": g.get("value"), "n": g.get("n"), "min_n": g.get("min_n"), "status": g.get("status")}


def window(metric: str) -> str:
    """How *metric* is measured: ``manual``, ``since_change``, ``point`` or ``rolling`` (see the module doc)."""
    if metric.startswith(MANUAL):
        return "manual"
    return "since_change" if metric in COUNTED else "point" if metric in POINT else "rolling"


def _at(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _measured_at(out: Path, metric: str) -> datetime | None:
    from auditor.trust_eval import REPORT_NAME

    try:
        rep = json.loads((out / (POINT.get(metric) or REPORT_NAME)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _at(rep.get("at")) if isinstance(rep, dict) else None


def _quantity(metric: str, at: datetime) -> str:
    """What gate *metric* read at *at* (:data:`REDEFINED`); "" before its first redefinition, or with none."""
    return next((name for when, name in reversed(REDEFINED.get(metric, ())) if at >= when), "")


def after_reading(out: Path, change: dict[str, Any], *, now: datetime,
                  events: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any] | None, bool]:
    """(the metric's "after" reading, whether it is ready to judge). A gate that's gone reads (None, False).

    *events* are the resolution events, when the caller has loaded them already."""
    metric, since = change["metric"], _at(change["at"]) or now
    gate = _gates(out).get(metric)
    if gate is None:
        return None, False
    kind = window(metric)
    if kind == "since_change":
        from auditor import trust_metrics as tm

        if events is None:
            events = tm.resolution_events(tm.load_packs(out))
        counts = tm.bar_since(events, since)
        # at least one resolution, even for a gate with no min_n: none at all is no reading to judge
        n, min_n = counts["resolutions"], max(1, int(gate.get("min_n") or 0))
        reading = {"value": counts[COUNTED[metric]] / n if n else None, "n": n, "min_n": min_n,
                   "status": "insufficient" if n < min_n else "measured", "since": since.isoformat()}
        return reading, n >= min_n
    measured, reading = _measured_at(out, metric), _gate_reading(gate)
    same = _quantity(metric, measured or now) == _quantity(metric, since)
    if kind == "point":
        fresh = same and measured is not None and measured > since
        if not fresh:
            reading["status"] = "insufficient"  # nothing measured since the change, or another quantity
        return {**reading, "measured_at": measured.isoformat() if measured else None}, fresh
    return (reading if same else {**reading, "status": "insufficient"}), same


def load(output_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Every change, oldest first, each with its ``observations`` and ``spend_lines`` in order."""
    changes: dict[str, dict[str, Any]] = {}
    for row in _lines(_out(output_dir)):
        if row.get("type") == "change" and row.get("id") and row["id"] not in changes:
            changes[row["id"]] = {**row, "observations": [], "spend_lines": []}
        elif row.get("type") == "observation" and row.get("change_id") in changes:
            changes[row["change_id"]]["observations"].append(row)
        elif row.get("type") == "spend" and row.get("change_id") in changes:
            changes[row["change_id"]]["spend_lines"].append(row)
    return list(changes.values())


def _when(value: str | datetime | None, what: str) -> datetime | None:
    if value is None or value == "":
        return None
    t = value if isinstance(value, datetime) else _at(value)
    if t is None:
        raise HarnessChangeError(f"{what} must be an ISO date or time, not {value!r}")
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _finite(reading: dict[str, Any] | None, what: str) -> None:
    """Refuse a typed-in NaN or infinity: NaN compares False with everything, so :func:`verdict` would call it steady."""
    value = (reading or {}).get("value")
    if value is not None and not math.isfinite(value):
        raise HarnessChangeError(f"{what} must be a number")


def _spend_query(*, at: datetime, judge_after: datetime, lanes: list[str] | None, note_prefix: str,
                 since: str | datetime | None, until: str | datetime | None,
                 usd: float | None) -> dict[str, Any] | None:
    """The ``spend`` block of a change line, or None when it names no spend."""
    from auditor.spend_ledger import SpendLedger

    lanes = [ln.strip() for ln in lanes or [] if ln.strip()]
    note_prefix = (note_prefix or "").strip()
    start, end = _when(since, "--spend-since"), _when(until, "--spend-until")
    if usd is not None and not (math.isfinite(usd) and usd >= 0):
        raise HarnessChangeError("--spend-usd must be a number >= 0")
    if usd is not None and usd > 0 and round(float(usd), 4) == 0:
        # as in add_spend: the block keeps four decimals, so a cost that rounds to $0 must not be accepted
        raise HarnessChangeError("--spend-usd must be 0 or at least 0.0001")
    if not lanes and not note_prefix:
        if start or end:
            raise HarnessChangeError("a spend window needs --spend-lane or --spend-note-prefix to read the ledger")
        return None if usd is None else {"usd": round(float(usd), 4)}
    start, end = start or at, end or judge_after
    if end <= start:
        raise HarnessChangeError("--spend-until must be after --spend-since")
    block: dict[str, Any] = {"lanes": lanes, "note_prefix": note_prefix, "since": start.isoformat(),
                             "until": end.isoformat(), "profile": SpendLedger.scope()}
    if usd is not None:
        block["usd"] = round(float(usd), 4)
    return block


def spend_of(change: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """What *change* has cost so far: ``usd`` (None = unknown), with its parts and whether it still accrues.

    The ledger part is read now, in the profile the change was recorded in, so it grows until ``until``."""
    from auditor.spend_ledger import spent_matching

    now = now or datetime.now(UTC)
    block = change.get("spend") or {}
    lines = [float(r["usd"]) for r in change.get("spend_lines") or [] if isinstance(r.get("usd"), int | float)]
    out: dict[str, Any] = {"usd": None, "ledger_usd": None, "manual_usd": None,
                           "lanes": block.get("lanes") or [], "note_prefix": block.get("note_prefix") or "",
                           "since": block.get("since"), "until": block.get("until"),
                           "profile": block.get("profile") or "", "accruing": False,
                           "status": "unknown"}
    parts: list[float] = []
    if block.get("usd") is not None or lines:
        out["manual_usd"] = round(float(block.get("usd") or 0) + sum(lines), 4)
        parts.append(out["manual_usd"])
    if out["lanes"] or out["note_prefix"]:
        since, until = _at(block.get("since")), _at(block.get("until"))
        ledger = None if since is None else spent_matching(
            lanes=out["lanes"], note_prefix=out["note_prefix"], since=since.timestamp(),
            until=until.timestamp() if until else None, profile=str(block.get("profile") or ""))
        if ledger is None:
            out["status"] = "ledger_unreadable"  # a part we can't read leaves the whole unknown
            return out
        out["ledger_usd"] = round(ledger, 4)
        out["accruing"] = until is None or until > now
        parts.append(ledger)
    if parts:
        out["usd"], out["status"] = round(sum(parts), 4), "accruing" if out["accruing"] else "known"
    return out


def gain_of(change: dict[str, Any], last: dict[str, Any] | None, spend: dict[str, Any]) -> dict[str, Any]:
    """The observed effect (after minus before, in the metric's units), the gain (that, signed so positive is
    the metric's good way) and ``usd_per_unit`` of gain: only with a known spend, a positive gain and a
    verdict that isn't ``insufficient``."""
    # a computed observation carries the baseline it was judged against: the same formula as its "after"
    before = ((last or {}).get("before") or change.get("before") or {}).get("value")
    after = ((last or {}).get("after") or {}).get("value")
    effect = gain = per_unit = None
    if isinstance(before, int | float) and isinstance(after, int | float):
        effect = round(float(after) - float(before), 6)
        gain = -effect if change.get("better") == "down" else effect
    if (last and last.get("verdict") not in (None, "insufficient") and spend.get("usd") is not None
            # a gain within the observation's margin is chance, so it has no price
            and gain is not None and gain > 0 and gain > (last.get("margin") or 0)):
        per_unit = round(spend["usd"] / gain, 4)
    return {"observed_effect": effect, "gain": gain, "usd_per_unit": per_unit}


def add(output_dir: str | Path | None, *, component: str, change: str, rationale: str, metric: str,
        expect: str = "better", problem: str = "", judge_days: int | None = None, better: str = "",
        before: dict[str, Any] | None = None, now: datetime | None = None,
        spend_lanes: list[str] | None = None, spend_note_prefix: str = "",
        spend_since: str | datetime | None = None, spend_until: str | datetime | None = None,
        spend_usd: float | None = None, expected_effect: float | None = None,
        expected_value: str = "", gulf: str = "") -> dict[str, Any]:
    """Record a change. A gate metric's ``before`` is read from the current gate; a manual one takes
    *before* (``value``/``n``/``min_n``) and *better* (``up`` or ``down``) from the caller. *judge_days*
    overrides the wait (``FLOOR`` for a counted or point gate, ``GATE_WINDOW_DAYS`` for a rolling one).

    What it costs: *spend_lanes* and/or *spend_note_prefix* name the ledger rows (from *spend_since* to
    *spend_until*, by default the change's own window, ``at`` to ``judge_after``), *spend_usd* a cost paid
    outside the ledger. What it should buy: *expected_effect* in the metric's units, *expected_value* in words."""
    from auditor.trust_metrics import GATE_WINDOW_DAYS

    out = _out(output_dir)
    if component not in COMPONENTS:
        raise HarnessChangeError(f"component must be one of {', '.join(COMPONENTS)}")
    if expect not in EXPECTS:
        raise HarnessChangeError(f"expect must be one of {', '.join(EXPECTS)}")
    if gulf and gulf not in GULFS:
        raise HarnessChangeError(f"gulf must be one of {', '.join(GULFS)}")
    if not change.strip() or len(rationale.strip()) < 20:
        raise HarnessChangeError("say what changed, and why in at least 20 characters")
    metric = metric.strip()
    if metric.startswith(MANUAL):
        if better not in ("up", "down"):
            raise HarnessChangeError("a manual metric needs --better up or down")
        _finite(before, "--before")
        reading = {k: (before or {}).get(k) for k in ("value", "n", "min_n")}
        name = metric.removeprefix(MANUAL)
        if name in harness_metrics.METRICS:
            # checked with a typed-in baseline too: the nightly judges that one as well
            if better != harness_metrics.METRICS[name].better:
                raise HarnessChangeError(f"{metric} is better {harness_metrics.METRICS[name].better}")
            if reading["value"] is None:
                min_n = reading["min_n"]
                reading = harness_metrics.now_reading(harness_metrics.Logs(out), name, now or datetime.now(UTC))
                if min_n is not None:
                    reading["min_n"] = min_n
    else:
        gate = _gates(out).get(metric)
        if gate is None:
            raise HarnessChangeError(f"{metric!r} is not a gate in trust_eval.json (run `ai-audit eval trust`), "
                                     f"and not {MANUAL}<name>")
        better = "down" if gate.get("op") == "<=" else "up"
        reading = _gate_reading(gate)
    at = now or datetime.now(UTC)
    digest = hashlib.sha256(f"{at.isoformat()}|{component}|{metric}|{change}".encode()).hexdigest()[:6]
    judge_after = at + (timedelta(days=judge_days) if judge_days is not None else
                        timedelta(days=GATE_WINDOW_DAYS) if window(metric) in ("rolling", "manual") else FLOOR)
    spend = _spend_query(at=at, judge_after=judge_after, lanes=spend_lanes, note_prefix=spend_note_prefix,
                         since=spend_since, until=spend_until, usd=spend_usd)
    if expected_effect is not None and not math.isfinite(expected_effect):
        raise HarnessChangeError("--expected-effect must be a number")
    row = {
        "type": "change",
        "at": at.isoformat(), "component": component, "change": change.strip(), "rationale": rationale.strip(),
        "metric": metric, "better": better, "expect": expect, "problem": problem.strip(),
        "window": window(metric),
        "judge_after": judge_after.isoformat(),
        "before": reading,
    }
    if spend is not None:
        row["spend"] = spend
    if expected_effect is not None:
        row["expected_effect"] = float(expected_effect)
    if expected_value.strip():
        row["expected_value"] = expected_value.strip()
    if gulf:
        row["gulf"] = gulf
    with _locked(out):  # the id is chosen and the line appended in one step
        taken = {c["id"] for c in load(out)}
        cid, n = f"hc-{at:%Y%m%d}-{digest}", 1
        while cid in taken:  # ids are never reused: observations name them
            n += 1
            cid = f"hc-{at:%Y%m%d}-{digest}-{n}"
        row["id"] = cid
        _append(out, row)
    return row


def add_spend(output_dir: str | Path | None, change_id: str, *, usd: float, note: str,
              now: datetime | None = None) -> dict[str, Any]:
    """Append a cost paid for *change_id* outside the spend ledger. The change's own line is never rewritten."""
    out = _out(output_dir)
    if not any(c["id"] == change_id for c in load(out)):
        raise HarnessChangeError(f"no change {change_id!r}")
    if not (math.isfinite(usd) and usd >= 0):
        raise HarnessChangeError("--usd must be a number >= 0")
    if usd > 0 and round(float(usd), 4) == 0:
        # a row keeps four decimals: a cost that rounds to $0 would be recorded as no cost at all
        raise HarnessChangeError("--usd must be 0 or at least 0.0001")
    if len(note.strip()) < 10:
        raise HarnessChangeError("say what the spend was, in at least 10 characters")
    row = {"type": "spend", "change_id": change_id, "at": (now or datetime.now(UTC)).isoformat(),
           "usd": round(float(usd), 4), "note": note.strip()}
    _append(out, row)
    return row


def share_margin(gate: dict[str, Any] | None, before: dict[str, Any], after: dict[str, Any], *,
                 running: bool = False) -> float | None:
    """The largest difference between a share gate's two readings that their samples alone explain (one-sided 95%), or
    None for a gate that has none: one that isn't a share, or tolerates no failure (a seeded case that fails is a
    failure, not a sample). *running*: the after side still holds the before side's rows (:data:`RUNNING`), so only
    the added rows can move it and chance explains much less. Rows are taken as independent; ones that rise and fall
    together make the true margin wider."""
    if gate is None or not gate.get("rate") or gate.get("threshold") in (None, 0, 0.0, 1, 1.0):
        return None
    sides = [(r.get("value"), r.get("n")) for r in (before, after)]
    # n must be a positive number. `not n` lets a negative sample through (total 0, or a negative
    # spread under the square root) and a non-numeric one (TypeError in sum). bool is an int, so it
    # has to be rejected on its own or True is counted as a sample of 1.
    if any(not isinstance(v, int | float) or not 0 <= v <= 1
           or not isinstance(n, int | float) or isinstance(n, bool) or not n > 0
           for v, n in sides):
        return None
    if running:
        p = max(sides, key=lambda s: s[1])[0]
    else:
        p = sum(v * n for v, n in sides) / sum(n for _, n in sides)
    inverse = [1 / n for _, n in sides]
    spread = abs(inverse[0] - inverse[1]) if running else sum(inverse)
    return round(1.645 * math.sqrt(p * (1 - p) * spread), 4)


def verdict(change: dict[str, Any], after: dict[str, Any], margin: float | None = None) -> str:
    """``as_expected``, ``no_change``, ``contrary`` or ``insufficient``. A difference within *margin* is chance: it
    holds a metric that should hold, and is no change in one that should get better."""
    before = change.get("before") or {}
    for side in (before, after):
        n, min_n, value = side.get("n"), side.get("min_n"), side.get("value")
        if side.get("status") == "insufficient" or value is None or n is None or min_n is None or n < min_n:
            return "insufficient"
    delta = float(after["value"]) - float(before["value"])
    if change.get("better") == "down":
        delta = -delta
    if abs(delta) <= (margin or 0):
        delta = 0.0
    if change.get("expect") == "hold":
        return "contrary" if delta < 0 else "as_expected"
    return "as_expected" if delta > 0 else "contrary" if delta < 0 else "no_change"


def redefined(change: dict[str, Any]) -> str:
    """Why *change*'s baseline can't be compared with a reading now (its gate reads another quantity since), or ""."""
    metric, at = str(change.get("metric")), _at(change.get("at"))
    periods = REDEFINED.get(metric, ())
    if not periods or at is None or _quantity(metric, at) == periods[-1][1]:
        return ""
    when = next(w for w, _name in periods if w > at)
    return f"{change['metric']} was redefined on {when.date().isoformat()}, after its baseline"


def observe(output_dir: str | Path | None, change_id: str, *, after: dict[str, Any] | None = None,
            source: str = "manual", now: datetime | None = None, final: bool = False) -> dict[str, Any]:
    """Record the metric's value now: *after*, else the gate's reading for the change's window
    (:func:`after_reading`; one not ready yet is recorded as ``insufficient``).

    A gate metric never takes *after* from a caller: ``source`` is a free-form label, and gate readings
    always come from :func:`after_reading`.
    """
    return _observe(output_dir, change_id, after=after, source=source, now=now, final=final)


def _observe(output_dir: str | Path | None, change_id: str, *, after: dict[str, Any] | None = None,
             source: str = "manual", now: datetime | None = None, final: bool = False,
             events: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = _out(output_dir)
    change = next((c for c in load(out) if c["id"] == change_id), None)
    if change is None:
        raise HarnessChangeError(f"no change {change_id!r}")
    if why := redefined(change):
        raise HarnessChangeError(why)  # a verdict is permanent, and this one would compare two different quantities
    now = now or datetime.now(UTC)
    if change["metric"].startswith(MANUAL):
        if after is None:
            raise HarnessChangeError("a manual metric is observed with --value, --n and --min-n")
        _finite(after, "--value")
    else:
        if after is not None:
            # a gate metric's value is the gate's reading: never one a caller types in, whatever source or flag it names
            raise HarnessChangeError(f"{change['metric']} is a gate metric: it is read from the gate, not given a value")
        after, _ready = after_reading(out, change, now=now, events=events)
        if after is None:
            raise HarnessChangeError(f"gate {change['metric']!r} is not in trust_eval.json")
    reading = {k: after.get(k) for k in ("value", "n", "min_n", "status", "since", "measured_at") if k in after}
    noise = None if change["metric"].startswith(MANUAL) else share_margin(
        _gates(out).get(change["metric"]), change.get("before") or {}, reading,
        running=change["metric"] in RUNNING)
    row = {"type": "observation", "change_id": change_id, "at": now.isoformat(), "window": window(change["metric"]),
           "source": source, "after": reading, "verdict": verdict(change, reading, noise)}
    if noise is not None:
        row["margin"] = noise
    if final:
        row["final"] = True
    _append(out, row)
    return row


def computed_baseline(change: dict[str, Any], logs: harness_metrics.Logs) -> dict[str, Any] | None:
    """The baseline the logs give *change* (``value``, ``n``, ``min_n``, and the ``days``
    it covers), or None when the nightly can't judge it."""
    name, at = str(change.get("metric")).removeprefix(MANUAL), _at(change.get("at"))
    if name not in harness_metrics.METRICS or at is None:
        return None
    before = change.get("before") or {}
    min_n = before.get("min_n") or harness_metrics.METRICS[name].min_n
    base = harness_metrics.baseline(logs, name, at, before.get("value"), min_n)
    return None if base is None else {"value": base["value"], "n": base["n"], "min_n": min_n, "days": base["days"]}


def unjudgeable(change: dict[str, Any], logs: harness_metrics.Logs) -> str:
    """Why *change* can never get a verdict (its gate was redefined, or its baseline lacks a part :func:`verdict` needs
    or is below its own minimum sample), or "". Where the *logs* reproduce its value, they give the rest."""
    if not str(change.get("metric")).startswith(MANUAL):
        return redefined(change)
    before = change.get("before") or {}
    missing = [flag for key, flag in (("value", "--before"), ("n", "--n"), ("min_n", "--min-n"))
               if before.get(key) is None]
    if not missing and before["n"] >= before["min_n"]:
        return ""
    if (base := computed_baseline(change, logs)) is not None:
        missing, before = [], base
    if missing:
        return f"recorded without {', '.join(missing)}"
    return f"its baseline sample, {before['n']}, is below its minimum, {before['min_n']}" \
        if before["n"] < before["min_n"] else ""


def _observe_computed(out: Path, change: dict[str, Any], changes: list[dict[str, Any]], logs: harness_metrics.Logs,
                      *, now: datetime) -> str:
    """Judge a due manual change from the logs: ``observed``, ``accruing`` (too few rows yet) or ``manual``."""
    name = change["metric"].removeprefix(MANUAL)
    at, judge = _at(change["at"]), _at(change["judge_after"])
    # the formula's own baseline, not the recorded value it reproduces to within a tolerance: that gap isn't an effect
    before = computed_baseline(change, logs)
    if before is None or at is None or judge is None:
        return "manual"
    min_n, until, window_before = before["min_n"], judge, (at - timedelta(days=before.pop("days")), at)

    def look() -> tuple[dict[str, Any], float | None, bool]:
        got = harness_metrics.read(logs, name, at, until)
        noise = harness_metrics.margin(logs, name, window_before, (at, until)) if got["n"] >= min_n else None
        return got, noise, noise is not None

    # the same days whenever it is judged; past them only while the sample is short, or of too few days to have a margin
    after, noise, enough = look()
    if not enough:
        until = min(now, max(judge, at + CEILING))
        after, noise, enough = look()
        if not enough and now < at + CEILING:
            return "accruing"
    after = {**after, "min_n": min_n, "since": at.isoformat(), **({} if enough else {"status": "insufficient"})}
    row = {"type": "observation", "change_id": change["id"], "at": now.isoformat(), "window": "manual",
           "source": "computed", "after": after, "before": before, "final": True,
           "verdict": verdict({**change, "before": before}, after, noise)}
    if noise is not None:
        row["margin"] = noise
    # the verdict is the metric's, not this change's alone, when others were judged on the same metric and days
    # (two names can be one formula)
    also = [c["id"] for c in changes if c["id"] != change["id"]
            and harness_metrics.METRICS.get(c["metric"].removeprefix(MANUAL)) is harness_metrics.METRICS[name]
            and (_at(c["at"]) or now) < until and (_at(c["judge_after"]) or now) > at]
    if also:
        row["also_judged"] = also
    _append(out, row)
    return "observed"


def observe_due(output_dir: str | Path | None = None, *, now: datetime | None = None) -> dict[str, int]:
    """Nightly: observe each gate metric past its judge date that has no decisive verdict yet.

    A counted or point change is observed once, when its "after" side is ready (the sample since the change
    reaches the gate's minimum, or a measurement post-dates it), or at ``CEILING`` as ``insufficient``; that
    observation is final. A rolling one still insufficient is tried again after ``RETRY_INSUFFICIENT``.
    One whose baseline is another quantity than its gate reads now is left alone (:data:`REDEFINED`).
    A manual metric the logs give is judged once (:func:`_observe_computed`); the rest are left to whoever
    measures them."""
    out, now = _out(output_dir), now or datetime.now(UTC)
    counts = {"observed": 0, "not_due": 0, "decided": 0, "waiting": 0, "accruing": 0, "manual": 0, "redefined": 0}
    events: list[dict[str, Any]] | None = None
    changes, logs = load(out), harness_metrics.Logs(out)
    for c in changes:
        kind = window(c["metric"])
        if kind == "manual":
            # a reading by hand that decided nothing doesn't stop the logs from deciding
            if (_at(c["judge_after"]) or now) > now or any(
                    o.get("verdict") != "insufficient" or o.get("final") for o in c["observations"]):
                counts["manual"] += 1
            else:
                counts[_observe_computed(out, c, changes, logs, now=now)] += 1
            continue
        if (_at(c["judge_after"]) or now) > now:
            counts["not_due"] += 1
            continue
        obs = c["observations"]
        if any(o.get("verdict") != "insufficient" or o.get("final") for o in obs):
            counts["decided"] += 1
            continue
        if redefined(c):
            counts["redefined"] += 1
            continue
        try:
            if kind == "rolling":
                if obs and now - (_at(obs[-1]["at"]) or now) < RETRY_INSUFFICIENT:
                    counts["waiting"] += 1
                    continue
                observe(out, c["id"], source="nightly", now=now)
            else:
                if kind == "since_change" and events is None:
                    from auditor import trust_metrics as tm

                    events = tm.resolution_events(tm.load_packs(out))  # once a night, for every counted change
                reading, ready = after_reading(out, c, now=now, events=events)
                past = now >= (_at(c["at"]) or now) + CEILING
                if reading is None:
                    raise HarnessChangeError(f"gate {c['metric']!r} is not in trust_eval.json")
                if not ready and not past:
                    counts["accruing"] += 1
                    continue
                _observe(out, c["id"], source="nightly", now=now, final=True, events=events)
            counts["observed"] += 1
        except HarnessChangeError as exc:  # a gate that's gone: say so, try again next time
            logger.warning("harness change %s: %s", c["id"], exc)
    return counts


def report(output_dir: str | Path | None = None, *, now: datetime | None = None) -> dict[str, Any]:
    """Every change with its latest observation, newest first, counts by state, and those counts per gulf (a
    change recorded without one counts under ``unset``)."""
    now = now or datetime.now(UTC)
    rows, counts = [], {"waiting": 0, "as_expected": 0, "no_change": 0, "contrary": 0, "insufficient": 0}
    by_gulf: dict[str, dict[str, int]] = {}
    spent, unknown = 0.0, 0
    logs = harness_metrics.Logs(_out(output_dir))  # read only for a waiting change with an unusable baseline
    for c in load(output_dir):
        last = c["observations"][-1] if c["observations"] else None
        state = last["verdict"] if last else "waiting"
        counts[state] = counts.get(state, 0) + 1
        per = by_gulf.setdefault(c.get("gulf") or "unset", dict.fromkeys(counts, 0))
        per[state] = per.get(state, 0) + 1
        kind = c.get("window") or window(c["metric"])
        start = _at(c["at"]) or now
        cost = spend_of(c, now=now)
        if cost["usd"] is None:
            unknown += 1
        else:
            spent += cost["usd"]
        rows.append({**{k: v for k, v in c.items() if k not in ("observations", "spend_lines", "spend")},
                     "latest": last, "state": state,
                     "observations": len(c["observations"]), "window": kind,
                     "give_up_after": (start + CEILING).isoformat() if kind in ("since_change", "point") else None,
                     "due": (_at(c["judge_after"]) or now) <= now,
                     "unjudgeable": "" if last else unjudgeable(c, logs),
                     "spend": cost, "spend_lines": c["spend_lines"], **gain_of(c, last, cost)})
    return {"changes": rows[::-1], "counts": counts, "by_gulf": by_gulf,
            "spend": {"usd": round(spent, 4), "changes_priced": len(rows) - unknown, "changes_unknown": unknown}}


def observe_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline tail, after the gates it reads: :func:`observe_due`. Never raises."""
    try:
        return observe_due(output_dir)
    except Exception as exc:  # the change log is bookkeeping, never fatal
        logger.warning("harness change observations failed: %s", exc, exc_info=True)
        return {"error": str(exc)}
