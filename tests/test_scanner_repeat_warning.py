"""The same scanner failing two nights running raises the night status to ``warning`` and names the scanner;
one night, different scanners, or no readable record of the night before stay ``notice`` (owner, 2026-12-13)."""
from __future__ import annotations

import json
from pathlib import Path

from auditor import ui_night
from conductor.briefing import build_briefing
from conductor.publish import md_passes_tts_rules
from conductor.scanner_failures import (
    describe,
    previous_night_errors,
    repeated_scanners,
    scanner_keys,
)
from conductor.schemas import FindingsSummary, RestWindowInfo
from conductor.wrapup import build_status

RUN = "rest-20261213T003000-abc123"
SEMGREP = "argus-ci: semgrep.sarif missing; semgrep not installed or failed (exit 127)"
GITLEAKS = "argus-cull: gitleaks.sarif missing"


def _status(errors: list[str], previous: list[str] | None, run_id: str = RUN):
    return build_status(
        run_id=run_id, ended_reason="completed", window=RestWindowInfo(start="00:30", end="06:00"),
        repos=["argus-ci", "argus-cull"], scanner_counts={}, findings=FindingsSummary(), draft_prs=[],
        decisions_needed=[], worker_stats={"tasks": 0}, scanner_errors=errors, previous_scanner_errors=previous,
    )


def _record(root: Path, name: str, run_id: str, errors: list[str]) -> None:
    path = root / "mithrandir" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id, "scanner_errors": errors}))


def test_scanner_keys_name_each_scanner_and_keep_unknown_errors_apart() -> None:
    assert scanner_keys(SEMGREP) == {"semgrep"}
    assert scanner_keys("r: osv-scanner crashed; gitleaks exited 2") == {"osv", "gitleaks"}
    assert scanner_keys("r: run-scanners.sh timed out after 1800s") == {"run-scanners"}
    odd, other = scanner_keys("r: disk full"), scanner_keys("r: something else broke")
    assert odd == scanner_keys("other-repo: disk full") and odd != other
    assert all(k.startswith("unidentified:") for k in odd | other)


def test_joining_no_failing_scanners_is_empty_not_an_index_error() -> None:
    """describe([]) used to call _join([]), which indexed bits[-1] and raised IndexError."""
    assert describe([], []) == " failed two nights running"
    assert describe(["semgrep"], []) == "semgrep failed two nights running"
    assert describe(["semgrep", "gitleaks"], []) == "semgrep and gitleaks failed two nights running"


def test_one_night_is_a_notice() -> None:
    status = _status([SEMGREP], None)
    assert status.severity == "notice" and status.scanner_repeated == []
    assert "two nights" not in status.summary_one_liner


def test_same_scanner_two_nights_running_is_a_warning_naming_it() -> None:
    status = _status([SEMGREP], ["argus-relay: semgrep not installed or failed (exit 127)"])
    assert status.severity == "warning" and status.scanner_repeated == ["semgrep"]
    one = status.to_dict()["summary_one_liner"]
    assert one.startswith("semgrep (not installed: install it on the conductor's PATH) failed two nights running: "
                          "static scan incomplete")
    md, speakable = build_briefing(status)
    assert "Semgrep (not installed: install it on the conductor's PATH) failed two nights running." in md
    assert speakable and md_passes_tts_rules(md)[0]
    assert "sarif" not in md and "argus-ci" not in md  # names and fixed hints only, never the error text
    # requires_ack is unchanged (escalations and decisions only), so a repeat alone does not break quiet hours
    assert status.requires_ack is False and status.quiet_exempt is False


def test_a_timeout_says_timeout() -> None:
    err = "argus-ci: run-scanners.sh timed out after 1800s"
    assert "run-scanners (timed out) failed two nights running" in _status([err], [err]).summary_one_liner


def test_different_scanners_on_the_two_nights_stay_a_notice() -> None:
    status = _status([SEMGREP], [GITLEAKS])
    assert status.severity == "notice" and status.scanner_repeated == []
    assert repeated_scanners(["r: disk full"], ["r: out of memory"]) == []


def test_a_warning_from_elsewhere_is_not_lowered() -> None:
    from conductor.schemas import derive_severity
    assert derive_severity("escalation", scanner_errors=[SEMGREP], scanner_repeated=["semgrep"]) == "critical"


def test_previous_night_is_the_night_before_not_an_earlier_session_tonight(tmp_path: Path) -> None:
    _record(tmp_path, "archive/a.json", "rest-20261212T003000-aaaaaa", [GITLEAKS])  # night before, first session
    _record(tmp_path, "archive/b.json", "rest-20261212T040000-bbbbbb", [SEMGREP])   # night before, last session
    _record(tmp_path, "LATEST.json", "rest-20261213T001000-cccccc", [])             # earlier session tonight
    assert previous_night_errors(tmp_path, RUN) == [SEMGREP]
    assert previous_night_errors(tmp_path, "rest-20261214T003000-dddddd") == []    # tonight's clean session


def test_missing_or_unreadable_previous_record_is_not_repeated(tmp_path: Path) -> None:
    assert previous_night_errors(tmp_path, RUN) is None
    (tmp_path / "mithrandir").mkdir()
    (tmp_path / "mithrandir" / "LATEST.json").write_text("{not json")
    assert previous_night_errors(tmp_path, RUN) is None
    assert previous_night_errors(tmp_path, "not-a-run-id") is None
    _record(tmp_path, "archive/old.json", "rest-20261210T003000-eeeeee", [SEMGREP])  # three nights back
    assert previous_night_errors(tmp_path, RUN) is None
    assert _status([SEMGREP], previous_night_errors(tmp_path, RUN)).severity == "notice"


def test_night_page_marks_the_repeated_scanner(tmp_path: Path) -> None:
    rec = _status([SEMGREP, GITLEAKS], [SEMGREP]).to_dict()
    (tmp_path / "conductor" / RUN).mkdir(parents=True)
    _record(tmp_path, "LATEST.json", RUN, [])
    (tmp_path / "mithrandir" / "LATEST.json").write_text(json.dumps(rec))
    s = ui_night.night_data(tmp_path)["session"]
    assert s["scanner_repeated"] == ["semgrep"]
    assert [p["repeated"] for p in s["problems"] if p["kind"] == "scanner"] == [["semgrep"], []]
