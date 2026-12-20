"""The findings list fixture must follow findings_data's delta rules.

``GET /audit/findings/list.json`` is what the findings page reads. The e2e mock serves
``web/fixtures/findings/list.json`` unchanged. ``auditor.ui_runs.findings_data`` sets ``is_new``
from the same new-set that ``delta.new`` counts, and every finding in a repo the baseline never
scanned is in that set (bombadil aside, which the delta drops).
"""
from __future__ import annotations

import json
from pathlib import Path

from auditor.bombadil import SOURCE as BOMBADIL_SOURCE

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "findings" / "list.json"


def test_list_fixture_is_new_matches_delta() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    delta = body["delta"]
    findings = body["findings"]
    # The unfiltered page lists the whole run, so the per-row flags are the new-set itself.
    assert body["filters"]["change"] == "all"
    assert body["filtered_total"] == body["total"] == len(findings)
    first = set(delta["first_scan_repos"])
    not_marked = [
        f["id"] for f in findings
        if f["repo"] in first and f.get("source") != BOMBADIL_SOURCE and not f.get("is_new")
    ]
    assert not_marked == []
    new = [f for f in findings if f.get("is_new")]
    assert delta["new"] == len(new)
    assert delta["first_scan_new"] == sum(f["repo"] in first for f in new)
