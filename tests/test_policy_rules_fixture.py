"""The policy-rules fixture the trust page is shown from (web/e2e) gives each tier the bound its own clean run count
gives in auditor/autonomy.py, not one shared number."""
from __future__ import annotations

import json
from pathlib import Path

from auditor import autonomy

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "trust" / "policy-rules.json"


def test_each_tiers_failure_rate_bound_is_the_bound_of_its_own_clean_run_count() -> None:
    tiers = json.loads(FIXTURE.read_text(encoding="utf-8"))["defines"]["tiers"]
    assert [t["n"] for t in tiers] == [30, 45, 60]
    for tier in tiers:
        assert tier["failure_rate_bound"] == autonomy.upper_bound(tier["n"]), tier["tier"]
