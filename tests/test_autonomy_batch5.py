"""autonomy.load_config: every bad config is a ValueError naming the file, and an override can
pin a unit below the floor but never lift it above the ceiling."""
from __future__ import annotations

from pathlib import Path

import pytest


def _load(tmp_path: Path, text: str):
    from auditor import autonomy as au

    p = tmp_path / "autonomy.yaml"
    p.write_text(text)
    return au.load_config(p)


@pytest.mark.parametrize("text", [
    "default: [pr\n",
    "earn: [30, 60]\n",
    "earn: 30\n",
    "sensitive: [auth]\n",
    "sensitive: secrets\n",
    "predecessors: [a, b]\n",
    "overrides:\n  - {rank: merge, reason: trust me}\n",
    "ceiling: report\ndefault: report\nfloor: report\noverrides:\n  - {repo: a, rank: pr, reason: trust me}\n",
], ids=["broken_yaml", "earn_list", "earn_scalar", "sensitive_list", "sensitive_str", "predecessors_list",
        "override_above_default_ceiling", "override_above_ceiling"])
def test_a_bad_config_is_a_value_error(tmp_path: Path, text: str) -> None:
    with pytest.raises(ValueError, match="autonomy.yaml"):
        _load(tmp_path, text)


def test_a_directory_is_a_value_error(tmp_path: Path) -> None:
    from auditor import autonomy as au

    with pytest.raises(ValueError):
        au.load_config(tmp_path)


def test_an_override_may_still_pin_a_unit_to_report(tmp_path: Path) -> None:
    c = _load(tmp_path, "overrides:\n  - {repo: a, rank: report, reason: release freeze}\n")
    assert c.overrides[0]["rank"] == "report"
