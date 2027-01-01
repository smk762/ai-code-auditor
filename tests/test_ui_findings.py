"""The findings pages' data: the list, the trend, one finding. Their shapes are checked by ``conftest`` on each answer."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from auditor import pack_feedback, ui_findings, ui_runs, ui_wiki
from auditor.agent_pack import BULK_WONTFIX_MAX, AgentCodingPack, rebuild_index, write_pack
from auditor.db import AuditRun, FindingRecord

NOW = datetime.now(timezone.utc)


def _run(s, run_id: str, hours_ago: float, repos: tuple[str, ...], **more) -> None:
    s.add(AuditRun(run_id=run_id, pipeline=more.pop("pipeline", "repo-audit"), status="success",
                   started_at=NOW - timedelta(hours=hours_ago), finished_at=NOW - timedelta(hours=hours_ago),
                   metadata_json={"scanned_repos": list(repos)}))


def _finding(s, id_: int, run_id: str, title: str, *, repo: str = "forge", sev: str = "HIGH", line: int = 1,
             file: str = "src/queue.py") -> None:
    s.add(FindingRecord(id=id_, run_id=run_id, repo=repo, file_path=file, line=line, finding_type="bug", severity=sev,
                        title=title, source="llm", created_at=NOW))


def _pack(out: Path, pack_id: str, title: str, *, status: str = "open", note: str = "") -> None:
    write_pack(AgentCodingPack(
        work_item_id=pack_id, kind="nightly", priority={"severity": "HIGH", "score": 0.8},
        repo={"name": "forge", "path": "", "base_branch": "dev"},
        location={"file_path": "src/queue.py", "line": 1, "symbol": "", "code_snippet": "", "evidence": ""},
        narrative={"title": title, "description": "The **file** stays open. <script>alert(1)</script>",
                   "recommendation": "Use `with`.", "acceptance_criteria": ["a"]},
        impact={"impacted_repos": ["forge"]}, verification={"suggested_test_commands": []},
        repair={"draft_pr_url": "https://example.test/forge/pull/7"}, status=status, status_note=note,
        status_updated_at=NOW.isoformat() if note else ""), out)


@pytest.fixture
def runs(memdb, tmp_path: Path) -> Path:
    """Three audits of forge, the last one with harbour for the first time."""
    with memdb() as s:
        _run(s, "run-1", 72, ("forge",))
        _finding(s, 1, "run-1", "File handle is left open after an early return", line=10)
        _finding(s, 2, "run-1", "Wrong total", sev="LOW", file="src/report.py")
        _run(s, "run-2", 48, ("forge",))
        _finding(s, 3, "run-2", "File handle left open after the early return", line=12)
        _finding(s, 4, "run-2", "Two workers claim one job", sev="CRITICAL", line=40)
        _finding(s, 5, "run-2", "Unused branch", sev="INFO", line=90)
        _run(s, "run-3", 24, ("forge", "harbour"))
        _finding(s, 6, "run-3", "Two workers claim one job", sev="CRITICAL", line=41)
        _finding(s, 7, "run-3", "Cache key has no locale", repo="harbour", file="web/cache.ts")
    _pack(tmp_path, "pack-handle", "File handle left open after the early return")
    _pack(tmp_path, "pack-claim", "Two workers claim one job", status="claimed")
    rebuild_index(tmp_path)
    return tmp_path


def _get(client: TestClient, path: str) -> dict:
    r = client.get(path)
    assert r.status_code == 200, r.text
    return r.json()


def test_the_list_pages_through_a_run_and_counts_the_whole_of_it(client: TestClient, runs: Path) -> None:
    pages = [_get(client, f"/audit/findings/list.json?run_id=run-2&limit=1&offset={n}") for n in range(4)]
    assert [[f["id"] for f in p["findings"]] for p in pages] == [[4], [3], [5], []]  # most severe first
    assert {(p["total"], p["filtered_total"]) for p in pages} == {(3, 3)}
    assert pages[1]["filters"]["offset"] == 1
    assert pages[0]["packs"] == {"by_status": {"claimed": 1, "open": 1, "none": 1}, "open_total": 1,
                                 "open_ids": ["pack-handle"]}  # over every match, not over this page


def test_the_list_gives_the_same_numbers_as_the_full_answer(client: TestClient, runs: Path) -> None:
    query = "run_id=run-2&severity=HIGH,CRITICAL&change=new&repo=forge"
    short, full = (_get(client, f"/audit/findings{p}?{query}") for p in ("/list.json", ".json"))
    for key in ("matrix", "matrix_prev", "pack_matrix", "delta", "total", "filtered_total", "findings"):
        assert short[key] == full[key], key
    assert [f["id"] for f in short["findings"]] == [4]


def test_the_lists_trend_is_each_repos_total_after_each_run(client: TestClient, runs: Path) -> None:
    d = _get(client, "/audit/findings/list.json")
    assert d["run"]["run_id"] == "run-3"
    assert d["trend"] == {"forge": [2, 3, 1], "harbour": [0, 0, 1]}
    assert d["trend_all"] == [2, 3, 2]


def test_trends_end_at_the_run_asked_for(client: TestClient, runs: Path) -> None:
    d = _get(client, "/audit/findings/trends.json?run_id=run-2")
    assert [p["run_id"] for p in d["history"]] == ["run-1", "run-2"]
    assert d["pack_matrix"]["forge"]["by_status"] == {"claimed": 1, "open": 1, "none": 1}
    newest = _get(client, "/audit/findings/trends.json")
    assert newest["history"][-1]["new_repos"] == ["harbour"]
    for page in ("list", "trends"):
        assert client.get(f"/audit/findings/{page}.json?run_id=nope").status_code == 404


def test_trends_by_repo_lists_every_severity_including_zero(client: TestClient, runs: Path) -> None:
    """A repo with no CRITICAL rows still has the key as 0. Omitting it is not a zero."""
    d = _get(client, "/audit/findings/trends.json")
    assert d["history"]
    for point in d["history"]:
        for repo, counts in point["by_repo"].items():
            assert list(counts)[:len(ui_runs.SEVERITIES)] == list(ui_runs.SEVERITIES), (point["run_id"], repo)
    # run-1 stored HIGH and LOW for forge only; harbour is first counted on the last run, as one HIGH.
    assert d["history"][0]["by_repo"]["forge"] == {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 1, "INFO": 0}
    assert d["history"][-1]["by_repo"]["harbour"]["CRITICAL"] == 0
    assert d["history"][-1]["by_repo"]["harbour"]["HIGH"] == 1


def test_the_trend_counts_wontfix_apart_in_every_run(client: TestClient, runs: Path) -> None:
    """Decided today, it leaves the older runs as well: no column drops on the day of the decision."""
    assert [p["wontfix"] for p in _get(client, "/audit/findings/trends.json")["history"]] == [{}, {}, {}]
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note="false positive: one worker")
    rebuild_index(runs)
    d = _get(client, "/audit/findings/trends.json")
    assert [p["wontfix"] for p in d["history"]] == [{}, {"forge": {"CRITICAL": 1}}, {"forge": {"CRITICAL": 1}}]
    assert d["history"][-1]["by_repo"]["forge"]["CRITICAL"] == 1  # by_repo still counts every finding


def test_a_wontfix_finding_comes_with_its_reason(client: TestClient, runs: Path) -> None:
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note="False positive: one worker runs")
    _pack(runs, "pack-handle", "File handle left open after the early return", status="wontfix", note="wrong; see feedback")
    _pack(runs, "pack-unused", "Unused branch", status="wontfix")
    pack_feedback.record(runs, "pack-handle", category="cant_reproduce", message="The handle is closed by the caller.")
    pack_feedback.record(runs, "pack-claim", category="other", message="Not shown: the note says why.")
    rebuild_index(runs)
    d = _get(client, "/audit/findings/wontfix.json?run_id=run-2")
    assert [(r["id"], r["kind"], r["note"], r["feedback"]) for r in d["findings"]] == [
        (4, "false_positive", "False positive: one worker runs", ""),
        (3, "other", "wrong; see feedback", "The handle is closed by the caller."),
        (5, "none", "", ""),
    ]
    assert d["by_kind"] == {"false_positive": 1, "other": 1, "none": 1}
    assert client.get("/audit/findings/wontfix.json?run_id=nope").status_code == 404


def test_the_wontfix_table_lists_every_repo_the_trend_counts(client: TestClient, runs: Path, memdb) -> None:
    """A run of one repo leaves the others at their latest audit: their wontfix is off the chart, so it is listed."""
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note="false positive: one worker")
    rebuild_index(runs)
    with memdb() as s:
        _run(s, "run-4", 0, ["harbour"])
        _finding(s, 90, "run-4", "Only harbour was scanned", repo="harbour")
        s.commit()
    assert _get(client, "/audit/findings/trends.json")["history"][-1]["wontfix"] == {"forge": {"CRITICAL": 1}}
    d = _get(client, "/audit/findings/wontfix.json")
    assert d["run"]["run_id"] == "run-4"
    assert [(r["repo"], r["title"]) for r in d["findings"]] == [("forge", "Two workers claim one job")]


def test_the_trends_pack_work_covers_every_repo_its_last_point_counts(client: TestClient, runs: Path, memdb) -> None:
    """After a run of one repo the others count with their latest audit, so their resolved packs still come off."""
    _pack(runs, "pack-claim", "Two workers claim one job", status="resolved")
    rebuild_index(runs)
    with memdb() as s:
        _run(s, "run-4", 0, ("harbour",))
        _finding(s, 90, "run-4", "Only harbour was scanned", repo="harbour")
        s.commit()
    d = _get(client, "/audit/findings/trends.json")
    last = d["history"][-1]["by_repo"]
    assert {r: c["by_status"] for r, c in d["pack_matrix"].items()} == {"forge": {"resolved": 1}, "harbour": {"none": 1}}
    assert {r: sum(c["by_status"].values()) for r, c in d["pack_matrix"].items()} == {r: sum(c.values()) for r, c in last.items()}
    assert d["pack_matrix"]["forge"]["resolved_by_severity"] == {"CRITICAL": 1}


@pytest.mark.parametrize("note", ["see feedback", "False positive on dev; evidence in the feedback.",
                                  "see the pack's feedback"])
def test_a_note_that_points_at_the_feedback_comes_with_it(client: TestClient, runs: Path, note: str) -> None:
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note=note)
    pack_feedback.record(runs, "pack-claim", category="false_positive", message="Only one worker ever runs.")
    rebuild_index(runs)
    [row] = _get(client, "/audit/findings/wontfix.json")["findings"]
    assert (row["feedback"], row["kind"]) == ("Only one worker ever runs.", "false_positive")


@pytest.mark.parametrize(("category", "kind"), [("", "bulk"), ("already_fixed", "fixed"),
                                                ("false_positive", "false_positive")])
def test_the_kind_follows_the_packs_own_feedback(client: TestClient, runs: Path, category: str, kind: str) -> None:
    """Its category says what a note like "see feedback" doesn't, and a pack that has it wasn't closed unread."""
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note="see feedback")
    for n in range(BULK_WONTFIX_MAX):
        _pack(runs, f"pack-other-{n}", f"Another finding {n}", status="wontfix", note="see feedback")
    if category:
        pack_feedback.record(runs, "pack-claim", category=category, message="Read the worker: only one runs.")
    rebuild_index(runs)
    assert _get(client, "/audit/findings/wontfix.json")["by_kind"] == {kind: 1}


@pytest.mark.parametrize(("note", "kind"), [
    ("manual override: false_positive, checked by hand", "false_positive"),
    ("Finding is wrong: or binds tighter", "false_positive"), ("Already fixed on dev", "fixed"),
    ("fixed by 89df0aa", "fixed"), ("The fixed list is a constant", "other"), ("", "none"),
])
def test_the_kind_is_read_from_how_the_note_opens(note: str, kind: str) -> None:
    assert ui_findings.why_kind(note, NOW.isoformat(), None, {}) == kind


def test_a_note_that_closed_many_packs_at_once_is_a_bulk_close(client: TestClient, runs: Path) -> None:
    """Whatever the note says: nobody checked this finding on its own."""
    note = "false positive: closed with the rest"
    _pack(runs, "pack-claim", "Two workers claim one job", status="wontfix", note=note)
    for n in range(BULK_WONTFIX_MAX - 1):
        _pack(runs, f"pack-other-{n}", f"Another finding {n}", status="wontfix", note=note)
    rebuild_index(runs)
    assert _get(client, "/audit/findings/wontfix.json")["by_kind"] == {"false_positive": 1}
    _pack(runs, "pack-one-more", "One more finding", status="wontfix", note=note)
    rebuild_index(runs)
    assert _get(client, "/audit/findings/wontfix.json")["by_kind"] == {"bulk": 1}


def test_before_the_first_run_the_pages_get_an_empty_answer(client: TestClient, memdb) -> None:
    d = _get(client, "/audit/findings/list.json")
    assert d["run"] is None and d["findings"] == [] and d["packs"]["open_ids"] == []
    assert _get(client, "/audit/findings/trends.json") == {"run": None, "history": [], "pack_matrix": {}}
    assert _get(client, "/audit/findings/wontfix.json") == {"run": None, "findings": [], "by_kind": {}}


def test_a_finding_knows_its_wording_in_the_run_before_and_that_it_is_gone(client: TestClient, runs: Path) -> None:
    d = _get(client, "/audit/findings/3/detail.json")
    assert d["previous"]["run_id"] == "run-1"
    assert (d["previous"]["finding"]["id"], d["previous"]["finding"]["reworded"]) == (1, True)
    assert d["newest"]["run_id"] == "run-3" and d["newest"]["finding"] is None
    assert [f["id"] for f in d["same_file"]] == [4, 5] and d["same_file_total"] == 2

    kept = _get(client, "/audit/findings/4/detail.json")
    assert kept["previous"]["finding"] is None  # new in run-2
    assert (kept["newest"]["finding"]["id"], kept["newest"]["finding"]["line"]) == (6, 41)
    assert _get(client, "/audit/findings/6/detail.json")["newest"] is None  # already in the newest run
    assert _get(client, "/audit/findings/1/detail.json")["previous"] is None
    assert _get(client, "/audit/findings/7/detail.json")["previous"] is None  # run-2 didn't scan harbour


def test_runs_that_skipped_the_repo_never_hide_the_ones_that_scanned_it(client: TestClient, runs: Path, memdb) -> None:
    skipped = ui_runs.BASELINE_LOOKBACK + 1
    with memdb() as s:
        for n in range(skipped):
            _run(s, f"between-{n}", 47 - n / 100, ("harbour",))
            _run(s, f"after-{n}", 23 - n / 100, ("harbour",))
    assert _get(client, "/audit/findings/6/detail.json")["previous"]["run_id"] == "run-2"
    assert _get(client, "/audit/findings/3/detail.json")["newest"]["run_id"] == "run-3"


def test_a_run_that_didnt_review_the_file_says_so(client: TestClient, runs: Path, memdb) -> None:
    assert _get(client, "/audit/findings/3/detail.json")["newest"]["unreviewed"] is False
    with memdb() as s:
        for run_id in ("run-1", "run-3"):
            run = s.execute(select(AuditRun).where(AuditRun.run_id == run_id)).scalar_one()
            run.metadata_json = {**run.metadata_json, "extra": {"unreviewed_files": {"forge": ["src/queue.py"]}}}
    d = _get(client, "/audit/findings/3/detail.json")
    assert d["newest"]["finding"] is None and d["newest"]["unreviewed"] is True  # missing, not known to be gone
    d = _get(client, "/audit/findings/4/detail.json")
    assert d["previous"]["finding"] is None and d["previous"]["unreviewed"] is True  # not known to be new


def test_a_finding_shows_its_packs_text_as_safe_html_and_its_prs(client: TestClient, runs: Path) -> None:
    (runs / "trust_prs.json").write_text(json.dumps({"prs": [
        {"repo": "forge", "number": 8, "title": "Close it", "url": "https://example.test/forge/pull/8",
         "merged_at": "2026-01-02T00:00:00Z", "pack_ids": ["pack-handle"]},
        {"repo": "forge", "number": 9, "title": "Other", "url": "", "merged_at": "", "pack_ids": ["pack-claim"]}]}))
    pack = _get(client, "/audit/findings/3/detail.json")["pack"]
    assert (pack["id"], pack["status"]) == ("pack-handle", "open")
    assert "<strong>file</strong>" in pack["description_html"] and "<script" not in pack["description_html"]
    assert "<code>with</code>" in pack["recommendation_html"]
    assert pack["draft_pr_url"].endswith("/pull/7") and [p["number"] for p in pack["merged_prs"]] == [8]
    assert _get(client, "/audit/findings/5/detail.json")["pack"] is None


def test_an_unknown_finding_is_404_and_a_word_is_never_an_id(client: TestClient, runs: Path) -> None:
    assert client.get("/audit/findings/999/detail.json").status_code == 404
    assert client.get("/audit/findings/trends/detail.json").status_code == 422
    assert client.get(f"/audit/findings/{2**80}/detail.json").status_code == 422  # more than the id column holds


def test_wiki_pages_about_a_file_are_those_that_cite_it_else_the_first(tmp_path: Path) -> None:
    assert ui_wiki.pages_about(tmp_path, "forge", "src/queue.py") == []
    d = tmp_path / "wiki" / "forge"
    d.mkdir(parents=True)
    (d / "INDEX.json").write_text(json.dumps({"pages": [
        {"slug": "overview", "title": "Overview"},
        {"slug": "queue", "title": "Queue", "cited_files": {"src/queue.py": "abc"}}]}))
    assert ui_wiki.pages_about(tmp_path, "forge", "src/queue.py") == [{"slug": "queue", "title": "Queue", "cites": True}]
    assert ui_wiki.pages_about(tmp_path, "forge", "src/other.py") == [
        {"slug": "overview", "title": "Overview", "cites": False}]
    assert ui_wiki.pages_about(tmp_path, "..", "src/queue.py") == []


def test_a_runs_new_and_fixed_findings_carry_the_id_their_page_has(client: TestClient, runs: Path) -> None:
    delta = _get(client, "/audit/runs/run-2/summary.json")["findings"]["delta"]
    assert [f["id"] for f in delta["new_findings"]] == [4, 5] and [f["id"] for f in delta["fixed_findings"]] == [2]
