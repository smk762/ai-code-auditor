#!/usr/bin/env python3
"""Measure the landing queue's batch cap (``max_batch``) from its own log, and replay the log under other caps.

Reads ``reports/landing_queue.jsonl`` (what ``auditor/landing_queue.py`` appends). It calls no API and writes no config:
the cap stays a person's call in ``config/landing_queue.yaml``. Stdlib only, so it runs anywhere the log is.

What it reports (one JSON object on stdout):

- ``waits``: for each landed PR, minutes from approval to landing, split at the first build that carried it. Most of
  the wait is the part before that build: the PR waits for a batch slot, not for CI.
- ``batches``: each build's size, what became of it (landed, red, stopped, ...), and how many reds and halvings it took.
- ``bursts``: approvals that arrive together (a gap longer than ``--gap-min`` starts a new one), with their size and the
  number of batches they needed. A burst larger than the cap is what makes PRs wait behind earlier batches.
- ``by_size``: builds and red rate by batch size. Only a larger log can say whether a bigger batch goes red more often.
- ``replay``: the same landed approvals run through a model of the queue at several caps. The model is a sketch, so it
  is checked first: ``observed_vs_model`` sets the model at the current cap next to what the log shows.

MODEL (replay only). Passes start every ``--pass-min`` minutes; a pass takes up to ``cap`` waiting PRs as one batch;
a batch takes ``--batch-min`` minutes (the log's median build-to-landed time). A batch of k PRs goes red with
probability ``1 - (1 - p)**k``, where ``p`` is the chance one PR breaks a batch (``--pr-red``); a red batch costs
``1 + ceil(log2 k)`` batch times (bisection), and then its PRs land. Batches run one after another. Nothing here
models CI queueing on GitHub, a PR that leaves, or dev moving: the replay can't see those.

Usage: ``python scripts/landing_cap_metrics.py [--log reports/landing_queue.jsonl] [--cap 10]
[--append reports/landing_cap_metrics.jsonl]``. ``--append`` adds this run's summary as one line, so a dated series
builds up for the day the log is big enough to decide on.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CAPS = (5, 10, 15, 20, 30)
PR_RED = (0.01, 0.02, 0.05)
SEEDS = 300


def when(text: str) -> datetime:
    """An ISO timestamp from the log, or from GitHub's ``...Z`` form, as an aware UTC datetime."""
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def read_log(path: Path) -> list[dict]:
    rows = []
    # strict-decode: the log is the queue's own record of landings; a bad byte must fail the run, not skip a row
    for line in path.read_text(encoding="utf-8").split("\n"):  # JSON Lines are split on \n only, never splitlines()
        if line.strip():
            rows.append(json.loads(line))
    return rows


def minutes(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 60


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * q))], 1)


def describe(values: list[float]) -> dict:
    return {"n": len(values), "median": round(statistics.median(values), 1) if values else None,
            "p90": pct(values, 0.9), "mean": round(statistics.fmean(values), 1) if values else None}


def build_index(rows: list[dict]) -> tuple[dict, dict, list]:
    """Per batch id: its build events and the events that ended it. Halvings get batch ids of their own."""
    built: dict[str, dict] = {}
    ends: dict[str, list[str]] = {}
    landed_rows = []
    for row in rows:
        event = row.get("event")
        batch = row.get("batch")
        if event == "built":
            built[batch] = row
        elif event in ("red", "batch_stopped", "dev_moved", "ci_timeout", "batch_landed") and batch:
            ends.setdefault(batch, []).append(event)
        elif event == "landed":
            landed_rows.append(row)
    return built, ends, landed_rows


def batches_summary(rows: list[dict], built: dict, ends: dict) -> tuple[list[dict], dict]:
    out = []
    for batch, row in built.items():
        size = len(row.get("prs", []))
        outcomes = ends.get(batch, [])
        landed = "batch_landed" in outcomes
        out.append({"batch": batch, "size": size, "part": bool(row.get("part")), "landed": landed,
                    "reds": outcomes.count("red"), "stopped": "batch_stopped" in outcomes,
                    "dev_moved": "dev_moved" in outcomes, "built_at": row["at"]})
    by_size: dict[int, dict] = {}
    for item in out:
        entry = by_size.setdefault(item["size"], {"builds": 0, "landed": 0, "red_builds": 0})
        entry["builds"] += 1
        entry["landed"] += item["landed"]
        entry["red_builds"] += item["reds"] > 0
    return out, dict(sorted(by_size.items()))


def waits_summary(built: dict, landed_rows: list[dict]) -> tuple[dict, list[dict]]:
    per_pr = []
    for row in landed_rows:
        if not row.get("approved_at"):
            continue
        approved = when(row["approved_at"])
        landed_at = when(row["at"])
        carrying = [b for b in built.values() if row["pr"] in b.get("prs", []) and when(b["at"]) >= approved - timedelta(minutes=1)]
        first_build = min(carrying, key=lambda b: when(b["at"])) if carrying else None
        item = {"pr": row["pr"], "batch": row.get("batch"), "approval_to_landed": minutes(approved, landed_at)}
        if first_build:
            # The 1-minute tolerance above only absorbs minor clock skew when matching a build; clamp to approval
            # so approval_to_first_build is never negative and first_build_to_landed is not inflated.
            first_at = max(when(first_build["at"]), approved)
            item["approval_to_first_build"] = minutes(approved, first_at)
            item["first_build_to_landed"] = minutes(first_at, landed_at)
        per_pr.append(item)
    totals = [p["approval_to_landed"] for p in per_pr]
    before = [p["approval_to_first_build"] for p in per_pr if "approval_to_first_build" in p]
    after = [p["first_build_to_landed"] for p in per_pr if "first_build_to_landed" in p]
    return {"approval_to_landed": describe(totals), "approval_to_first_build": describe(before),
            "first_build_to_landed": describe(after)}, per_pr


def bursts(rows: list[dict], gap_min: float, cap: int) -> list[dict]:
    """Approvals grouped into bursts by the gap between them, each with its size and batches needed."""
    landed = sorted((r for r in rows if r.get("event") == "landed" and r.get("approved_at")),
                    key=lambda r: when(r["approved_at"]))
    groups: list[list[dict]] = []
    last = None
    for row in landed:
        at = when(row["approved_at"])
        if last is None or minutes(last, at) > gap_min:
            groups.append([])
        groups[-1].append(row)
        last = at
    out = []
    for group in groups:
        start = when(group[0]["approved_at"])
        end = max(when(r["at"]) for r in group)
        batches = {r.get("batch") for r in group}
        out.append({"start": group[0]["approved_at"], "prs": len(group), "batches": len(batches),
                    "cap_batches_needed": math.ceil(len(group) / cap), "minutes_to_last_landed": round(minutes(start, end), 1),
                    "over_cap": len(group) > cap})
    return out


def replay(arrivals: list[float], cap: int, pr_red: float, batch_min: float, pass_min: float, rng: random.Random) -> dict:
    """Run the landed approvals (minutes from the first one) through the model once. See the module docstring."""
    queue: list[float] = []
    waits: list[float] = []
    reds = 0
    batches = 0
    sizes = []
    i = 0
    free = 0.0
    n = len(arrivals)
    while i < n or queue:
        if not queue and i < n and free < arrivals[i]:
            free = arrivals[i]
        while i < n and arrivals[i] <= free:
            queue.append(arrivals[i])
            i += 1
        if not queue:
            continue
        start = math.ceil(free / pass_min) * pass_min
        while i < n and arrivals[i] <= start:
            queue.append(arrivals[i])
            i += 1
        batch, queue = queue[:cap], queue[cap:]
        k = len(batch)
        duration = batch_min
        if rng.random() < 1 - (1 - pr_red) ** k:
            reds += 1
            duration = batch_min * (1 + math.ceil(math.log2(k))) if k > 1 else batch_min * 2
        end = start + duration
        waits.extend(end - a for a in batch)
        free = end
        batches += 1
        sizes.append(k)
    return {"waits": waits, "reds": reds, "batches": batches, "sizes": sizes}


def run_replay(arrivals: list[float], caps: tuple[int, ...], pr_reds: tuple[float, ...], batch_min: float,
               pass_min: float) -> dict:
    table = {}
    for pr_red in pr_reds:
        for cap in caps:
            waits, reds, batches, sizes = [], 0, 0, []
            for seed in range(SEEDS):
                result = replay(arrivals, cap, pr_red, batch_min, pass_min, random.Random(seed))
                waits.extend(result["waits"])
                reds += result["reds"]
                batches += result["batches"]
                sizes.extend(result["sizes"])
            table[f"p={pr_red}/cap={cap}"] = {
                "mean_wait_min": round(statistics.fmean(waits), 1), "p90_wait_min": pct(waits, 0.9),
                "reds_per_100_prs": round(100 * reds / (len(arrivals) * SEEDS), 2),
                "batches_per_burst_set": round(batches / SEEDS, 1), "mean_batch_size": round(statistics.fmean(sizes), 2)}
    return table


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--log", type=Path, default=ROOT / "reports" / "landing_queue.jsonl")
    ap.add_argument("--cap", type=int, default=10, help="the cap the log was written under (config max_batch)")
    ap.add_argument("--gap-min", type=float, default=30.0, help="approvals this far apart start a new burst")
    ap.add_argument("--pass-min", type=float, default=3.0, help="the queue's timer (contrib/systemd ... landing-queue.timer)")
    ap.add_argument("--append", type=Path, help="append this run's summary as one JSON line to this file")
    args = ap.parse_args(argv)

    rows = read_log(args.log)
    built, ends, landed_rows = build_index(rows)
    batches, by_size = batches_summary(rows, built, ends)
    waits, per_pr = waits_summary(built, landed_rows)
    burst_list = bursts(rows, args.gap_min, args.cap)

    arrivals_abs = sorted(when(r["approved_at"]) for r in landed_rows if r.get("approved_at"))
    if not arrivals_abs:
        print(json.dumps({"log": str(args.log), "landed_prs": 0, "note": "no landed PRs in the log"}, indent=2))
        return 0
    origin = arrivals_abs[0]
    arrivals = [minutes(origin, a) for a in arrivals_abs]
    observed_batches = [b for b in batches if b["landed"]]
    landed_at_by_batch = {}
    for r in landed_rows:
        landed_at_by_batch.setdefault(r.get("batch"), r["at"])
    clean_minutes = [minutes(when(b["built_at"]), when(landed_at_by_batch[b["batch"]]))
                     for b in observed_batches if b["reds"] == 0 and not b["part"] and b["batch"] in landed_at_by_batch]
    batch_min = statistics.median(clean_minutes) if clean_minutes else 9.0
    red_builds = sum(1 for b in batches if b["reds"])
    observed_red_per_pr = 100 * red_builds / max(1, len(landed_rows))
    replay_table = run_replay(arrivals, CAPS, PR_RED, batch_min, args.pass_min)
    model_now = run_replay(arrivals, (args.cap,), PR_RED, batch_min, args.pass_min)

    report = {
        "log": str(args.log), "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cap_in_log": args.cap, "landed_prs": len(landed_rows), "batches": len(batches),
        "landed_batches": len(observed_batches), "red_batches": red_builds,
        "waits": waits, "by_size": by_size, "bursts": burst_list,
        "bursts_over_cap": sum(1 for b in burst_list if b["over_cap"]),
        "batch_minutes_clean_median": round(batch_min, 1),
        "observed_vs_model": {"observed_approval_to_landed_median": waits["approval_to_landed"]["median"],
                              "observed_approval_to_landed_p90": waits["approval_to_landed"]["p90"],
                              "model_at_cap_in_log": model_now,
                              "note": "the model at the cap in the log should sit near the observed figures; if it doesn't, "
                                      "trust the replay less"},
        "replay": replay_table,
        "reds_per_100_landed_prs_observed": round(observed_red_per_pr, 2),
        "per_pr_sample": per_pr[-5:],
    }
    text = json.dumps(report, indent=2, sort_keys=False)
    print(text)
    if args.append:
        args.append.parent.mkdir(parents=True, exist_ok=True)
        summary = {k: report[k] for k in ("generated_at", "cap_in_log", "landed_prs", "batches", "red_batches", "waits",
                                          "bursts_over_cap", "batch_minutes_clean_median", "replay")}
        with args.append.open("a") as fh:
            fh.write(json.dumps(summary, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
