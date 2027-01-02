from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from auditor import ui_arch, ui_night


# ── night summary ────────────────────────────────────────────────────────────

def _mission(d: Path, task_id: str, mission: str, status: str, summary: str = "", reason: str = "", findings=()):
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{task_id}.json").write_text(json.dumps({
        "task": {"id": task_id, "mission": mission, "title": f"{mission} on x"},
        "result": {"task_id": task_id, "status": status, "summary": summary, "escalate_reason": reason,
                   "findings": list(findings), "patch_notes": ""}}))


@pytest.fixture
def nights(tmp_path: Path) -> Path:
    c = tmp_path / "conductor"
    old, new = c / "rest-20261112T163016-f89040", c / "rest-20261113T163007-ab44e6"
    for repo in ("argus-ci", "argus-cull"):
        _mission(old, f"{repo}-bughunt-001", "bughunt", "FAILED", "ANTHROPIC_API_KEY required", "ANTHROPIC_API_KEY required")
    _mission(new, "argus-ci-bughunt-001", "bughunt", "PARTIAL",
             findings=[{"id": "F1", "title": "race in poller", "severity": "HIGH", "recommendation": "lock it"}])
    _mission(new, "argus-curator-bughunt-001", "bughunt", "PARTIAL",
             "No findings reported. The repository at /mirrors/argus-curator was not available")
    _mission(new, "argus-cull-invariants-001", "invariants", "COMPLETED")
    (c / "not-a-session").mkdir()
    m = tmp_path / "mithrandir"
    (m / "archive").mkdir(parents=True)
    rec = {"run_id": "rest-20261113T163007-ab44e6", "summary_one_liner": "Rest completed: 24 confirmed",
           "ended_reason": "completed", "window": {"start": "00:30", "end": "06:00", "timezone": "Australia/Perth"},
           "findings": {"confirmed": 24, "dismissed": 4, "manual_review": 2, "top": []},
           "draft_prs": [], "decisions_needed": [{"id": "pr-argus-ci-invariants-001", "repo": "argus-ci",
                                                  "summary": "Draft PR failed: Resource not accessible by personal access token\n"}],
           "worker_stats": {"tasks": 3, "completed": 0, "failed": 0}, "cost_usd_est": 0.0}
    (m / "LATEST.json").write_text(json.dumps(rec))
    (m / "archive" / "2026-11-12T16-31.json").write_text(json.dumps({"run_id": "rest-20261112T163016-f89040",
                                                                       "summary_one_liner": "Rest completed: 0 confirmed"}))
    return tmp_path


def test_night_takes_outcomes_from_mission_files(nights: Path) -> None:
    from auditor.spend_ledger import get_ledger

    led = get_ledger()
    led.record("conductor", "claude-opus-5-5", 100_000, 10_000, note="bughunt:argus-ci")
    # rows are timestamped now; move them into the newest session's window
    start = datetime(2026, 11, 13, 16, 30, 7, tzinfo=timezone.utc).timestamp()
    with led._lock:
        led._conn.execute("UPDATE spend SET ts = ?", (start + 600,))
        led._conn.commit()

    d = ui_night.night_data(nights)
    s = d["session"]
    assert s["run_id"] == "rest-20261113T163007-ab44e6"  # newest by default
    assert s["missions_total"] == 3
    assert s["mission_counts"] == {"COMPLETED": 1, "PARTIAL": 2, "FAILED": 0, "ESCALATED": 0}
    assert {m["repo"] for m in s["missions"]} == {"argus-ci", "argus-curator", "argus-cull"}
    assert s["findings_reported"] == 1 and s["confirmed"] == 24
    assert s["headline"] == "Rest completed: 24 confirmed"
    assert s["spend"]["calls"] == 1 and s["spend"]["usd"] > 0  # from the ledger, not cost_usd_est
    kinds = [p["kind"] for p in s["problems"]]
    texts = [p["text"] for p in s["problems"]]
    assert kinds == ["mission", "decision"]
    assert texts[0].startswith("incomplete: No findings reported. The repository at /mirrors/argus-curator")
    assert texts[1] == "Draft PR failed: Resource not accessible by personal access token"
    assert s["problems"][0]["missions"] == ["argus-curator-bughunt-001"]
    assert [h["run_id"] for h in d["history"]] == ["rest-20261113T163007-ab44e6", "rest-20261112T163016-f89040"]
    assert d["history"][1]["spend"]["calls"] == 0  # its window ends where the next session starts


def test_top_findings_name_the_reported_finding_when_the_record_has_none(nights: Path) -> None:
    # the newest record stores "top": [] although its mission reported a HIGH finding: the API must not say "none"
    s = ui_night.night_data(nights)["session"]
    assert s["findings_reported"] == 1
    assert [(t["repo"], t["severity"], t["title"]) for t in s["top_findings"]] == [("argus-ci", "HIGH", "race in poller")]


def test_night_groups_identical_failures(nights: Path) -> None:
    s = ui_night.night_data(nights, "rest-20261112T163016-f89040")["session"]
    assert s["mission_counts"]["FAILED"] == 2
    assert s["problems"] == [{"kind": "mission", "text": "failed: ANTHROPIC_API_KEY required",
                              "missions": ["argus-ci-bughunt-001", "argus-cull-bughunt-001"]}]
    assert s["headline"] == "Rest completed: 0 confirmed"  # from the archive


def test_the_ledger_is_read_once_however_many_nights_are_shown(nights: Path, monkeypatch) -> None:
    """A read per night makes the route slow once there are thirty."""
    from auditor.spend_ledger import SpendLedger

    reads: list[float] = []
    monkeypatch.setattr(SpendLedger, "rows_since", lambda self, ts: reads.append(ts) or [])
    assert len(ui_night.night_data(nights)["history"]) == 2
    assert reads == [datetime(2026, 11, 12, 16, 30, 16, tzinfo=timezone.utc).timestamp()]


def test_an_unreadable_ledger_hides_only_the_spend(nights: Path, monkeypatch) -> None:
    from auditor.spend_ledger import SpendLedger

    def broken(self, ts):
        raise OSError("disk")

    monkeypatch.setattr(SpendLedger, "rows_since", broken)
    d = ui_night.night_data(nights)
    assert d["session"]["spend"] is None and d["session"]["missions_total"] == 3


def test_an_escalated_mission_is_a_problem_once(nights: Path) -> None:
    """Workers write ESCALATE (conductor/missions.py): listed by itself, or as the decision it asks for."""
    run = nights / "conductor" / "rest-20261113T163007-ab44e6"
    _mission(run, "argus-ci-security-001", "security", "ESCALATE", reason="needs a person")
    texts = [p["text"] for p in ui_night.night_data(nights)["session"]["problems"]]
    assert texts.count("escalate: needs a person") == 1
    latest = nights / "mithrandir" / "LATEST.json"
    rec = json.loads(latest.read_text())
    rec["decisions_needed"] = [{"id": "argus-ci-security-001", "repo": "argus-ci", "summary": "needs a person"}]
    latest.write_text(json.dumps(rec))
    found = [p for p in ui_night.night_data(nights)["session"]["problems"] if "needs a person" in p["text"]]
    assert [p["kind"] for p in found] == ["decision"]


def test_a_decision_is_shown_whole_and_a_cut_reason_says_so(nights: Path) -> None:
    """What a person is asked to do can be at the end of a long decision: the page must not drop it."""
    ask = "Source access is needed. " + "context " * 120 + "Rotate the key."
    latest = nights / "mithrandir" / "LATEST.json"
    rec = json.loads(latest.read_text())
    rec["decisions_needed"] = [{"id": "argus-ci-security-009", "repo": "argus-ci", "summary": ask}]
    rec["scanner_errors"] = ["argus-ci: " + "y" * 500]
    latest.write_text(json.dumps(rec))
    run = nights / "conductor" / "rest-20261113T163007-ab44e6"
    _mission(run, "argus-ci-security-002", "security", "FAILED", reason="x" * 500)
    _mission(run, "argus-ci-security-003", "security", "FAILED", reason="z" * 300)
    texts = [p["text"] for p in ui_night.night_data(nights)["session"]["problems"]]
    assert ask in texts
    assert "failed: " + "x" * 299 + "…" in texts
    assert "failed: " + "z" * 300 in texts  # exactly at the limit: nothing dropped, no mark
    assert "scanner failed: argus-ci: " + "y" * 389 + "…" in texts


def test_night_unknown_and_empty(nights: Path, tmp_path_factory) -> None:
    assert ui_night.night_data(nights, "rest-nope") is None
    empty = ui_night.night_data(tmp_path_factory.mktemp("empty"))
    assert empty == {"session": None, "history": []}


# ── architecture & patterns ──────────────────────────────────────────────────

CANDIDATE = {"id": "ext-retr-001", "title": "Extract retry into retry-core", "domain": "retry", "priority": "high",
             "extraction_score": 0.82, "repos_involved": ["argus-cortex", "argus-studio"],
             "source_units": [{"repo": "argus-cortex", "path": "/m/argus-cortex/a.py", "symbols": ["retry"]},
                              {"repo": "argus-studio", "path": "/m/argus-studio/src/s.py", "symbols": ["retry"]}],
             "proposed_library": {"name": "retry-core", "owner_repo": "argus-cortex"},
             "rationale": "same backoff in two repos", "risks": ["signature drift"]}

RULES = """rules:
  - name: service_boundary
    description: no direct DB access
    forbidden_edges:
      - "repo::gateway->repo::database:DEPENDS_ON"

# Service roles for the suite.
service_roles:
  - name: argus-cortex
    role: worker
"""


@pytest.fixture
def arch(tmp_path: Path) -> Path:
    (tmp_path / "extraction_candidates.yaml").write_text(yaml.safe_dump({"generated_at": "2026-11-13T18:00:16+00:00",
                                                                         "candidates": [CANDIDATE]}))
    (tmp_path / "pattern_proposals.md").write_text(
        "# Pattern Proposals\n\n## requests\n- Status: pending\n- Domain: Imports/Dependencies\n"
        "- Recommendation: Standardize usage pattern: requests\n- Risk: Low risk\n\n"
        "## httpx\n- Status: approved\n- Domain: Imports/Dependencies\n- Recommendation: r\n- Risk: x\n")
    (tmp_path / "rules.yaml").write_text(RULES)
    return tmp_path


def test_architecture_data_reads_all_three_reports(arch: Path) -> None:
    (arch / "architecture_violations.json").write_text(json.dumps({"generated_at": "t", "violations": [
        {"rule_name": "ui_in_worker", "repo": "agent-composer", "violating_path": "agent-composer: a.py:4",
         "severity": "medium", "evidence": "HTMLResponse(", "entities": ["agent-composer"]}]}))
    d = ui_arch.architecture_data(arch, [], arch / "decisions.json")
    assert d["violations"]["source"] == "json"
    assert d["violations"]["violations"][0] == {"rule": "ui_in_worker", "repo": "agent-composer", "path": "agent-composer: a.py:4",
                                                "severity": "MEDIUM", "evidence": "HTMLResponse(", "entities": ["agent-composer"]}
    assert d["violation_counts"] == {"by_rule": {"ui_in_worker": 1}, "by_repo": {"agent-composer": 1}}
    assert [p["name"] for p in d["proposals"]] == ["requests", "httpx"]
    assert d["proposals"][0]["recommendation"] == "Standardize usage pattern: requests"
    assert d["proposal_counts"] == {"pending": 1, "approved": 1}
    c = d["extraction"]["candidates"][0]
    assert c["id"] == "ext-retr-001" and c["decision"] is None and c["pack"] is None and c["reported"]
    assert [u["key"] for u in c["units"]] == ["argus-cortex:a.py:retry", "argus-studio:src/s.py:retry"]


def test_violations_markdown_fallback(arch: Path) -> None:
    (arch / "architecture_violations.md").write_text(
        "# Architecture Violations\n\n- Total violations: 2\n\n## UI in Worker Violations\n\n"
        "### agent-composer: rag-ingest/app/main.py:474\n- Severity: MEDIUM\n- Evidence: UI response pattern\n\n"
        "## Call Graph Violations\n\n### argus-studio → gateway\n- Severity: HIGH\n- Entities: argus-studio, gateway\n- Evidence: direct call\n")
    v = ui_arch.architecture_data(arch, ["agent-composer", "argus-studio"], arch / "decisions.json")["violations"]
    assert v["source"] == "markdown"
    assert [(x["rule"], x["repo"], x["severity"]) for x in v["violations"]] == [
        ("ui_in_worker", "agent-composer", "MEDIUM"), ("call_graph_violation", "argus-studio", "HIGH")]
    assert v["violations"][1]["entities"] == ["argus-studio", "gateway"]


def test_missing_reports_are_none(tmp_path: Path) -> None:
    d = ui_arch.architecture_data(tmp_path, [], tmp_path / "decisions.json")
    assert d["violations"] is None and d["proposals"] is None and d["extraction"] is None


# ── one part per page ────────────────────────────────────────────────────────

def test_violations_page_filters_counts_everything_and_links_the_pack(client: TestClient, arch: Path) -> None:
    from auditor.agent_pack import architecture_pack_id, write_pack
    from tests.test_agent_pack import _mk_pack

    assert client.get("/audit/architecture/violations.json").json()["source"] is None  # no report yet
    (arch / "architecture_violations.json").write_text(json.dumps({"generated_at": "t", "violations": [
        {"rule_name": "ui_in_worker", "repo": repo, "violating_path": f"{repo}: a.py:4", "severity": "medium"}
        for repo in ("argus-forge", "argus-proof")]}))
    pid = architecture_pack_id("argus-forge", "ui_in_worker", "argus-forge: a.py:4")
    write_pack(_mk_pack(pid), arch)
    d = client.get("/audit/architecture/violations.json").json()
    assert [(v["repo"], v["pack"]) for v in d["violations"]] == [
        ("argus-forge", {"id": pid, "status": "open"}), ("argus-proof", None)]
    d = client.get("/audit/architecture/violations.json?repo=argus-proof").json()
    assert d["total"] == 1 and d["by_repo"] == {"argus-forge": 1, "argus-proof": 1}  # the choices stay
    d = client.get("/audit/architecture/violations.json?limit=1&offset=1").json()
    assert d["total"] == 2 and [v["repo"] for v in d["violations"]] == ["argus-proof"]
    assert client.get("/audit/architecture/violations.json?rule=other").json()["violations"] == []


def test_violations_page_clamps_negative_limit_and_offset(arch: Path) -> None:
    """limit=-1 must not drop only the last row, and a negative offset must not wrap from the end."""
    (arch / "architecture_violations.json").write_text(json.dumps({"generated_at": "t", "violations": [
        {"rule_name": "ui_in_worker", "repo": f"r{i}", "violating_path": f"r{i}: a.py:{i}", "severity": "medium"}
        for i in range(5)]}))
    empty = ui_arch.violations_data(arch, [], limit=-1, offset=0)
    assert empty["violations"] == [] and empty["total"] == 5
    assert empty["filters"]["limit"] == 0 and empty["filters"]["offset"] == 0
    first = ui_arch.violations_data(arch, [], limit=2, offset=-3)
    assert [v["repo"] for v in first["violations"]] == ["r0", "r1"]
    assert first["filters"]["limit"] == 2 and first["filters"]["offset"] == 0
    page = ui_arch.violations_data(arch, [], limit=2, offset=1)
    assert [v["repo"] for v in page["violations"]] == ["r1", "r2"]


def test_patterns_part_fills_missing_fields(client: TestClient, arch: Path) -> None:
    (arch / "pattern_proposals.md").write_text("# P\n\n## requests\n- Status: pending\n")
    assert client.get("/audit/architecture/patterns.json").json() == {
        "patterns": [{"name": "requests", "status": "pending", "domain": "", "recommendation": "", "risk": ""}],
        "by_status": {"pending": 1}}
    (arch / "pattern_proposals.md").unlink()
    assert client.get("/audit/architecture/patterns.json").json()["patterns"] is None


def test_extraction_list_is_ordered_by_copy_risk_and_pages_within_a_view(client: TestClient, arch: Path, monkeypatch) -> None:
    from auditor import extraction

    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(arch / "rules" / "extraction_decisions.json"))
    risk = {"copies": 2, "churn": 0.5, "agent_prs": 1}
    (arch / "extraction_candidates.yaml").write_text(yaml.safe_dump({"generated_at": "t", "candidates": [
        {**CANDIDATE, "id": "no-risk"}, {**CANDIDATE, "id": "low", "copy_risk": {"score": 0.1, **risk}},
        {**CANDIDATE, "id": "high", "copy_risk": {"score": 0.9, **risk}},
        {**CANDIDATE, "id": "gone", "repos_involved": ["argus-forge"]}]}))
    extraction.decide(arch, "gone", "dismissed", note="on purpose")

    def get(q: str = "") -> dict:
        return client.get(f"/audit/extraction.json{q}").json()

    d = get("?view=open")
    assert [c["id"] for c in d["candidates"]] == ["high", "low", "no-risk"]
    assert d["views"] == {"open": 3, "approved": 0, "dismissed": 1} and "units" not in d["candidates"][0]
    assert d["by_repo"] == {"argus-cortex": 3, "argus-studio": 3}
    assert [c["id"] for c in get("?view=open&limit=1&offset=1")["candidates"]] == ["low"]
    assert get("?view=dismissed")["candidates"][0]["decision"]["note"] == "on purpose"
    assert get("?repo=argus-forge")["total"] == 1
    assert client.get("/audit/extraction.json?view=maybe").status_code == 422


def test_an_unreadable_report_is_an_error_not_an_empty_list(client: TestClient, arch: Path) -> None:
    (arch / "extraction_candidates.yaml").write_text("a: [")
    d = client.get("/audit/extraction.json").json()
    assert d["found"] and "unreadable" in d["candidates_error"]
    (arch / "extraction_candidates.yaml").unlink()
    assert client.get("/audit/extraction.json").json()["found"] is False


def test_one_candidate_has_its_copies_and_how_far_each_is(client: TestClient, arch: Path, monkeypatch) -> None:
    from auditor import extraction

    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(arch / "rules" / "extraction_decisions.json"))
    d = client.get("/audit/extraction/ext-retr-001").json()
    c = d["candidate"]
    assert c["rationale"] == ["same backoff in two repos"] and c["risks"] == ["signature drift"]
    assert [(u["key"], u["suggested"], u["state"]) for u in c["units"]] == [
        ("argus-cortex:a.py:retry", True, None), ("argus-studio:src/s.py:retry", True, None)]
    assert d["default_target"] == "argus-cortex" and c["left"] is None and c["copies"] == 2
    (arch / "m").mkdir()  # the copy's file is gone from this checkout
    extraction.decide(arch, "ext-retr-001", "approved", units=["argus-studio:src/s.py:retry"],
                      repo_paths={"argus-studio": arch / "m"})
    c = client.get("/audit/extraction/ext-retr-001").json()["candidate"]
    assert [(u["chosen"], u["state"]) for u in c["units"]] == [(False, None), (True, "gone")]
    assert (c["left"], c["copies"]) == (0, 1) and c["pack"]["id"] == "pack-ext-retr-001"
    assert client.get("/audit/extraction/ext-nope").status_code == 404


def test_a_tracked_copy_the_report_dropped_is_still_listed_until_the_candidate_is_dismissed(
        client: TestClient, arch: Path, monkeypatch) -> None:
    from auditor import extraction

    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(arch / "rules" / "extraction_decisions.json"))
    both = ["argus-cortex:a.py:retry", "argus-studio:src/s.py:retry"]
    extraction.decide(arch, "ext-retr-001", "approved", target_repo="argus-mint", units=both)
    (arch / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": [
        {**CANDIDATE, "source_units": CANDIDATE["source_units"][:1]}]}))
    c = client.get("/audit/extraction/ext-retr-001").json()["candidate"]
    assert (c["left"], c["copies"]) == (2, 2)
    # it can't be chosen again: an approval takes only the report's copies
    assert [(u["key"], u["chosen"], u["state"]) for u in c["units"]] == [(both[0], True, "unknown"), (both[1], False, "unknown")]
    extraction.decide(arch, "ext-retr-001", "dismissed")
    row = client.get("/audit/extraction.json?view=dismissed").json()["candidates"][0]
    assert row["pack"]["status"] == "wontfix" and row["left"] is None and row["copies"] == 1


# ── routes ───────────────────────────────────────────────────────────────────

def test_json_routes(client: TestClient, nights: Path) -> None:
    assert client.get("/audit/night.json").json()["session"]["run_id"] == "rest-20261113T163007-ab44e6"
    assert client.get("/audit/night.json?run=rest-nope").status_code == 404
    assert client.get("/audit/architecture.json").status_code == 200


def test_decision_endpoints_need_auth_and_write_the_pack(client: TestClient, arch: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(arch / "rules" / "extraction_decisions.json"))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(arch))
    monkeypatch.setattr("auditor.audit_api._repo_paths", dict)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret")
    auth = {"X-API-Token": "s3cret"}
    url = "/audit/extraction/ext-retr-001/decision"
    body = {"status": "approved", "target_repo": "argus-cortex"}
    assert client.post(url, json=body).status_code == 401
    assert client.delete(url).status_code == 401
    r = client.post(url, json=body, headers=auth)
    assert r.status_code == 200, r.text
    assert r.json()["pack_id"] == "pack-ext-retr-001" and r.json()["status"] == "open"
    c = client.get("/audit/architecture.json").json()["extraction"]["candidates"][0]
    assert c["decision"]["status"] == "approved" and c["pack"]["status"] == "open"
    assert client.post("/audit/extraction/ext-nope/decision", json=body, headers=auth).status_code == 404
    assert client.post(url, json={**body, "status": "maybe"}, headers=auth).status_code == 422
    assert client.post(url, json={**body, "units": ["x:y:z"]}, headers=auth).status_code == 422
    assert client.post("/audit/extraction/a%20b/decision", json=body, headers=auth).status_code == 422
    assert client.delete(url, headers=auth).json()["pack_status"] == "obsolete"
    assert client.delete(url, headers=auth).status_code == 404


def test_an_approval_names_its_target_and_a_dismissal_needs_none(client: TestClient, arch: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-d95dfebaa6: an approval without a target was filed against argus-cortex."""
    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", str(arch / "rules" / "extraction_decisions.json"))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(arch))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret")
    auth = {"X-API-Token": "s3cret"}
    url = "/audit/extraction/ext-retr-001/decision"
    r = client.post(url, json={"status": "approved"}, headers=auth)
    assert r.status_code == 422 and "target_repo" in r.text
    assert not (arch / "rules" / "extraction_decisions.json").exists()
    assert client.post(url, json={"status": "dismissed"}, headers=auth).status_code == 200


def test_an_unwritable_decisions_file_is_a_503(client: TestClient, arch: Path, monkeypatch) -> None:
    # The 500 of 2026-11-21: the rules folder wasn't writable in the container.
    monkeypatch.setenv("AI_AUDIT_EXTRACTION_DECISIONS_PATH", "/proc/nope/extraction_decisions.json")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(arch))
    monkeypatch.setattr("auditor.audit_api._repo_paths", dict)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret")
    r = client.post("/audit/extraction/ext-retr-001/decision", json={"status": "dismissed"},
                    headers={"X-API-Token": "s3cret"})
    assert r.status_code == 503 and "Can't write extraction decisions" in r.json()["detail"]
