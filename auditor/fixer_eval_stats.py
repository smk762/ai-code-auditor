"""The fixer eval's numbers (#167): per-task outcomes, the paired interval, the noise floor, the price.

Report only. Nothing that resolves, closes or measures packs reads these results, and they never move a
pack (``tests/test_fixer_eval_stats.py::test_nothing_that_resolves_closes_or_measures_packs_reads_it``).

**Paired.** Every comparison is over the tasks both sides ran: a task's outcome on one side is the share
of its repeats judged correct, the task's difference is one side's minus the other's, and the interval is
a seeded percentile bootstrap of the mean difference over tasks. Below :data:`MIN_TASKS` paired tasks the
verdict is ``insufficient`` and no interval is given. A run the judge couldn't decide (``correct`` is
``None``) counts on neither side.

**Noise floor.** Repeat 0 against repeat 1 of the same fixer and arm, as if they were two fixers: the
same paired statistic, plus how often the two repeats disagree on a task. A comparison whose difference
sits inside that is not a difference.

**Minimum sample.** A task's difference is -1, -1/2, 0, 1/2 or 1, so its spread is at most about the
square root of the share of tasks where the sides disagree. At 30% disagreement (sd ~0.55) the 95%
half-width is ~0.20 at 30 tasks, ~0.24 at 20: below 30 an interval can't separate anything smaller than
a quarter of the tasks, so 30 is the floor.

**Quality** (#675). Each judged run carries a ``quality`` block (``auditor/fixer_quality.py``), reported per
fixer and arm over its *correct* runs only, since the size of a wrong fix says nothing about upkeep. It is a
separate axis: it never changes ``correct``, a comparison or a verdict above. Below :data:`MIN_TASKS` tasks with
a correct run, a side's summary is ``insufficient`` and gives no numbers. The paired quality comparison is
code lines changed per task (the mean over its correct runs), over tasks both sides got right: ``fewer
lines`` is the side with the interval below the other.

**Failed first.** A task whose pack a pack-loop session ended in error, or left unresolved, before it was fixed is a
harder one than the rest, and the ones every fixer solves can't tell fixers apart. ``analyze(..., hard=...)`` repeats
the paired comparisons and the noise floor over those tasks alone, under ``"hard"``, with the same floor of
:data:`MIN_TASKS`. A session can also fail on its turn or dollar cap or on its box rather than on the task, so the
group is where to look for a difference, not a measure of difficulty.

**Price.** Fixer runs are agentic sessions and can't use the Batch API, so every price is standard rate.
A run's cost is estimated from the pilot's measured runs (ledger lane ``fixer_eval``), and for another
model scaled by its list price against the pilot model's (same tokens assumed: a cheaper model that
takes more turns costs more than this says, so the per-run cap is printed beside it as the bound).
"""
from __future__ import annotations

import json
import logging
import random
import statistics
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

MIN_TASKS = 30
BOOTSTRAP = 10_000
SEED = "fixer-eval-167"


def fixer_of(row: dict[str, Any]) -> str:
    """The fixer a result row names (the pilot's rows predate the field: model and effort)."""
    return str(row.get("fixer") or f"{row.get('model', '?')}:{row.get('effort', '?')}")


def load(path: Path) -> list[dict[str, Any]]:
    """The JSONL results at *path*. A line that doesn't parse (an append cut off by a kill or a full disk)
    is logged and skipped, so one torn line neither loses the other runs nor blocks a resume."""
    if not path.exists():
        return []
    rows = []
    # Bytes, split on "\n" and decoded a line at a time: a torn append can end inside a multi-byte character,
    # which must cost that line only, and splitlines() would also break a record at a raw U+2028 in a string.
    for n, raw in enumerate(path.read_bytes().split(b"\n"), 1):
        if not raw.strip():
            continue
        try:
            line = raw.decode("utf-8")
            row = json.loads(line)
        # RecursionError: json.loads on a pathologically nested value, not a JSONDecodeError.
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            logger.warning("%s:%d: skipped a line that isn't JSON: %r", path, n, raw[:80])
            continue
        if isinstance(row, dict):
            rows.append(row)
        else:
            logger.warning("%s:%d: skipped a line that isn't a JSON object: %r", path, n, line[:80])
    return rows


def _repo_of(pack_id: str) -> str:
    """The repo in a ``pack-<repo>-<hash>`` id (a repo name may hold hyphens); "" when it isn't one."""
    head, _, tail = pack_id.removeprefix("pack-").rpartition("-")
    return head if pack_id.startswith("pack-") and head and tail else ""


def outcomes(rows: Iterable[dict[str, Any]]) -> dict[tuple[str, str, str], dict[int, bool]]:
    """(fixer, arm, pack) -> {repeat: correct}, judged runs only; a repeat recorded twice keeps its first."""
    out: dict[tuple[str, str, str], dict[int, bool]] = defaultdict(dict)
    for r in rows:
        if r.get("correct") is None:
            continue
        out[(fixer_of(r), r["arm"], r["pack_id"])].setdefault(int(r.get("rep", 0)), bool(r["correct"]))
    return out


def _interval(diffs: list[float], seed: str) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(rng.choice(diffs) for _ in range(n)) / n for _ in range(BOOTSTRAP))
    return round(means[int(0.025 * BOOTSTRAP)], 3), round(means[int(0.975 * BOOTSTRAP) - 1], 3)


def paired(a: dict[str, float], b: dict[str, float], *, label_a: str, label_b: str,
           min_tasks: int = MIN_TASKS) -> dict[str, Any]:
    """*a* against *b* over the tasks both have: mean of a - b, its interval, or ``insufficient``."""
    common = sorted(a.keys() & b.keys())
    diffs = [a[k] - b[k] for k in common]
    res: dict[str, Any] = {"a": label_a, "b": label_b, "n": len(common), "min_tasks": min_tasks,
                           "a_rate": round(statistics.fmean(a[k] for k in common), 3) if common else None,
                           "b_rate": round(statistics.fmean(b[k] for k in common), 3) if common else None,
                           "a_better_on": sum(d > 0 for d in diffs), "b_better_on": sum(d < 0 for d in diffs)}
    if len(common) < max(min_tasks, 1):  # no paired task gives no interval, whatever the floor
        return {**res, "verdict": "insufficient"}
    lo, hi = _interval(diffs, f"{SEED}:{label_a}:{label_b}")
    verdict = f"{label_a} better" if lo > 0 else f"{label_b} better" if hi < 0 else "no difference shown"
    return {**res, "mean_diff": round(statistics.fmean(diffs), 3), "interval": [lo, hi], "verdict": verdict}


UNRESOLVED = frozenset({"open", "claimed", "unverified"})


def failed_first(runs: Iterable[dict[str, Any]]) -> set[str]:
    """The pack ids that a pack-loop run row (``reports/pack_loop/<day>.jsonl``) shows ended in error or left the
    pack ``open``, ``claimed`` or ``unverified``. Rows without a pick are no session."""
    out: set[str] = set()
    for r in runs:
        pick = r.get("pick")
        if isinstance(pick, dict) and pick.get("id") and (
                str(r.get("is_error")).lower() == "true" or r.get("status_after") in UNRESOLVED):
            out.add(str(pick["id"]))
    return out


def failed_first_from(directory: Path) -> set[str]:
    """:func:`failed_first` over every day's log in *directory*; a line that doesn't parse is skipped."""
    rows: list[dict[str, Any]] = []
    for f in sorted(directory.glob("2*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    return failed_first(rows)


def analyze(rows: list[dict[str, Any]], *, min_tasks: int = MIN_TASKS, baseline_arm: str = "A0",
            hard: Iterable[str] | None = None) -> dict[str, Any]:
    got = outcomes(rows)
    rate = {k: sum(v.values()) / len(v) for k, v in got.items()}
    fixers = sorted({f for f, _, _ in got})
    arms = sorted({a for _, a, _ in got})

    def side(fixer: str, arm: str) -> dict[str, float]:
        return {p: v for (f, a, p), v in rate.items() if f == fixer and a == arm}

    comparisons = []
    for f in fixers:
        for arm in arms:
            if arm != baseline_arm:
                comparisons.append(paired(side(f, arm), side(f, baseline_arm), label_a=f"{f}/{arm}",
                                          label_b=f"{f}/{baseline_arm}", min_tasks=min_tasks))
    for arm in arms:
        for i, f in enumerate(fixers):
            for g in fixers[i + 1:]:
                comparisons.append(paired(side(g, arm), side(f, arm), label_a=f"{g}/{arm}", label_b=f"{f}/{arm}",
                                          min_tasks=min_tasks))
    noise = []
    for f in fixers:
        for arm in arms:
            r0 = {p: float(v[0]) for (ff, a, p), v in got.items() if ff == f and a == arm and 0 in v and 1 in v}
            r1 = {p: float(got[(f, arm, p)][1]) for p in r0}
            n = paired(r1, r0, label_a=f"{f}/{arm}/rep1", label_b=f"{f}/{arm}/rep0", min_tasks=min_tasks)
            n["flip_rate"] = round(sum(r0[p] != r1[p] for p in r0) / len(r0), 3) if r0 else None
            noise.append(n)
    tasks: dict[str, dict[str, Any]] = defaultdict(lambda: {"outcomes": {}})
    for (f, a, p), v in sorted(got.items()):
        tasks[p]["outcomes"].setdefault(f, {})[a] = [v[k] for k in sorted(v)]
    repo = {r["pack_id"]: r.get("repo") or _repo_of(r["pack_id"]) for r in rows}
    extra: dict[str, Any] = {}
    if hard is not None:
        ids = set(hard)
        sub = analyze([r for r in rows if r["pack_id"] in ids], min_tasks=min_tasks, baseline_arm=baseline_arm)
        extra["hard"] = {"tasks": len(sub["tasks"]), "comparisons": sub["comparisons"],
                         "noise_floor": sub["noise_floor"]}
    return {**extra, "runs": len(rows), "unjudged": sum(r.get("correct") is None for r in rows), "min_tasks": min_tasks,
            "tasks": [{"pack_id": p, "repo": repo.get(p), **t} for p, t in sorted(tasks.items())],
            "comparisons": comparisons, "noise_floor": noise,
            "quality": quality(rows, min_tasks=min_tasks, baseline_arm=baseline_arm)}


# ── price ────────────────────────────────────────────────────────────────────

def _quality_rows(rows: Iterable[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """(fixer, arm) -> the quality blocks of its correct runs, each with its pack id."""
    out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        if r.get("correct") and isinstance(r.get("quality"), dict):
            out[(fixer_of(r), r["arm"])].append({**r["quality"], "pack_id": r["pack_id"]})
    return out


def _known(qs: list[dict[str, Any]], key: str) -> list[float]:
    return [q[key] for q in qs if q.get(key) is not None]


def quality_summary(qs: list[dict[str, Any]], *, label: str, min_tasks: int = MIN_TASKS) -> dict[str, Any]:
    """One side's quality over its correct runs, or ``insufficient`` below *min_tasks* tasks."""
    tasks = len({q["pack_id"] for q in qs})
    res: dict[str, Any] = {"side": label, "correct_runs": len(qs), "tasks": tasks, "min_tasks": min_tasks}
    if tasks < max(min_tasks, 1):
        return {**res, "verdict": "insufficient"}
    changed = [q["code_added"] + q["code_removed"] for q in qs]
    ratio = _known(qs, "vs_reference")
    off_target = _known(qs, "off_target")
    return {**res, "verdict": "reported",
            "median_code_lines": statistics.median(changed),
            "median_test_lines": statistics.median(q["test_added"] + q["test_removed"] for q in qs),
            "median_vs_reference": statistics.median(ratio) if ratio else None,
            "off_target_share": round(sum(v > 0 for v in off_target) / len(off_target), 3) if off_target else None,
            "new_workarounds": sum(_known(qs, "new_workarounds")),
            "new_cycles": sum(_known(qs, "new_cycles")),
            "new_private_imports": sum(_known(qs, "new_private_imports")),
            "structure_unknown": sum(q.get("new_cycles") is None for q in qs)}


def _lines_per_task(qs: list[dict[str, Any]]) -> dict[str, float]:
    per: dict[str, list[int]] = defaultdict(list)
    for q in qs:
        per[q["pack_id"]].append(q["code_added"] + q["code_removed"])
    return {p: statistics.fmean(v) for p, v in per.items()}


def quality(rows: list[dict[str, Any]], *, min_tasks: int = MIN_TASKS, baseline_arm: str = "A0") -> dict[str, Any]:
    """Per-side summaries and paired code-lines comparisons, over the same pairs as :func:`analyze`'s."""
    got = _quality_rows(rows)
    sides = sorted(got)
    summaries = [quality_summary(got[k], label=f"{k[0]}/{k[1]}", min_tasks=min_tasks) for k in sides]
    fixers, arms = sorted({f for f, _ in sides}), sorted({a for _, a in sides})
    pairs = [((f, a), (f, baseline_arm)) for f in fixers for a in arms if a != baseline_arm]
    pairs += [((g, a), (f, a)) for a in arms for i, f in enumerate(fixers) for g in fixers[i + 1:]]
    comparisons = []
    for x, y in pairs:
        c = paired(_lines_per_task(got.get(x, [])), _lines_per_task(got.get(y, [])),
                   label_a=f"{x[0]}/{x[1]}", label_b=f"{y[0]}/{y[1]}", min_tasks=min_tasks)
        c = {k.replace("_rate", "_mean_lines").replace("_better_on", "_more_lines_on"): v for k, v in c.items()}
        if "interval" in c:
            lo, hi = c["interval"]
            c["verdict"] = (f"{c['b']} fewer lines" if lo > 0 else f"{c['a']} fewer lines" if hi < 0
                            else "no difference shown")
        comparisons.append(c)
    return {"metric": "code lines changed, correct runs only", "sides": summaries, "comparisons": comparisons}


def pilot_costs(ledger_rows: Iterable[tuple[str, float]], run_ids: set[str]) -> list[float]:
    """USD per fixer run: the ledger's ``fixer_eval`` spend (note = run id) of the runs in results."""
    per: dict[str, float] = defaultdict(float)
    for note, usd in ledger_rows:
        if note in run_ids:
            per[note] += usd
    return sorted(per.values())


def price(n_tasks: int, *, fixers: dict[str, float], arms: int = 2, repeats: int = 2, run_cap: float,
          high: dict[str, float] | None = None) -> list[dict[str, Any]]:
    """One row per fixer: runs, the expected cost (*fixers*: USD per run), a high case and the cap bound.

    ``high_usd`` is ``None`` for a fixer *high* doesn't name: the expected cost is no worst case, so it is
    never stood in for one (#b20107da06)."""
    runs = n_tasks * arms * repeats
    h = high or {}
    return [{"fixer": f, "tasks": n_tasks, "runs": runs, "usd_per_run": round(per, 3),
             "expected_usd": round(runs * per, 2),
             "high_usd": round(runs * h[f], 2) if f in h else None,
             "cap_bound_usd": round(runs * run_cap, 2)} for f, per in fixers.items()]
