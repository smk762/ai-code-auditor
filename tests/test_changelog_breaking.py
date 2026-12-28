"""A breaking rename is filed as breaking, with the old name and the migration path (#1456).

`awaiting-evidence` became `needs-evidence`: dashboards, MCP clients, the merge bot's checks and external automation
filter on the label, so the rename is a contract change and one reading CHANGELOG.md to plan an upgrade must not have
to find it under Added.
"""
from __future__ import annotations

import re
from pathlib import Path

CHANGELOG = (Path(__file__).resolve().parents[1] / "CHANGELOG.md").read_text(encoding="utf-8")
OLD, NEW = "awaiting-evidence", "needs-evidence"


def _unreleased() -> dict[str, str]:
    """The [Unreleased] section's subsections by name ("Added", "Changed", ...)."""
    body = CHANGELOG.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    parts = re.split(r"^### (\w+)\s*$", body, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_the_rename_is_not_filed_under_added() -> None:
    added = _unreleased()["Added"]
    assert not re.search(rf"`?{OLD}`?\s+is now\s+`?{NEW}`?", added), (
        "the label rename reads as a feature addition: file it as breaking (Removed/Changed)")


def test_the_rename_is_a_breaking_entry_with_the_old_name_and_the_migration_path() -> None:
    sections = _unreleased()
    entries = [e for name in ("Removed", "Changed") for e in sections.get(name, "").split("\n- ")[1:]]
    renaming = [e for e in entries if OLD in e and NEW in e]
    assert renaming, f"no Removed/Changed entry names both `{OLD}` and `{NEW}`"
    assert any("BREAKING" in e for e in renaming), f"the `{OLD}` rename is not marked as breaking"
    assert any("migrat" in e.lower() or "swap" in e.lower() for e in renaming), (
        "the breaking entry says neither what migrates the old label nor how")
