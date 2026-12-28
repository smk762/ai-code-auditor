"""Extraction candidates become work only when approved (auditor/extraction.py)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, UTC
from pathlib import Path

import pytest

from auditor import extraction as ex


@pytest.fixture(autouse=True)
def _no_rag(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")


def _cand(cid: str, units: list[tuple[str, str, str]], **kw) -> dict:
    return {"id": cid, "title": f"Extract {units[0][2]}", "extraction_score": 0.9,
            "repos_involved": sorted({r for r, _, _ in units}),
            "source_units": [{"repo": r, "path": f"/home/smk/mirrors/{r}/{p}", "symbols": [s]} for r, p, s in units],
            **kw}


SHA = [("argus-atlas", "src/argus_atlas/hashing.py", "sha256_bytes"),
       ("argus-mint", "src/argus_mint/cards.py", "sha256_hex"),
       ("argus-curator", "src/argus_curator/consent.py", "_sha256"),
       ("argus-echo", "engines/qwen/tests/test_checkpoints.py", "_sha")]
NOW = [("agent-composer", "app/util.py", "_now"), ("argus-forge", "src/f/t.py", "_now")]


def test_ids_without_last_seen_expire(tmp_path: Path) -> None:
    # Set up an extraction_ids.json with an old/missing last_seen entry
    ids_path = tmp_path / ex.IDS_FILE
    old_date = (datetime.now(UTC) - timedelta(days=ex.IDS_KEEP_DAYS + 10)).isoformat()
    data = {
        "updated_at": old_date,
        "ids": {"ext-missing-seen": ["some:repo:sym"]},
        "last_seen": {}  # missing entry for ext-missing-seen
    }
    ids_path.write_text(json.dumps(data))

    # Run stabilize_ids with a fresh candidate that doesn't match ext-missing-seen
    cands = [_cand("ext-other", NOW)]
    ex.stabilize_ids(cands, tmp_path)

    # ext-missing-seen should have expired and not be in the updated ids file
    res = json.loads(ids_path.read_text())
    assert "ext-missing-seen" not in res.get("ids", {})


def test_decision_backed_id_without_last_seen_is_retained(tmp_path: Path) -> None:
    decisions = {"ext-shar-005": {"status": "approved", "all_units": ex.units_of(_cand("x", SHA))}}

    # No extraction_ids.json yet (or lost/truncated), and the decided cluster is absent this run.
    ex.stabilize_ids([_cand("ext-other", NOW)], tmp_path, decisions)

    res = json.loads((tmp_path / ex.IDS_FILE).read_text())
    assert "ext-shar-005" in res["ids"]
    assert "ext-shar-005" in res["last_seen"]

    # When the cluster returns on a later run even without decisions, it keeps its original id.
    back = [_cand("ext-new-rank", SHA[:3])]
    ex.stabilize_ids(back, tmp_path)
    assert back[0]["id"] == "ext-shar-005"


def test_decision_backed_id_with_expired_last_seen_is_retained(tmp_path: Path) -> None:
    ids_path = tmp_path / ex.IDS_FILE
    old_date = (datetime.now(UTC) - timedelta(days=ex.IDS_KEEP_DAYS + 10)).isoformat()
    ids_path.write_text(json.dumps({
        "updated_at": old_date,
        "ids": {"ext-shar-005": ["argus-atlas:src/argus_atlas/hashing.py:sha256_bytes"],
                "ext-stale": ["some:repo:sym"]},
        "last_seen": {"ext-shar-005": old_date, "ext-stale": old_date},
    }))
    decisions = {"ext-shar-005": {"status": "approved", "all_units": ex.units_of(_cand("x", SHA))}}

    ex.stabilize_ids([_cand("ext-other", NOW)], tmp_path, decisions)

    res = json.loads(ids_path.read_text())
    assert "ext-shar-005" in res["ids"]
    assert res["last_seen"]["ext-shar-005"] > old_date
    assert "ext-stale" not in res["ids"]
