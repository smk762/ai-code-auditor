"""The review overview fixture's night run must not be dated before its own id.

The review UI's GET /audit/summary.json is served from this file (web/fixtures/review/index.json,
web/e2e/mock.ts). The night page orders sessions by the timestamp in run_id
(auditor.ui_night.SESSION_RE); the overview shows night.generated_at. A run cannot be
generated before the instant its id stamps, so the two clocks have to describe the same run.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from auditor.ui_night import SESSION_RE

# Body of GET /audit/summary.json (web/fixtures/review/index.json).
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "review" / "summary.json"


def _run_stamp(run_id: str) -> datetime | None:
    """The same stamp SESSION_RE uses to order night sessions, or None when the id has none."""
    matched = SESSION_RE.match(run_id)
    if not matched:
        return None
    return datetime.strptime(matched.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)


def test_findings_rollup_agrees_with_last_run_for_the_same_run_id() -> None:
    """Both blocks describe GET /audit/summary.json: same run means the same numbers.

    auditor.ui.summary_data reads ``last_run`` from the newest run and ``findings`` from
    the newest run that stored findings (auditor.ui.py:107), and the findings block
    repeats that run's run_id, pipeline and started_at. A consumer reading both counts a
    run with one total in ``last_run.findings`` and another in ``findings.total``.
    """
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    run, findings = data["last_run"], data["findings"]
    assert findings["run_id"] == run["run_id"], (findings["run_id"], run["run_id"])
    assert findings["started_at"] == run["started_at"]
    assert findings["total"] == run["findings"], (findings["total"], run["findings"])
    assert findings["repos"] == len(run["scanned_repos"]), (findings["repos"], run["scanned_repos"])
    assert findings["repos"] == run["repos_total"], (findings["repos"], run["repos_total"])
    assert findings["total"] == sum(findings["by_severity"].values()), findings["by_severity"]


def test_night_run_id_is_not_later_than_generated_at() -> None:
    night = json.loads(FIXTURE.read_text(encoding="utf-8"))["night"]
    started = _run_stamp(str(night["run_id"]))
    assert started is not None, night["run_id"]
    generated = datetime.fromisoformat(str(night["generated_at"]))
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=timezone.utc)
    assert started <= generated, (night["run_id"], night["generated_at"])
