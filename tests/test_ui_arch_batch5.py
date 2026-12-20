"""auditor/ui_arch.py: a malformed candidates report or an unreadable decisions file is reported,
never a crash or "no data"."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from auditor import ui_arch


@pytest.mark.parametrize("text", ["candidates: [1, 2\n", "- just\n- a list\n"], ids=["truncated", "not_a_mapping"])
def test_a_malformed_candidates_report_is_an_error_not_a_crash(tmp_path: Path, text: str) -> None:
    (tmp_path / "extraction_candidates.yaml").write_text(text)
    dec = tmp_path / "d.json"
    dec.write_text(json.dumps({"decisions": {"c1": {"status": "approved", "title": "kept"}}}))
    got = ui_arch._candidates(tmp_path, dec)
    assert got["candidates_error"] and [c["id"] for c in got["candidates"]] == ["c1"]  # decisions still shown


def test_an_unreadable_decisions_file_is_reported_with_no_candidates_file(tmp_path: Path) -> None:
    dec = tmp_path / "d.json"
    dec.write_text('{"decisions": [1]}')
    got = ui_arch._candidates(tmp_path, dec)
    assert got is not None and got["decisions_error"] and got["candidates"] == []
    dec.unlink()
    assert ui_arch._candidates(tmp_path, dec) is None


def test_extraction_list_clamps_negative_offset_and_limit(tmp_path: Path, monkeypatch) -> None:
    """A negative offset must not take a trailing row, and a negative limit must not shrink the page."""
    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(tmp_path / "missing.json"))
    (tmp_path / "extraction_candidates.yaml").write_text(yaml.safe_dump({
        "generated_at": "t",
        "candidates": [{"id": f"c{i}", "title": f"c{i}", "repos_involved": ["r"]} for i in range(3)],
    }))

    neg_off = ui_arch.extraction_list(tmp_path, offset=-1, limit=50)
    assert [c["id"] for c in neg_off["candidates"]] == ["c0", "c1", "c2"]
    assert neg_off["total"] == 3
    assert neg_off["filters"] == {"view": "", "repo": "", "limit": 50, "offset": 0}

    neg_lim = ui_arch.extraction_list(tmp_path, offset=0, limit=-5)
    assert [c["id"] for c in neg_lim["candidates"]] == ["c0"]
    assert neg_lim["filters"]["limit"] == 1 and neg_lim["filters"]["offset"] == 0

    huge = ui_arch.extraction_list(tmp_path, limit=10_000, offset=-3)
    assert huge["filters"]["limit"] == 500
    assert [c["id"] for c in huge["candidates"]] == ["c0", "c1", "c2"]

    page = ui_arch.extraction_list(tmp_path, offset=1, limit=1)
    assert [c["id"] for c in page["candidates"]] == ["c1"]
    assert page["filters"]["offset"] == 1 and page["filters"]["limit"] == 1
