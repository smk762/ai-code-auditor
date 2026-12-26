"""Public watchdog report reduction allowlists top-level metadata keys."""
from __future__ import annotations

import json
from pathlib import Path

from auditor import watchdog_report


def test_public_read_report_strips_unallowlisted_top_level_fields(tmp_path: Path) -> None:
    raw = {
        "ran_at": "2026-12-24T00:00:00+00:00",
        "checks": [
            {"name": "box:lan", "status": "fail", "detail": "internal lan probe stderr", "since": "2026-12-24T00:00:00+00:00"},
            {"name": "poll", "status": "ok", "detail": "ok", "since": ""},
        ],
        "raw_output": "secret host diagnostic",
        "debug": {"host": "/srv/internal"},
    }
    (tmp_path / watchdog_report.REPORT_NAME).write_text(json.dumps(raw), encoding="utf-8")

    pub = watchdog_report.read_report(tmp_path)
    assert set(pub) == {"ran_at", "checks"}
    assert pub["ran_at"] == raw["ran_at"]
    assert "raw_output" not in json.dumps(pub) and "internal" not in json.dumps(pub)

    # A person reading with detail=True still gets the full fallback report when no separate detail file exists.
    full = watchdog_report.read_report(tmp_path, detail=True)
    assert full == raw


def test_detail_file_without_ran_at_is_not_taken_as_this_runs(tmp_path: Path) -> None:
    """Two files with no ``ran_at`` are not the same run: the public report stands in for the detail."""
    rep = {"checks": [{"name": "box:lan", "status": "fail", "detail": "public says only that it is failing",
                       "since": "2026-12-24T00:00:00+00:00"}]}
    other = {"checks": [{"name": "box:lan", "status": "fail", "detail": "internal lan probe stderr",
                         "since": "2026-12-24T00:00:00+00:00"}]}
    (tmp_path / watchdog_report.REPORT_NAME).write_text(json.dumps(rep), encoding="utf-8")
    (tmp_path / watchdog_report.DETAIL_NAME).write_text(json.dumps(other), encoding="utf-8")

    got = watchdog_report.read_report(tmp_path, detail=True)
    assert "internal lan probe stderr" not in json.dumps(got)
    assert got == rep
