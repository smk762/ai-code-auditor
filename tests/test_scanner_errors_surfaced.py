"""A night whose scanners failed must not read as a clean one (#648): one-liner, spoken briefing, severity,
webhook payload and night page all say the static scan was incomplete."""
from __future__ import annotations

import json
import re
from pathlib import Path

from auditor import ui_night
from conductor.briefing import build_briefing
from conductor.publish import md_passes_tts_rules
from conductor.schemas import FindingsSummary, RestWindowInfo, validate_status_dict
from conductor.webhook import build_payload
from conductor.wrapup import build_status

ERRORS = ["argus-ci: semgrep not installed", "argus-cull: <img src=x onerror=alert(1)> gitleaks exited 2"]
STATIC = Path(__file__).resolve().parents[1] / "auditor" / "static" / "night.html"


def _status(errors: list[str]):
    return build_status(
        run_id="rest-20261213T003000-abc123", ended_reason="completed",
        window=RestWindowInfo(start="00:30", end="06:00"), repos=["argus-ci", "argus-cull"],
        scanner_counts={"semgrep": 0, "gitleaks": 0, "osv": 0}, findings=FindingsSummary(),
        draft_prs=[], decisions_needed=[],
        worker_stats={"tasks": 0, "scanner_errors": list(errors)},
    )


def test_scanner_errors_reach_one_liner_severity_and_briefing() -> None:
    status = _status(ERRORS)
    assert "static scan incomplete (2 scanner error(s))" in status.summary_one_liner
    assert status.severity != "info"
    md, speakable = build_briefing(status)
    assert "static scan is incomplete" in md and "2 scanner runs failed" in md
    assert speakable and md_passes_tts_rules(md)[0]
    assert "onerror" not in md and "semgrep not installed" not in md  # counted, never read out


def test_webhook_payload_carries_scanner_errors() -> None:
    d = _status(ERRORS).to_dict()
    assert validate_status_dict(d) == []
    payload = build_payload(d)
    assert payload["scanner_errors"] == ERRORS
    assert "static scan incomplete" in payload["summary"]
    assert payload["severity"] == "notice"


def test_status_without_scanner_errors_is_unchanged() -> None:
    status = _status([])
    assert status.summary_one_liner == "Rest completed: 0 confirmed, 0 draft PRs"
    assert status.severity == "info"
    md, _ = build_briefing(status)
    assert "scan" not in md.lower()
    assert build_payload(status.to_dict())["scanner_errors"] == []


def _night(tmp_path: Path, rec: dict) -> dict:
    run = tmp_path / "conductor" / rec["run_id"]
    run.mkdir(parents=True)
    (run / "argus-ci-bughunt-001.json").write_text(json.dumps(
        {"task": {"id": "argus-ci-bughunt-001", "mission": "bughunt"}, "result": {"status": "COMPLETED"}}))
    (tmp_path / "mithrandir").mkdir()
    (tmp_path / "mithrandir" / "LATEST.json").write_text(json.dumps(rec))
    return ui_night.night_data(tmp_path)["session"]


def test_night_page_lists_scanner_errors(tmp_path: Path) -> None:
    s = _night(tmp_path, _status(ERRORS).to_dict())
    assert s["scanner_errors"] == ERRORS
    scanner = [p for p in s["problems"] if p["kind"] == "scanner"]
    assert [p["text"] for p in scanner] == [f"scanner failed: {e}" for e in ERRORS]


def test_night_page_reads_pre_648_records_from_worker_stats(tmp_path: Path) -> None:
    rec = {"run_id": "rest-20261212T003000-abc123", "worker_stats": {"scanner_errors": ERRORS[:1]}}
    s = _night(tmp_path, rec)
    assert s["scanner_errors"] == ERRORS[:1]
    assert any(p["kind"] == "scanner" for p in s["problems"])


def test_night_page_without_scanner_errors_has_no_scanner_problem(tmp_path: Path) -> None:
    s = _night(tmp_path, _status([]).to_dict())
    assert s["scanner_errors"] == [] and s["problems"] == []


def test_night_html_escapes_scanner_error_text() -> None:
    """Scanner error text can hold repo-derived strings: every place the page shows it goes through esc()."""
    html = STATIC.read_text(encoding="utf-8")
    branch = re.search(r'x\.kind === "scanner"\s*\?\s*`([^`]*)`', html)
    assert branch, "night page has no branch for scanner problems"
    assert "${esc(x.text)}" in branch.group(1) and "${x.text}" not in branch.group(1)
    assert "esc(s.scanner_errors.join(" in html
    assert re.search(r"\$\{s\.scanner_errors(?!\.length)", html) is None
