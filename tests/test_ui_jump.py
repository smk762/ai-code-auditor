"""Quick jump (auditor/ui_jump.py): what the web app's search box offers with no model and no search service."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.routing import Match

from auditor import rag_client, ui_jump
from auditor.audit_api import app
from auditor.db import AuditRun, utcnow


def _pack(pid: str, title: str, repo: str = "forge", severity: str = "HIGH", status: str = "open") -> dict:
    return {"id": pid, "title": title, "repo": repo, "severity": severity, "status": status,
            "file_path": f"/srv/{repo}/src/pool.py"}


@pytest.fixture
def out(tmp_path: Path, memdb, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "agent_packs").mkdir()
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [
        _pack("pack-forge-aa11", "Connection pool leaks a socket", status="resolved"),
        _pack("pack-forge-bb22", "Connection pool leaks a socket on retry", severity="LOW"),
        _pack("pack-forge-cc33", "Connection pool leaks a file", severity="CRITICAL"),
        _pack("pack-harbour-dd44", "Timer never stopped", repo="harbour", severity="MEDIUM"),
        "not a pack", {"title": "no id"},
    ]}))
    cfg = SimpleNamespace(repos=[SimpleNamespace(name="harbour"), SimpleNamespace(name="forge")])
    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr("auditor.ui_wiki.wiki_repos", lambda _out: {
        "repos": [{"repo": "harbour", "pages": [{"slug": "setup", "title": "Setting up the timer"}]}]})
    with memdb() as s:
        s.add(AuditRun(run_id="repo-audit-0042", pipeline="repo-audit", status="success", started_at=utcnow(), metadata_json={}))
    return tmp_path


def _served(url: str) -> bool:
    path = url.partition("?")[0]
    return any(r.matches({"type": "http", "method": "GET", "path": path})[0] is Match.FULL for r in app.routes)


def _ids(res: dict, kind: str = "pack") -> list[str]:
    return [i["id"] for i in res["items"] if i["kind"] == kind]


def test_a_pack_is_found_by_the_end_of_its_id_or_its_title_words(out: Path) -> None:
    assert _ids(ui_jump.jump(out, "cc33")) == ["pack-forge-cc33"]
    assert _ids(ui_jump.jump(out, "socket pool")) == ["pack-forge-bb22", "pack-forge-aa11"]  # open before resolved
    assert _ids(ui_jump.jump(out, "connection pool"))[0] == "pack-forge-cc33"  # then most severe


def test_a_word_inside_an_ids_hash_comes_after_the_titles_that_have_it(out: Path) -> None:
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [
        _pack("pack-forge-e9addb0", "Timer never stopped", severity="CRITICAL"), _pack("pack-forge-1234", "Add a timeout", severity="LOW")]}))
    assert _ids(ui_jump.jump(out, "add")) == ["pack-forge-1234", "pack-forge-e9addb0"]


def test_every_row_opens_a_page_that_is_served(out: Path) -> None:
    for q in ("harb", "cc33", "0042", "setting timer"):
        items = ui_jump.jump(out, q)["items"]
        assert items and all(_served(i["url"]) for i in items), q


def test_repos_runs_and_wiki_pages_are_found_too(out: Path) -> None:
    assert _ids(ui_jump.jump(out, "harb"), "repo") == ["harbour"]
    assert _ids(ui_jump.jump(out, "0042"), "run") == ["repo-audit-0042"]
    assert [i["url"] for i in ui_jump.jump(out, "setting timer")["items"]] == ["/ui/wiki/harbour/setup"]


def test_filters_narrow_and_are_completed_as_typed(out: Path) -> None:
    assert _ids(ui_jump.jump(out, "repo:harbour")) == ["pack-harbour-dd44"]
    assert _ids(ui_jump.jump(out, "pool status:resolved")) == ["pack-forge-aa11"]
    assert _ids(ui_jump.jump(out, "pool severity:low")) == ["pack-forge-bb22"]
    assert ui_jump.jump(out, "pool sev")["complete"] == ["severity:"]
    assert ui_jump.jump(out, "repo:fo")["complete"] == ["repo:forge"]
    assert ui_jump.jump(out, "repo:")["complete"] == ["repo:forge", "repo:harbour"]
    assert ui_jump.jump(out, "repo:forge")["complete"] == []
    assert ui_jump.jump(out, "repo:fo ")["complete"] == []  # no longer being typed


def test_no_result_offers_the_nearest_query_that_has_one(out: Path) -> None:
    assert ui_jump.jump(out, "conection pool")["did_you_mean"] == "connection pool"
    assert ui_jump.jump(out, "timer repo:forge")["did_you_mean"] == "timer"
    assert ui_jump.jump(out, "zzzzqq")["did_you_mean"] == ""
    assert ui_jump.jump(out, "pool")["did_you_mean"] == ""


def test_a_changed_index_is_read_again(out: Path) -> None:
    assert _ids(ui_jump.jump(out, "freshly")) == []
    path = out / "agent_packs" / "INDEX.json"
    path.write_text(json.dumps({"packs": [_pack("pack-forge-ee55", "Freshly written pack title")]}))
    assert _ids(ui_jump.jump(out, "freshly")) == ["pack-forge-ee55"]


def test_one_broken_source_leaves_the_others(out: Path, monkeypatch) -> None:
    def down(_out):
        raise RuntimeError("no wiki")

    monkeypatch.setattr("auditor.ui_wiki.wiki_repos", down)
    res = ui_jump.jump(out, "timer")
    assert _ids(res) == ["pack-harbour-dd44"] and res["errors"] == ["wiki: RuntimeError: no wiki"]


def test_the_route_answers_with_the_search_service_down(client, out: Path, monkeypatch) -> None:
    def unreachable(*_a, **_k):
        raise RuntimeError("rag-chat unreachable")

    monkeypatch.setattr(rag_client, "search", unreachable)
    assert client.get("/audit/search", params={"q": "timer"}).status_code == 502
    r = client.get("/audit/jump.json", params={"q": "timer"})
    assert r.status_code == 200 and _ids(r.json()) == ["pack-harbour-dd44"]
    assert client.get("/audit/jump.json").json()["items"] == []
