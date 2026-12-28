"""Night-page class guard coverage & shared-helper report (#771 task 6, auditor/class_night.py)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from auditor.class_night import class_coverage_report


def _write_pack(out: Path, pack_id: str, data: dict) -> str:
    rel = f"agent_packs/{pack_id}.yaml"
    p = out / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return rel


def test_class_coverage_counts_repos_open_baseline_and_weekly_new(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    recent = (now - timedelta(days=2)).isoformat()
    old = (now - timedelta(days=20)).isoformat()

    cg_path = _write_pack(tmp_path, "pack-class-path-traversal", {
        "work_item_id": "pack-class-path-traversal",
        "kind": "class_guard",
        "status": "in_progress",
        "governance": {
            "class_id": "path_traversal",
            "guard_type": "helper",
            "reference_helper": "argus_cortex.fs",
            "class_coverage": {
                "n_covered": 2,
                "n_total": 3,
                "remaining": ["argus-lens"],
                "done": False,
            },
        },
    })
    entries = [
        {"id": "pack-class-path-traversal", "kind": "class_guard", "layer": "specialist", "status": "in_progress",
         "path": cg_path, "detected_at": old},
        {"id": "pack-r1-a", "kind": "nightly", "layer": "specialist", "status": "open",
         "finding_class": "path_traversal", "detected_at": recent, "duplicate_of": ""},
        {"id": "pack-r1-b", "kind": "nightly", "layer": "specialist", "status": "claimed",
         "finding_class": "path_traversal", "detected_at": old, "duplicate_of": ""},
        {"id": "pack-r1-dup", "kind": "nightly", "layer": "specialist", "status": "open",
         "finding_class": "path_traversal", "detected_at": recent, "duplicate_of": "pack-r1-a"},
        {"id": "pack-r1-res", "kind": "nightly", "layer": "specialist", "status": "resolved",
         "finding_class": "path_traversal", "detected_at": recent, "duplicate_of": ""},
    ]
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}), encoding="utf-8")
    (tmp_path / "shared_helpers.json").write_text(json.dumps({
        "rules": {
            "cortex-copy": {
                "since": "0.8.0",
                "summary": {"done": 22, "repos": 29, "copies": 0, "exempt": 1, "not_reached": ["voluptas"]},
            },
        },
    }), encoding="utf-8")

    rep = class_coverage_report(tmp_path, days=7, now=now)
    assert rep["days"] == 7
    assert len(rep["classes"]) == 1
    row = rep["classes"][0]
    assert row["class_id"] == "path_traversal"
    assert row["guard_type"] == "helper"
    assert row["reference_helper"] == "argus_cortex.fs"
    assert (row["repos_covered"], row["repos_affected"], row["remaining"]) == (2, 3, ["argus-lens"])
    # open + claimed (duplicate and resolved excluded from open_baseline)
    assert row["open_baseline"] == 2
    # pack-r1-a (open, recent) + pack-r1-res (resolved, recent); duplicate excluded
    assert row["new_last_week"] == 2
    assert rep["shared_helpers"] == [{
        "rule": "cortex-copy",
        "since": "0.8.0",
        "done": 22,
        "repos": 29,
        "copies": 0,
        "exempt": 1,
        "not_reached": ["voluptas"],
    }]


def test_class_coverage_route_handles_empty_output_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    from auditor.audit_api import app

    client = TestClient(app)
    resp = client.get("/audit/night/class-coverage.json")
    assert resp.status_code == 200
    assert resp.json() == {"days": 7, "classes": [], "shared_helpers": []}


def test_class_coverage_tolerates_malformed_numbers_naive_now_and_blank_remaining(tmp_path: Path) -> None:
    cg_path = _write_pack(tmp_path, "pack-class-ssrf", {
        "work_item_id": "pack-class-ssrf",
        "kind": "class_guard",
        "governance": {
            "class_id": "ssrf",
            "class_coverage": {"n_covered": "bad", "n_total": None, "remaining": ["", "argus-lens"]},
        },
    })
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({
        "packs": [{"id": "pack-class-ssrf", "kind": "class_guard", "layer": "specialist", "path": cg_path}],
    }), encoding="utf-8")
    (tmp_path / "shared_helpers.json").write_text(json.dumps({
        "rules": {"cortex-copy": {"since": "0.8.0", "summary": {"done": "?", "repos": True, "copies": []}}},
    }), encoding="utf-8")
    rep = class_coverage_report(tmp_path, now=datetime(2026, 12, 17, 12, 0))  # naive now
    assert rep["classes"][0]["repos_covered"] == 0
    assert rep["classes"][0]["remaining"] == ["(unreadable child)", "argus-lens"]
    assert rep["shared_helpers"][0]["done"] == 0 and rep["shared_helpers"][0]["repos"] == 0


def test_an_infinite_count_in_the_shared_helper_report_reads_as_zero(tmp_path: Path) -> None:
    # pack-ai-code-auditor-2bdc6332a4: json reads 1e999 and Infinity as float infinity, and int() of it overflows
    (tmp_path / "shared_helpers.json").write_text(
        '{"rules": {"cortex-copy": {"summary": {"done": 1e999, "repos": -Infinity, "copies": 3}}}}', encoding="utf-8")
    [row] = class_coverage_report(tmp_path)["shared_helpers"]
    assert (row["done"], row["repos"], row["copies"]) == (0, 0, 3)
