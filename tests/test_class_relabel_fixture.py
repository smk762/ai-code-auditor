"""The class-relabel fixture the web mock serves as GET /audit/class-relabel.json.

web/e2e/mock.ts answers that path from web/fixtures/labelling/class-relabel.json unchanged.
A gold row whose failure is the decode itself is undecodable_input. An empty relabel leaves
the pre-v9 unhandled_error label, so training or evaluation splits the new class.
"""
from __future__ import annotations

import json
from pathlib import Path

# Body of GET /audit/class-relabel.json (web/fixtures/labelling/index.json).
FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "labelling" / "class-relabel.json"
HARBOUR = "pack-harbour-0000000081"


def test_utf8_import_stop_is_relabelled_undecodable_input() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert "undecodable_input" in body["new_classes"]
    item = next(i for i in body["items"] if i["id"] == HARBOUR)
    text = f"{item['title']} {item['desc']}"
    # The decode itself is the failure, not one of several ways bad input fails.
    assert "UTF-8" in text and "can't be decoded" in text
    assert "or truncated" not in text and "or invalid" not in text
    assert item["label"] == "unhandled_error"  # the pre-v9 label the page's Keep still shows
    assert item["relabel"] == "undecodable_input"
