"""Month-end projection and days_left share one date basis: today to reset.

GET /audit/usage/budget.json is usage_data's month block. Projecting over
days_left - 1 (the chart's last in-month day) under-reports the warning by one
day of burn. The spend fixture the usage page serves must agree too.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from auditor.audit_api import app
from auditor.spend_ledger import get_ledger

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "spend" / "budget.json"


def test_budget_route_projects_one_burn_day_per_day_left() -> None:
    get_ledger().record("audit", "claude-haiku-5-5", 7_000_000, 0, note="argus-mask")  # $0.70 recurring
    month = TestClient(app).get("/audit/usage/budget.json").json()["month"]
    assert month["days_left"] >= 1 and month["burn_per_day"] > 0
    # off by a full day of burn on the old formula; rounding noise is far smaller
    off = abs(month["projected"] - (month["spent"] + month["burn_per_day"] * month["days_left"]))
    assert off < month["burn_per_day"] / 2


def test_budget_fixture_projection_matches_days_left() -> None:
    month = json.loads(FIXTURE.read_text(encoding="utf-8"))["month"]
    expected = month["spent"] + month["burn_per_day"] * month["days_left"]
    assert month["projected"] == round(expected, 4)
