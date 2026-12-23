"""The Overview's list of what needs attention (auditor/ui_overview.py)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import ui, ui_overview

QUIET = {"generated_at": "2026-11-14T06:00:00", "errors": [],
         "last_run": {"run_id": "r", "pipeline": "repo-audit", "status": "success"}, "findings": None,
         "packs": {"total": 1, "status_counts": {"open": 1, "unverified": 0}, "updated_at": None},
         "spend": {"spent": 10.0, "cap": 100.0, "month_start": "2026-11-01T00:00:00+00:00"}}


def _write(out: Path, name: str, data: object) -> None:
    (out / name).parent.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(ui, "summary_data", lambda _: json.loads(json.dumps(QUIET)))
    return tmp_path


def _seen(out: Path) -> list[tuple[str, str]]:
    return [(a["kind"], a["level"]) for a in ui_overview.overview_data(out)["attention"]]


def test_a_quiet_morning_lists_nothing(out: Path) -> None:
    d = ui_overview.overview_data(out)
    assert d["attention"] == [] and d["errors"] == [] and d["prs"] is None and d["night"] is None


def test_everything_wrong_is_listed_worst_first(out: Path, monkeypatch) -> None:
    bad = {**QUIET, "last_run": {**QUIET["last_run"], "status": "partial_success"},
           "packs": {"total": 9, "status_counts": {"unverified": 2}, "updated_at": None},
           "spend": {**QUIET["spend"], "spent": 85.0}}
    monkeypatch.setattr(ui, "summary_data", lambda _: json.loads(json.dumps(bad)))
    _write(out, "pr_intel.json", {"generated_at": "2026-11-14T05:00:00+00:00", "counts": {"open": 4, "blocked": 1, "ready": 2, "p0": 1}})
    _write(out, "mithrandir/LATEST.json", {"run_id": "rest-1", "summary_one_liner": "done", "decisions_needed": [{}, {}]})
    _write(out, "timers.json", {"units": [{"unit": "a", "health": "fail"}, {"unit": "b", "health": "warn"}]})
    _write(out, "agent_packs/INDEX.json", {"packs": [
        {"severity": "HIGH", "status": "open"}, {"severity": "HIGH", "status": "resolved"}, {"severity": "LOW", "status": "open"},
        {"severity": "CRITICAL", "status": "open", "layer": "world_model"}]})
    assert _seen(out) == [("jobs", "critical"), ("prs_p0", "critical"), ("run", "warn"), ("spend", "warn"), ("packs_high", "warn"),
                          ("decisions", "warn"), ("prs_blocked", "warn"), ("packs_unverified", "warn")]
    texts = {a["kind"]: a["text"] for a in ui_overview.overview_data(out)["attention"]}
    assert texts["jobs"] == "1 job failed on the host: a" and texts["packs_high"] == "1 open pack is critical or high"
    assert texts["decisions"].startswith("2 decisions wait") and texts["spend"].startswith("85%")
    assert texts["prs_p0"] == "1 pull request or issue is P0: other work waits on it"


def test_a_last_run_the_cap_stopped_is_listed_as_timed_out(out: Path, monkeypatch) -> None:
    d = {**QUIET, "last_run": {**QUIET["last_run"], "status": "timed_out"}}
    monkeypatch.setattr(ui, "summary_data", lambda _: d)
    (said,) = ui_overview.overview_data(out)["attention"]
    assert (said["kind"], said["level"], said["text"]) == ("run", "critical", "The last run (repo-audit) timed out")


def test_a_source_that_cannot_be_read_is_an_error_not_all_clear(out: Path) -> None:
    (out / "pr_intel.json").write_text("{half", encoding="utf-8")
    _write(out, "timers.json", ["not", "an", "object"])
    d = ui_overview.overview_data(out)
    assert [e.split(":")[0] for e in d["errors"]] == ["pull requests", "jobs"] and d["prs"] is None


def test_a_repo_github_did_not_answer_for_is_not_all_clear(out: Path) -> None:
    """The report's zeros leave that repo out."""
    _write(out, "pr_intel.json", {"counts": {"open": 0}, "errors": [{"repo": r, "error": "timed out"} for r in ("forge", "harbour", "lantern", "quill")]})
    d = ui_overview.overview_data(out)
    assert d["attention"] == [] and d["errors"] == ["pull requests: not read for forge, harbour, lantern and 1 more"]


def test_the_route_answers_with_no_reports_at_all(client: TestClient, memdb, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path / "empty"))
    d = client.get("/audit/summary.json").json()
    assert d["attention"] == [] and d["prs"] is None and d["errors"] == []


def test_a_suspension_is_the_first_thing_the_overview_says(out: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from auditor import suspension

    _write(out, "timers.json", {"units": [{"unit": "ai-audit-watchdog", "health": "fail"}]})
    sus = suspension.suspend(reason="zero-tolerance gate(s) failed: evidence.seeded_recall", by="auto:evidence.seeded_recall",
                             gates=["evidence.seeded_recall"], output_dir=out, now=datetime.now(UTC) - timedelta(days=4))
    first = ui_overview.overview_data(out)["attention"][0]
    assert (first["kind"], first["level"]) == ("suspended", "critical")
    assert sus["id"] in first["text"] and "every agent's PRs are held" in first["text"]
    assert "lifts by itself the night evidence.seeded_recall passes" in first["text"] and "overdue since" in first["text"]


def test_an_empty_due_or_gate_list_is_left_out_of_the_overview(out: Path) -> None:
    """A hand-completed line can have no time, and an automatic suspension can name no gates.
    Neither should render as a dangling fragment ('due ', 'the night  pass')."""
    from datetime import timedelta

    from auditor import suspension

    opened = (datetime.now(UTC) - timedelta(days=4)).isoformat()
    rows = [
        {"action": "suspend", "id": "sus-open", "repo": "*", "finding_class": "*", "agent": "*",
         "reason": "held with no date to lift it", "by": "cli", "gates": []},
        {"action": "suspend", "id": "sus-nogates", "at": opened, "repo": "forge", "finding_class": "rules",
         "agent": "*", "reason": "automatic hold that names no gate", "by": "auto:rules", "gates": []},
    ]
    (out / suspension.LOG_NAME).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    texts = [a["text"] for a in ui_overview.overview_data(out)["attention"] if a["kind"] == "suspended"]
    person = next(t for t in texts if "sus-open" in t)
    auto = next(t for t in texts if "sus-nogates" in t)
    assert person.endswith("until a person lifts it") and "due" not in person
    assert "lifts by itself" in auto and "the night" not in auto and " pass" not in auto
    assert "overdue since" in auto


def test_a_partial_merge_check_is_listed_with_its_fix(out: Path) -> None:
    """2026-12-17: ~120 merges into dev went unchecked, and only the watchdog report said so."""
    _write(out, "merge_reconciliation.json", {"at": datetime.now(UTC).isoformat(), "errors": ["ai-code-auditor", "argus-echo"], "repos": {
        "ai-code-auditor": {"error": "more than 500 closed PRs updated in the window: the oldest weren't read"},
        "argus-echo": {"error": "closed PRs couldn't be listed (HTTP 404)"}}})
    [item] = ui_overview.overview_data(out)["attention"]
    assert (item["kind"], item["level"]) == ("merges_unread", "warn")
    assert item["text"].startswith("The merge check couldn't read every merge into dev for 2 repos")
    assert "ai-code-auditor (more than 500" in item["text"] and "MAX_PAGES" in item["text"] and "read token" in item["text"]
    assert "For ai-code-auditor: raise MAX_PAGES" in item["text"] and "For argus-echo: give the read token" in item["text"]
    assert "hasn't run since" not in item["text"]


def test_a_partial_merge_check_from_a_stale_reconciliation_says_how_old_it_is(out: Path) -> None:
    _write(out, "merge_reconciliation.json", {"at": "2026-01-01T00:00:00+00:00", "errors": ["argus-echo"],
                                              "repos": {"argus-echo": {"error": "closed PRs couldn't be listed (HTTP 404)"}}})
    [item] = ui_overview.overview_data(out)["attention"]
    assert item["kind"] == "merges_unread" and "reconciliation of 2026-01-01" in item["text"]


def test_an_unproven_merge_is_listed_with_the_setting_that_settles_it(out: Path) -> None:
    rep = {"at": datetime.now(UTC).isoformat(), "unproven": [{"repo": "demo", "pr": 7}, {"repo": "demo", "pr": 9}]}
    _write(out, "merge_reconciliation.json", rep)
    [item] = ui_overview.overview_data(out)["attention"]
    assert (item["kind"], item["level"]) == ("merges_unproven", "warn")
    assert "2 merges" in item["text"] and "demo#7, demo#9" in item["text"] and "AI_AUDIT_MERGE_IDENTITY" in item["text"]
    _write(out, "merge_reconciliation.json", {**rep, "unproven": []})
    assert ui_overview.overview_data(out)["attention"] == []


def test_an_unproven_merge_from_a_stale_reconciliation_says_how_old_it_is(out: Path) -> None:
    rep = {"at": datetime.now(UTC).isoformat(), "unproven": [{"repo": "demo", "pr": 7}]}
    said = []
    for at in (rep["at"], "2026-01-01T00:00:00+00:00", ""):
        _write(out, "merge_reconciliation.json", {**rep, "at": at})
        [item] = ui_overview.overview_data(out)["attention"]
        said.append(item["text"].partition("reconciliation of ")[2].partition(",")[0])
    assert said == ["", "2026-01-01", "an unknown time"]


def test_an_unreadable_merge_check_is_an_error_not_all_clear(out: Path) -> None:
    (out / "merge_reconciliation.json").write_text("{half", encoding="utf-8")
    d = ui_overview.overview_data(out)
    assert d["attention"] == [] and [e.split(":")[0] for e in d["errors"]] == ["merge check"]
