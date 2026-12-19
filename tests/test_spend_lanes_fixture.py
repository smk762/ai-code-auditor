"""The spend lanes fixture must attribute every process cost to its lane.

web/e2e/mock.ts serves web/fixtures/spend/lanes.json unchanged as GET /audit/usage/lanes.json.
A rollup of processes by lane has to match each lane total: the month fixture used to leave
0.868 of conductor inside the Other bucket (lane ``other``), so conductor came out short.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

# Body of GET /audit/usage/lanes.json (web/fixtures/spend/index.json).
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "spend" / "lanes.json"


def test_lane_process_costs_reconcile_with_lane_totals() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    by_lane: dict[str, float] = defaultdict(float)
    for proc in body["processes"]:
        by_lane[proc["lane"]] += proc["cost"]

    mismatches = []
    for lane in body["lanes"]:
        rolled = round(by_lane.pop(lane["lane"], 0.0), 4)
        if rolled != lane["cost"]:
            mismatches.append((lane["lane"], rolled, lane["cost"]))
    leftover = {name: round(cost, 4) for name, cost in by_lane.items() if round(cost, 4)}
    assert not mismatches, mismatches
    assert not leftover, leftover
    assert round(sum(p["cost"] for p in body["processes"]), 4) == body["range_totals"]["cost"]
