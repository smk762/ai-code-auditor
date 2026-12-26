from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui_runs
from auditor.db import AuditRun, FindingRecord, RepoRun

NOW = datetime.now(timezone.utc)


def _run(s, run_id, pipeline="repo-audit", status="success", hours_ago=0.0, repos=("x",), **meta):
    s.add(AuditRun(run_id=run_id, pipeline=pipeline, status=status,
                   started_at=NOW - timedelta(hours=hours_ago),
                   finished_at=NOW - timedelta(hours=hours_ago) + timedelta(minutes=5),
                   metadata_json={"scanned_repos": list(repos), **meta}))


def _finding(s, run_id, title, repo="x", sev="HIGH", line=1, file="a.py", ftype="bug", source="llm"):
    s.add(FindingRecord(run_id=run_id, repo=repo, file_path=file, line=line, finding_type=ftype,
                        severity=sev, title=title, source=source, created_at=NOW))


@pytest.fixture
def history(memdb):
    """Nightly single-repo audits alternating between repos x and y, plus noise."""
    with memdb() as s:
        _run(s, "x-1", hours_ago=48, repos=("x",))
        _finding(s, "x-1", "kept", line=10)
        _finding(s, "x-1", "gone", sev="CRITICAL")
        _run(s, "y-1", hours_ago=24, repos=("y",))
        _finding(s, "y-1", "y thing", repo="y")
        _run(s, "x-failed", status="failed", hours_ago=12, repos=("x",))
        _run(s, "x-2", status="completed", hours_ago=1, repos=("x",))
        _finding(s, "x-2", "kept", line=14)  # same finding, line shifted
        _finding(s, "x-2", "fresh", sev="LOW")
        _finding(s, "x-2", "fresh too", sev="HIGH", file="b.py", source="bandit")
        _run(s, "eco-1", pipeline="ecosystem-audit", hours_ago=2, repos=("x", "y"))
        s.add(RepoRun(run_id="x-2", repo_name="x", status="completed", attempts=2, error_message="",
                      updated_at=NOW))
    return memdb


# ── runs list ────────────────────────────────────────────────────────────────

def test_runs_data_lists_all_pipelines_with_facets(history) -> None:
    d = ui_runs.runs_data()
    assert [r["run_id"] for r in d["runs"]] == ["x-2", "eco-1", "x-failed", "y-1", "x-1"]
    assert d["pipelines"] == {"ecosystem-audit": 1, "repo-audit": 4}
    assert d["statuses"] == {"completed": 1, "failed": 1, "success": 3}
    assert {r["run_id"]: r["findings_stored"] for r in d["runs"]}["x-2"] == 3
    assert d["runs"][0]["pipeline"] == "repo-audit"


def test_runs_data_filters(history) -> None:
    assert [r["run_id"] for r in ui_runs.runs_data(pipeline="ecosystem-audit")["runs"]] == ["eco-1"]
    assert {r["run_id"] for r in ui_runs.runs_data(status="failed,completed")["runs"]} == {"x-2", "x-failed"}
    assert len(ui_runs.runs_data(limit=2)["runs"]) == 2


# ── run summary ──────────────────────────────────────────────────────────────

def test_run_summary_compares_with_last_finished_run_of_same_repos(history, tmp_path) -> None:
    d = ui_runs.run_summary("x-2", tmp_path)
    # baseline skips y-1 (other repo) and x-failed (not finished-ok)
    assert d["previous"]["run_id"] == "x-1"
    f = d["findings"]
    assert f["stored"] == 3
    assert f["by_severity"]["HIGH"] == 2 and f["by_severity"]["LOW"] == 1
    assert f["delta"]["new"] == 2 and f["delta"]["fixed"] == 1
    assert [x["title"] for x in f["delta"]["new_findings"]] == ["fresh too", "fresh"]  # most severe first
    assert [x["title"] for x in f["delta"]["fixed_findings"]] == ["gone"]
    assert f["delta"]["by_severity"] == {"CRITICAL": -1, "HIGH": 1, "MEDIUM": 0, "LOW": 1, "INFO": 0}
    assert f["by_repo"] == {"x": {"HIGH": 2, "LOW": 1}}
    assert d["repos"] == [{"repo_name": "x", "status": "completed", "attempts": 2, "error_message": "",
                           "updated_at": d["repos"][0]["updated_at"]}]
    assert d["combined_report_url"] == "/audit/reports/x-2"


def test_run_summary_without_baseline_or_unknown(history, tmp_path) -> None:
    d = ui_runs.run_summary("x-1", tmp_path)
    assert d["previous"] is None and d["findings"]["delta"] is None
    assert ui_runs.run_summary("nope", tmp_path) is None
    assert ui_runs.run_summary("x-failed", tmp_path)["combined_report_url"] is None


def test_run_summary_flags_reports_from_other_runs(history, tmp_path) -> None:
    mine, other = tmp_path / "nightly_repo_report.md", tmp_path / "security_report.md"
    mine.write_text("# r")
    other.write_text("# s")
    in_window = (NOW - timedelta(hours=1) + timedelta(minutes=2)).timestamp()
    os.utime(mine, (in_window, in_window))
    os.utime(other, (NOW.timestamp(), NOW.timestamp()))  # written after x-2 finished (+ slack)
    (tmp_path / "ecosystem_report.md").write_text("# not a repo-audit report")
    reports = {r["name"]: r for r in ui_runs.run_summary("x-2", tmp_path)["reports"]}
    assert set(reports) == {"nightly_repo_report.md", "security_report.md"}
    assert reports["nightly_repo_report.md"]["from_this_run"] is True
    assert reports["security_report.md"]["from_this_run"] is False
    assert reports["nightly_repo_report.md"]["url"] == "/ui/reports/nightly_repo_report.md"


# ── findings ─────────────────────────────────────────────────────────────────

def test_findings_default_run_is_newest_finished_run_with_findings(history) -> None:
    d = ui_runs.findings_data()
    assert d["run"]["run_id"] == "x-2"  # eco-1 is newer-ish but stores no findings
    assert d["total"] == 3 and d["filtered_total"] == 3
    assert d["matrix"] == {"x": {"CRITICAL": 0, "HIGH": 2, "MEDIUM": 0, "LOW": 1, "INFO": 0}}
    assert d["facets"] == {"repos": ["x"], "sources": ["bandit", "llm"], "types": ["bug"]}
    assert d["delta"] == {"new": 2, "fixed": 1, "not_reviewed": 0, "reworded": 0, "first_scan_repos": [], "first_scan_new": 0}
    assert {f["title"]: f["is_new"] for f in d["findings"]} == {"kept": False, "fresh": True, "fresh too": True}


def test_a_finding_in_a_file_the_run_did_not_review_is_not_fixed(memdb, tmp_path) -> None:
    """#985: over budget or cache-only, the run says nothing about that file, so its findings aren't known to be gone."""
    with memdb() as s:
        _run(s, "r-1", hours_ago=10)
        _finding(s, "r-1", "gone", file="/m/x/a.py")
        _finding(s, "r-1", "unknown", file="/m/x/b.py")
        _run(s, "r-2", hours_ago=1, extra={"unreviewed_files": {"x": ["b.py"]}})
        _finding(s, "r-2", "fresh", file="/m/x/c.py")
        s.commit()
    delta = ui_runs.run_summary("r-2", tmp_path)["findings"]["delta"]
    assert (delta["fixed"], delta["not_reviewed"]) == (1, 1)
    assert [f["title"] for f in delta["fixed_findings"]] == ["gone"]
    d = ui_runs.findings_data("r-2", change="fixed")
    assert [f["title"] for f in d["findings"]] == ["gone"]
    assert (d["delta"]["fixed"], d["delta"]["not_reviewed"]) == (1, 1)


def test_findings_filters_and_change(history) -> None:
    def titles(**kw):
        return [f["title"] for f in ui_runs.findings_data("x-2", **kw)["findings"]]

    assert titles(severity="low,critical") == ["fresh"]
    assert titles(source="bandit") == ["fresh too"]
    assert titles(q="B.PY") == ["fresh too"]
    assert titles(change="new") == ["fresh too", "fresh"]
    assert titles(change="fixed") == ["gone"]
    assert titles(repo="y") == []
    d = ui_runs.findings_data("x-2", limit=1)
    assert d["filtered_total"] == 3 and len(d["findings"]) == 1



def test_findings_matrix_prev_counts_baseline_for_scanned_repos(history) -> None:
    d = ui_runs.findings_data("x-2")
    assert d["matrix_prev"] == {"x": {"HIGH": 1, "CRITICAL": 1}}  # y-1's finding is not in scope
    assert ui_runs.findings_data("x-1")["matrix_prev"] is None  # no baseline


def test_findings_history_carries_each_repo_forward(history) -> None:
    h = ui_runs.findings_data("x-2")["history"]
    assert [p["run_id"] for p in h] == ["x-1", "y-1", "x-2"]  # failed and finding-less runs skipped
    assert h[0]["by_repo"] == {"x": {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}}
    assert h[1]["by_repo"] == {"x": {"CRITICAL": 1, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0},
                               "y": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}}  # x carried
    assert h[2]["by_repo"] == {"x": {"CRITICAL": 0, "HIGH": 2, "MEDIUM": 0, "LOW": 1, "INFO": 0},
                               "y": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}}
    assert h[2]["scanned_repos"] == ["x"]
    assert [p["new_repos"] for p in h] == [[], ["y"], []]  # y joins the chart at y-1
    # history stops at the run being viewed
    assert [p["run_id"] for p in ui_runs.findings_data("y-1")["history"]] == ["x-1", "y-1"]


def test_findings_history_drops_a_scanned_repo_with_no_findings(memdb) -> None:
    with memdb() as s:
        _run(s, "r-1", hours_ago=10, repos=("x", "y"))
        _finding(s, "r-1", "a")
        _finding(s, "r-1", "b", repo="y")
        _run(s, "r-2", hours_ago=1, repos=("x", "y"))
        _finding(s, "r-2", "a")
    h = ui_runs.findings_data("r-2")["history"]
    assert h[-1]["by_repo"] == {"x": {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 0, "LOW": 0, "INFO": 0}}

def test_findings_delta_names_repos_the_baseline_never_scanned(memdb) -> None:
    with memdb() as s:
        _run(s, "r-1", hours_ago=10, repos=("x",))
        _finding(s, "r-1", "a")
        _run(s, "r-2", hours_ago=1, repos=("x", "z"))
        _finding(s, "r-2", "a")
        _finding(s, "r-2", "b")
        _finding(s, "r-2", "c", repo="z")
        _finding(s, "r-2", "d", repo="z")
    d = ui_runs.findings_data("r-2")
    assert d["delta"]["new"] == 3  # "b" in x, and both of z's
    assert (d["delta"]["first_scan_repos"], d["delta"]["first_scan_new"]) == (["z"], 2)
    assert d["history"][-1]["new_repos"] == ["z"]


def test_baseline_skips_runs_with_a_different_or_missing_scope(memdb) -> None:
    with memdb() as s:
        _run(s, "x-1", hours_ago=10, repos=("x",))
        _run(s, "unscoped", hours_ago=5, repos=())
        _run(s, "x-2", hours_ago=1, repos=("x",))
        _run(s, "unscoped-2", hours_ago=0.5, repos=())
    with memdb() as s:
        def base(run_id):
            b = ui_runs._baseline(s, s.query(AuditRun).filter_by(run_id=run_id).one())
            return b.run_id if b else None
        assert base("x-2") == "x-1"  # the unscoped run in between is not x's baseline
        assert base("unscoped-2") == "unscoped"  # only another unscoped run matches an unscoped one


def test_findings_matrix_lists_a_scanned_repo_with_no_findings(memdb) -> None:
    with memdb() as s:
        _run(s, "r-1", hours_ago=1, repos=("x", "y"))
        _finding(s, "r-1", "a")
    d = ui_runs.findings_data("r-1")
    assert list(d["matrix"]) == ["x", "y"] and sum(d["matrix"]["y"].values()) == 0
    assert d["facets"]["repos"] == ["x", "y"]


def test_findings_unknown_run_and_empty_db(history, memdb) -> None:
    assert ui_runs.findings_data("nope") is None
    assert ui_runs.findings_data("y-1", change="new")["findings"] == []  # no baseline → nothing "new"


def _pack_index(out: Path, entries: list[dict]) -> Path:
    import json

    (out / "agent_packs").mkdir(parents=True, exist_ok=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": entries}))
    return out


def _pk(id_, title, status="open", file="a.py", repo="x", kind="nightly", layer="specialist"):
    return {"id": id_, "title": title, "status": status, "file_path": file, "repo": repo,
            "kind": kind, "layer": layer}


def test_findings_link_packs_and_hand_off_open_ones(history, tmp_path) -> None:
    out = _pack_index(tmp_path, [
        _pk("pack-kept-nightly", "kept"),
        _pk("pack-kept-diff", "kept", status="claimed", kind="diff_audit"),  # furthest along wins
        _pk("pack-fresh", "fresh"),
        _pk("pack-other-file", "fresh too", file="a.py"),  # wrong file: no link
        _pk("pack-world-x", "fresh too", file="b.py", layer="world_model"),  # never linked
    ])
    d = ui_runs.findings_data("x-2", output_dir=out)
    packs = {f["title"]: f["pack"] for f in d["findings"]}
    assert packs["kept"] == {"id": "pack-kept-diff", "status": "claimed", "kind": "diff_audit"}
    assert packs["fresh"]["id"] == "pack-fresh" and packs["fresh too"] is None
    assert d["packs"]["by_status"] == {"claimed": 1, "open": 1, "none": 1}
    assert d["packs"]["open_total"] == 1
    assert d["packs"]["open"] == [{"id": "pack-fresh", "repo": "x", "severity": "LOW", "type": "bug",
                                   "path": "a.py", "line": 1, "title": "fresh"}]

    def titles(**kw):
        return [f["title"] for f in ui_runs.findings_data("x-2", output_dir=out, **kw)["findings"]]

    assert titles(pack_status="open,claimed") == ["kept", "fresh"]
    assert titles(pack_status="none") == ["fresh too"]
    assert "pack" not in ui_runs.findings_data("x-2")["findings"][0]  # no output_dir: no lookup



def test_findings_pack_matrix_counts_pack_work_over_the_whole_run(history, tmp_path) -> None:
    out = _pack_index(tmp_path, [_pk("pack-kept", "kept", status="resolved"), _pk("pack-fresh", "fresh")])
    d = ui_runs.findings_data("x-2", output_dir=out, severity="low")  # filters don't narrow it
    assert d["pack_matrix"] == {"x": {"by_status": {"resolved": 1, "open": 1, "none": 1},
                                      "resolved_by_severity": {"HIGH": 1}, "open_by_severity": {"LOW": 1}}}
    assert ui_runs.findings_data("x-2")["pack_matrix"] is None

def test_findings_show_a_closed_duplicate_as_its_keeper(history, tmp_path) -> None:
    dup = {**_pk("pack-dup", "fresh", status="wontfix"), "duplicate_of": "pack-keeper"}
    out = _pack_index(tmp_path, [dup, _pk("pack-keeper", "fresh, reworded", status="claimed")])
    packs = {f["title"]: f["pack"] for f in ui_runs.findings_data("x-2", output_dir=out)["findings"]}
    assert packs["fresh"] == {"id": "pack-keeper", "status": "claimed", "kind": "nightly"}


def test_findings_follow_a_duplicate_chain_to_the_live_keeper(history, tmp_path) -> None:
    a = {**_pk("pack-a", "fresh", status="wontfix"), "duplicate_of": "pack-b"}
    b = {**_pk("pack-b", "fresh, reworded", status="wontfix"), "duplicate_of": "pack-c"}
    out = _pack_index(tmp_path, [a, b, _pk("pack-c", "fresh, again", status="claimed")])
    packs = {f["title"]: f["pack"] for f in ui_runs.findings_data("x-2", output_dir=out)["findings"]}
    assert packs["fresh"] == {"id": "pack-c", "status": "claimed", "kind": "nightly"}
    # a cycle stops instead of looping forever
    a2 = {**a, "duplicate_of": "pack-b"}
    b2 = {**b, "duplicate_of": "pack-a"}
    out = _pack_index(tmp_path, [a2, b2])
    assert ui_runs._pack_lookup(out)[("x", "a.py", "fresh")]["id"] in {"pack-a", "pack-b"}


def test_findings_without_pack_index(history, tmp_path) -> None:
    d = ui_runs.findings_data("x-2", output_dir=tmp_path)
    assert all(f["pack"] is None for f in d["findings"])
    assert d["packs"] == {"by_status": {"none": 3}, "open_total": 0, "open": []}


def test_findings_empty_db(memdb) -> None:
    d = ui_runs.findings_data()
    assert d["run"] is None and d["findings"] == [] and d["history"] == []


def test_findings_empty_db_has_the_full_response_shape(history, memdb) -> None:
    full = ui_runs.findings_data("x-2", repo="x", output_dir="")
    with memdb() as s:  # wipe: no finished runs left
        s.query(FindingRecord).delete()
        s.query(AuditRun).delete()
    empty = ui_runs.findings_data(repo="x")
    assert set(empty) == set(full)
    assert empty["packs"] is None and empty["filters"] == full["filters"]


def test_pack_lookup_ignores_id_less_entries(history, tmp_path) -> None:
    import json

    out = _pack_index(tmp_path, [{"title": "legacy", "repo": "x", "file_path": "z.py"},
                                 _pk("pack-fresh", "fresh")])
    packs = {f["title"]: f["pack"] for f in ui_runs.findings_data("x-2", output_dir=out)["findings"]}
    assert packs["fresh"] == {"id": "pack-fresh", "status": "open", "kind": "nightly"}
    # malformed index shapes degrade to "no pack links", never an error
    idx = out / "agent_packs" / "INDEX.json"
    for bad in ([1, 2], {"packs": ["junk", None, _pk("pack-fresh", "fresh")]}, {"packs": "x"}):
        idx.write_text(json.dumps(bad))
        assert isinstance(ui_runs._pack_lookup(out), dict)
    assert ui_runs._pack_lookup(out) == {}


def _f(title, line=1, file="/srv/mirrors/x/app.py", ftype="bug", repo="x"):
    return {"repo": repo, "file_path": file, "path": file, "line": line, "type": ftype,
            "severity": "HIGH", "title": title, "source": "llm"}


def test_delta_pairs_reworded_findings_in_same_file_and_type() -> None:
    prev = [
        _f("Minor-exposed image block on /image is bypassed by omitting scan_id", line=380),
        _f("--output is silently ignored for directory captioning", line=10),
        _f("Move mode can write through a stale symlink", line=4),
        _f("Unrestricted URL fetch with redirect following enables SSRF", ftype="security"),
    ]
    cur = [
        _f("/image serves minor-exposed originals when scan_id is omitted", line=381),  # near + 0.2+
        _f("--output silently ignored in directory mode", line=32),  # far, but 0.3+
        _f("Symlink export deletes the source file", line=6),  # near, unrelated words
        _f("Unrestricted URL fetch with redirect following enables SSRF", ftype="bug"),  # other type
    ]
    d = ui_runs._delta(cur, prev, set())
    assert d["reworded"] == 2
    assert [f["title"] for f in d["new"]] == ["Symlink export deletes the source file",
                                              "Unrestricted URL fetch with redirect following enables SSRF"]
    assert [f["title"] for f in d["fixed"]] == ["Move mode can write through a stale symlink",
                                                "Unrestricted URL fetch with redirect following enables SSRF"]


def test_delta_pairs_each_finding_once_best_match_first() -> None:
    prev = [_f("token sent to caller controlled host")]
    cur = [_f("token sent to caller controlled host header"), _f("token sent to caller controlled host")]
    d = ui_runs._delta(cur, prev, set())
    assert d["reworded"] == 0  # the exact-title match wins; the other stays new
    assert [f["title"] for f in d["new"]] == ["token sent to caller controlled host header"]


def test_display_path_is_repo_relative() -> None:
    assert ui_runs._display_path("argus-curator", "/home/u/mirrors/argus-curator/src/app.py") == "src/app.py"
    assert ui_runs._display_path("x", "relative/app.py") == "relative/app.py"


# ── routes ───────────────────────────────────────────────────────────────────


def test_json_endpoints(client: TestClient, history) -> None:
    assert client.get("/audit/runs.json?pipeline=repo-audit").json()["filters"]["pipeline"] == "repo-audit"
    s = client.get("/audit/runs/x-2/summary.json")
    assert s.status_code == 200 and s.json()["previous"]["run_id"] == "x-1"
    assert client.get("/audit/runs/nope/summary.json").status_code == 404
    f = client.get("/audit/findings.json?run_id=x-2&change=new")
    assert f.status_code == 200 and f.json()["filtered_total"] == 2
    assert client.get("/audit/findings.json?run_id=nope").status_code == 404
    assert client.get("/audit/findings.json?change=bogus").status_code == 422


def test_a_report_is_rendered_and_other_paths_are_refused(
        client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.ui import report_view

    out = tmp_path / "out"  # the decoy sits beside it, inside this test's own tmp_path
    out.mkdir()
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    (out / "security_report.md").write_text("# Security\n\n<script>x</script>\n\n| a |\n|:-:|\n| 1 |\n")
    (tmp_path / "secret.md").write_text("# nope")
    (out / "sub").mkdir()
    (out / "sub" / "nested.md").write_text("# nope")
    # The guard itself: the router never hands it a "/" name, so call it with one directly.
    for name in ("../secret.md", "sub/nested.md", str(tmp_path / "secret.md"), "sub/../security_report.md"):
        assert report_view(name, out) is None, name
    (out / "linked.md").symlink_to(tmp_path / "secret.md")  # listed as a report, but its content is outside
    assert report_view("linked.md", out) is None
    d = client.get("/audit/reports/security_report.md/view.json").json()
    assert d["name"] == "security_report.md" and "&lt;script&gt;" in d["html"] and "<script" not in d["html"]
    assert '<h1 id="security">Security</h1>' in d["html"] and '<td class="align-center">1</td>' in d["html"]
    for name in ("missing.md", "..%2Fsecret.md", "sub%2Fnested.md"):
        r = client.get(f"/audit/reports/{name}/view.json")
        assert r.status_code == 404 and "nope" not in r.text, name


def test_combined_report_accepts_pipeline_success_status(client: TestClient, tmp_path: Path) -> None:
    """Timer/CLI runs end as "success"; the endpoint used to accept only "completed"."""
    from auditor.db import db_session

    with db_session() as s:
        s.add(AuditRun(run_id="cli-run", pipeline="ecosystem-audit", status="success",
                       started_at=NOW, finished_at=NOW, metadata_json={}))
    (tmp_path / "run_cli-run.json").write_text("{}")
    (tmp_path / "ecosystem_report.md").write_text("# Eco")
    r = client.get("/audit/reports/cli-run")
    assert r.status_code == 200 and "# Eco" in r.text


def test_bombadil_findings_are_excluded_from_run_delta(memdb, tmp_path: Path) -> None:
    """#1036: a scan run landing between Bombadil ingests must not show Bombadil findings as fixed (or new)."""
    with memdb() as s:
        s.add_all([
            AuditRun(run_id="scan-1", pipeline="repo-audit", status="success",
                     started_at=NOW - timedelta(hours=2), finished_at=NOW - timedelta(hours=2),
                     metadata_json={"scanned_repos": ["argus-studio"]}),
            AuditRun(run_id="scan-2", pipeline="repo-audit", status="success",
                     started_at=NOW - timedelta(hours=1), finished_at=NOW - timedelta(hours=1),
                     metadata_json={"scanned_repos": ["argus-studio"]}),
            FindingRecord(run_id="scan-1", repo="argus-studio", file_path="src/app.py", line=10,
                          finding_type="bug", severity="MEDIUM", title="real scan finding",
                          source="llm", created_at=NOW - timedelta(hours=2)),
            FindingRecord(run_id="scan-1", repo="argus-studio", file_path="bombadil/spec.ts", line=5,
                          finding_type="ui_property", severity="HIGH", title="noUncaughtExceptions",
                          source="bombadil", created_at=NOW - timedelta(hours=2)),
            FindingRecord(run_id="scan-2", repo="argus-studio", file_path="src/app.py", line=10,
                          finding_type="bug", severity="MEDIUM", title="real scan finding",
                          source="llm", created_at=NOW - timedelta(hours=1)),
        ])

    # Before the next Bombadil ingest attaches to scan-2, scan-2 must not report the Bombadil finding as fixed.
    summary = ui_runs.run_summary("scan-2", tmp_path)
    assert summary is not None
    delta = summary["findings"]["delta"]
    assert delta["fixed"] == 0 and delta["new"] == 0 and delta["fixed_findings"] == []
    assert delta["by_severity"]["HIGH"] == 0 and delta["by_severity"]["MEDIUM"] == 0

    fixed_view = ui_runs.findings_data("scan-2", change="fixed")
    assert fixed_view is not None
    assert fixed_view["delta"]["fixed"] == 0 and fixed_view["findings"] == []

    # After Bombadil attaches a violation to scan-2, it stays visible on /ui/findings without showing as delta-new.
    with memdb() as s:
        s.add(FindingRecord(run_id="scan-2", repo="argus-studio", file_path="bombadil/spec.ts", line=8,
                            finding_type="ui_property", severity="HIGH", title="noHttp500",
                            source="bombadil", created_at=NOW))

    all_view = ui_runs.findings_data("scan-2")
    assert all_view is not None
    bombadil_rows = [f for f in all_view["findings"] if f["source"] == "bombadil"]
    assert len(bombadil_rows) == 1 and bombadil_rows[0]["is_new"] is False
    assert all_view["delta"]["new"] == 0 and all_view["delta"]["fixed"] == 0

    summary_after = ui_runs.run_summary("scan-2", tmp_path)
    assert summary_after is not None
    assert summary_after["findings"]["stored"] == 2
    assert summary_after["findings"]["delta"]["new"] == 0
    assert summary_after["findings"]["delta"]["by_severity"]["HIGH"] == 0


def test_run_summary_never_lists_a_report_outside_the_output_dir(history, tmp_path, monkeypatch) -> None:
    # pack-ai-code-auditor-90830200e9
    secret = tmp_path.parent / f"{tmp_path.name}-secret.md"
    secret.write_text("leaked\n")
    monkeypatch.setitem(ui_runs.REPORTS_BY_PIPELINE, "repo-audit", [f"../{secret.name}"])
    reports = ui_runs.run_summary("x-2", tmp_path)["reports"]
    assert reports == []
