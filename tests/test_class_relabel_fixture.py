"""The class-relabel fixture must give debug_print an example of its own.

web/e2e/mock.ts serves web/fixtures/labelling/class-relabel.json unchanged as
GET /audit/class-relabel.json. pack-forge-0000000082 is a print() left in
library code (stdout noise, including when the caller writes JSON). That is
debug_print, not an unlabelled logic_error.
"""
from __future__ import annotations

import json
from pathlib import Path

FIXTURE = Path(__file__).resolve().parents[1] / "web" / "fixtures" / "labelling" / "class-relabel.json"
PRINT_LEFT_IN = "pack-forge-0000000082"


def test_leftover_library_print_is_relabelled_debug_print() -> None:
    body = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert "debug_print" in body["new_classes"]
    item = next(r for r in body["items"] if r["id"] == PRINT_LEFT_IN)
    assert "print(" in item["desc"]
    assert item["label"] == "logic_error"  # the label it had before the class existed
    assert item["relabel"] == "debug_print"
