"""The findings trend fixture must follow the carry-forward rule of ``auditor.ui_runs._history``.

``GET /audit/findings/trends.json`` is what the trends page reads. The e2e mock serves
``web/fixtures/findings/trends.json`` unchanged, and the server's history counts every repo at
its latest audit: a repo a run did not scan keeps the counts of the last point that scanned it,
it never gets numbers of its own. A repo no earlier point scanned is absent from ``by_repo``.
A point that reports a repo it never scanned, with numbers that are not the carried-forward
ones, shows the trend a scan that never happened.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "findings" / "trends.json"


def _history() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["history"]


def test_trends_fixture_carries_unscanned_repos_forward_unchanged() -> None:
    history = _history()
    assert history
    for i, point in enumerate(history):
        scanned = set(point["scanned_repos"])
        for repo, counts in point["by_repo"].items():
            if repo in scanned:
                continue
            earlier = [p for p in history[:i] if repo in p["scanned_repos"]]
            assert earlier, f"{point['run_id']} counts {repo}, which no run scanned before it"
            carried = earlier[-1]["by_repo"].get(repo)
            assert counts == carried, (
                f"{point['run_id']} did not scan {repo}, so by_repo[{repo!r}] must be the "
                f"carried-forward {carried} of {earlier[-1]['run_id']}, not {counts}"
            )
