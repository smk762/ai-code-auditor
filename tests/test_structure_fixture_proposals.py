"""The checked-in structure proposal fixtures must describe every proposed import."""
from __future__ import annotations

import json
from pathlib import Path


FIXTURE = Path(__file__).parents[1] / "web/fixtures/structure/cycle-cyc-0001.json"


def test_cycle_0001_move_imports_load_anvil_from_both_sides() -> None:
    proposal = json.loads(FIXTURE.read_text(encoding="utf-8"))["proposal"]

    assert {tuple(edge.values()) for edge in proposal["add"]} == {
        ("forge/bellows.py", "forge/shared.py"),
        ("forge/anvil.py", "forge/shared.py"),
    }
