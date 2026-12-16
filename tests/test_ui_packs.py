"""The packs list and the pack page's data. Their shapes are checked by ``conftest`` on each answer."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from auditor import db, ui
from auditor.agent_pack import AgentCodingPack, rebuild_index, update_pack_status, write_pack
from auditor.db import FindingRecord

NOW = datetime.now(timezone.utc)


def _pack(out: Path, pack_id: str, *, repo: str = "forge", severity: str = "MEDIUM", score: float = 0.5,
          status: str = "open", detected_at: str = "", **more) -> None:
    write_pack(AgentCodingPack(
        work_item_id=pack_id, kind=more.pop("kind", "nightly"), priority={"severity": severity, "score": score},
        repo={"name": repo, "path": "", "base_branch": "dev"},
        location={"file_path": f"src/{pack_id}.py", "line": 3, "symbol": "", "code_snippet": "", "evidence": ""},
        narrative={"title": f"title {pack_id}", "description": "It **leaks**. <img src=x onerror=alert(1)>",
                   "recommendation": "Close it.", "acceptance_criteria": ["a"]},
        impact={"impacted_repos": [repo]},
        verification={"suggested_test_commands": []} | more.pop("verification", {}),
        provenance={"detected_at": detected_at}, status=status, **more), out)


@pytest.fixture
def packs(tmp_path: Path, memdb) -> Path:
    _pack(tmp_path, "low", severity="LOW", detected_at="2026-01-03T00:00:00Z")
    _pack(tmp_path, "high-a", severity="HIGH", score=0.8, detected_at="2026-01-01T00:00:00Z")
    _pack(tmp_path, "high-b", severity="HIGH", score=0.9, detected_at="2026-01-02T00:00:00Z")
    _pack(tmp_path, "crit", severity="CRITICAL", repo="harbour", detected_at="2026-01-01T12:00:00Z")
    _pack(tmp_path, "held", status="claimed", detected_at="2026-01-01T06:00:00Z")
    rebuild_index(tmp_path)
    return tmp_path


def _get(client: TestClient, path: str) -> dict:
    r = client.get(path)
    assert r.status_code == 200, r.text
    return r.json()


def _ids(d: dict) -> list[str]:
    return [p["id"] for p in d["packs"]]


def test_the_list_pages_in_order_and_counts_every_match(client: TestClient, packs: Path) -> None:
    first = _get(client, "/audit/packs/list.json?limit=2")
    rest = _get(client, "/audit/packs/list.json?limit=10&offset=2")
    assert _ids(first) + _ids(rest) == ["crit", "high-b", "high-a", "held", "low"]
    assert first["total"] == rest["total"] == 5
    assert _ids(_get(client, "/audit/packs/list.json?sort=found")) == ["low", "high-b", "crit", "held", "high-a"]


def test_status_tabs_keep_their_numbers_while_one_is_open(client: TestClient, packs: Path) -> None:
    d = _get(client, "/audit/packs/list.json?status=claimed,unverified&repo=forge")
    assert _ids(d) == ["held"] and d["total"] == 1
    assert (d["statuses"]["open"], d["statuses"]["claimed"], d["statuses"]["resolved"]) == (3, 1, 0)
    assert set(ui.PACK_STATUSES) <= set(d["statuses"])


def test_the_list_and_the_board_filter_alike(client: TestClient, packs: Path) -> None:
    for query in ("severity=HIGH", "repo=harbour", "q=HIGH-a", "kind=nightly", "layer=world_model"):
        listed, board = (_get(client, f"/audit/packs/{p}.json?{query}") for p in ("list", "board"))
        assert listed["total"] == board["total"], query
        assert listed["facets"] == board["facets"], query


def test_the_last_pack_moved_comes_first_when_sorted_by_it(client: TestClient, packs: Path) -> None:
    update_pack_status(packs, "low", "claimed", note="taken")
    assert _ids(_get(client, "/audit/packs/list.json?sort=moved"))[0] == "low"


def test_the_detail_routes_dont_hide_the_stored_pack(client: TestClient, packs: Path) -> None:
    assert _get(client, "/audit/packs/high-a")["work_item_id"] == "high-a"
    assert client.get("/audit/packs/nope/detail.json").status_code == 404


def test_a_packs_page_has_a_safe_brief_and_its_history(client: TestClient, packs: Path) -> None:
    update_pack_status(packs, "high-a", "claimed", note="on it")
    d = _get(client, "/audit/packs/high-a/detail.json")
    assert (d["title"], d["status"], d["severity"], d["repo"], d["path"]) == (
        "title high-a", "claimed", "HIGH", "forge", "src/high-a.py")
    assert "&lt;img src=x" in d["brief_html"] and "<img" not in d["brief_html"]
    assert "<h1" not in d["brief_html"]  # the page's own heading shows the title
    assert 'id="brief-' in d["brief_html"]  # links into the old page's headings still land
    assert (d["history"][-1]["status"], d["history"][-1]["note"]) == ("claimed", "on it")
    assert d["evidence"] is None and d["guard"] is None


def test_evidence_says_which_tests_proved_the_fix(client: TestClient, packs: Path) -> None:
    _pack(packs, "proven", status="resolved", verification={"evidence": {
        "kind": "repro", "reason": "fails on dev, passes with the fix", "at": "2026-01-04T00:00:00Z", "repro": {
            "repro": ["t::new"], "base": {"t::new": "failed", "t::old": "passed"},
            "patched": {"t::new": "passed", "t::old": "passed", "t::other": "passed"}, "notes": ["ran twice"]}}})
    ev = _get(client, "/audit/packs/proven/detail.json")["evidence"]
    assert ev["repro"] == ["t::new"] and ev["notes"] == ["ran twice"] and ev["waiver"] == ""
    assert ev["others"] == [{"test": "t::old", "patched": "passed", "base": "passed"},
                            {"test": "t::other", "patched": "passed", "base": "not run"}]


def test_a_class_pack_shows_its_guards_and_the_findings_it_stands_for(client: TestClient, packs: Path) -> None:
    _pack(packs, "pack-class-leak", kind="class_guard", governance={
        "class_id": "leak", "guard_type": "lint", "children": ["high-a", "pruned"],
        "class_guard": {"forge": {"commit": "abc123", "proof_test": "t::guard", "proof": {"status": "proven"}},
                        "harbour": {"commit": "def456"}}})
    guard = _get(client, "/audit/packs/pack-class-leak/detail.json")["guard"]
    assert [(g["repo"], g["status"]) for g in guard["guards"]] == [("forge", "proven"), ("harbour", "pending")]
    assert [(c["id"], c["status"]) for c in guard["children"]] == [("high-a", "open"), ("pruned", "")]


def test_a_pack_links_the_newest_finding_it_is_about_and_its_merged_prs(client: TestClient, packs: Path, memdb) -> None:
    with memdb() as s:
        for id_, run in ((1, "run-1"), (2, "run-2")):
            s.add(FindingRecord(id=id_, run_id=run, repo="forge", file_path="src/high-a.py", line=3, severity="HIGH",
                                finding_type="bug", title="title high-a", source="llm", created_at=NOW))
    (packs / "trust_prs.json").write_text(json.dumps({"prs": [
        {"repo": "forge", "number": 8, "title": "Close it", "url": "https://example.test/forge/pull/8",
         "merged_at": "2026-01-02T00:00:00Z", "pack_ids": ["high-a", "low"]}, "junk", {"number": 9}]}))
    d = _get(client, "/audit/packs/high-a/detail.json")
    assert d["finding"] == {"id": 2, "run_id": "run-2"}
    assert [p["number"] for p in d["merged_prs"]] == [8]
    other = _get(client, "/audit/packs/high-b/detail.json")
    assert other["finding"] is None and other["merged_prs"] == []


def test_a_packs_page_shows_while_the_database_is_down(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    @contextmanager
    def down():
        raise OperationalError("select", {}, Exception("no server"))
        yield

    monkeypatch.setattr(db, "db_session", down)
    _pack(tmp_path, "high-a")
    d = _get(client, "/audit/packs/high-a/detail.json")
    assert d["title"] == "title high-a" and d["finding"] is None
