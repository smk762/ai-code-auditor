"""The activity fixture's recurrences_total must be the rows it actually lists.

web/e2e/mock.ts serves web/fixtures/trust/activity.json unchanged as
GET /audit/trust/activity.json. The gates page
(web/src/app/ui/trust/gates/Recurrences.tsx) shows recurrences_total beside
that list, so a total the array does not contain is a count the page cannot support.
A capped export has to say so, with a truncation marker and a page size; this
fixture's ids run c000000000 through c000000033 with no gap, under the example cap.
"""
from __future__ import annotations

import json
from pathlib import Path

# Body of GET /audit/trust/activity.json (web/fixtures/trust/index.json).
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "trust" / "activity.json"


def test_activity_recurrences_total_matches_the_listed_rows() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    listed = body["recurrences"]
    total = body["recurrences_total"]
    if body.get("truncated"):
        page = body.get("page_size")
        assert isinstance(page, int) and 0 < page < total
        assert len(listed) <= page
    else:
        assert total == len(listed), (total, len(listed))
