"""The trust evidence fixture must not quote precision below its minimum sample."""
from __future__ import annotations

import json
from pathlib import Path

# Body of GET /audit/trust/evidence.json (web/fixtures/trust/index.json).
# web/e2e serves this file unchanged, and the gates page prints by-cause precision whenever it is present.
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "trust" / "evidence.json"


def test_insufficient_precision_is_withheld_and_counts_reconcile() -> None:
    precision = json.loads(FIXTURE.read_text(encoding="utf-8"))["causes"]["precision"]
    by_cause = precision.get("by_cause") or {}
    if by_cause:
        counted = sum(int(row["n"]) for row in by_cause.values())
        assert counted == precision["n"], (
            f"per-cause sample counts sum to {counted}, not the overall n {precision['n']}"
        )
    insufficient = precision["status"] == "insufficient" or precision["n"] < precision["min_sample"]
    if insufficient:
        assert precision.get("overall") is None
        assert not by_cause
        assert all(row.get("precision") is None for row in by_cause.values())


def test_runtime_waivers_name_the_requirement() -> None:
    evidence = json.loads(FIXTURE.read_text(encoding="utf-8"))

    for item in evidence["runtime"]["items"]:
        assert item["needs"] in item["waiver"]
        assert "two running copies" not in item["waiver"]
