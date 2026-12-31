"""The timers page (auditor/timers.py): unit discovery, journal runs, health, per-job stats, the route and the page."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from auditor import timers

T0 = 1796234000_000000  # µs


def _j(mid: str, s: int, msg: str = "", **kw) -> str:
    return json.dumps({"MESSAGE_ID": mid, "__REALTIME_TIMESTAMP": str(T0 + s * 1_000_000), "MESSAGE": msg, **kw})


JOURNAL = "\n".join([
    # a success, with its CPU line just after "Finished"
    _j(timers.MSG_STARTING, 0, "Starting x..."),
    _j(timers.MSG_JOB_DONE, 120, "Finished x.", JOB_RESULT="done"),
    _j(timers.MSG_RESOURCES, 120, "x: Consumed 6min 17.434s CPU time, 763.3M memory peak."),
    # skipped by ExecCondition
    _j(timers.MSG_STARTING, 1000, "Starting x..."),
    _j(timers.MSG_SKIPPED, 1000, "x: Skipped due to 'exec-condition'.", UNIT_RESULT="exec-condition"),
    _j(timers.MSG_JOB_DONE, 1000, "Condition check resulted in x being skipped.", JOB_RESULT="done"),
    # a failure
    _j(timers.MSG_STARTING, 2000, "Starting x..."),
    _j(timers.MSG_UNIT_FAILED, 2030, "x: Failed with result 'exit-code'.", UNIT_RESULT="exit-code"),
    _j(timers.MSG_JOB_DONE, 2030, "Failed to start x.", JOB_RESULT="failed"),
    "not json",
    # still running
    _j(timers.MSG_STARTING, 3000, "Starting x..."),
])


def test_runs_read_success_skip_failure_and_running_from_the_journal() -> None:
    rs = timers.runs("ai-audit-x", lambda _cmd: JOURNAL)
    assert [r["result"] for r in rs] == ["running", "failed", "skipped", "success"]  # newest first
    assert rs[3]["duration_s"] == 120 and rs[3]["cpu"] == "6min 17.434s"
    assert rs[1]["detail"] == "exit-code" and rs[1]["duration_s"] == 30
    assert rs[0]["ended_at"] == "" and "duration_s" not in rs[0]


def test_a_failed_run_whose_message_mentions_skipped_stays_failed() -> None:
    # a log line echoed into the job-done MESSAGE must not turn a real failure into "skipped"
    journal = "\n".join([
        _j(timers.MSG_STARTING, 0, "Starting x..."),
        _j(timers.MSG_UNIT_FAILED, 30, "x: Failed with result 'exit-code'.", UNIT_RESULT="exit-code"),
        _j(timers.MSG_JOB_DONE, 30, "Failed: step 3 skipped the cache, then crashed.", JOB_RESULT="failed"),
    ])
    rs = timers.runs("ai-audit-x", lambda _cmd: journal)
    assert [r["result"] for r in rs] == ["failed"]


def _units(tmp_path: Path) -> Path:
    d = tmp_path / "units"
    d.mkdir()
    (d / "ai-audit-batch.service").write_text("[Unit]\nOnSuccess=ai-audit-loop.service\n")
    (d / "ai-audit-batch.timer").write_text("")
    (d / "ai-audit-loop.service").write_text("[Unit]\n")
    (d / "ai-audit-profile@.service").write_text("")  # a template: shown only per instance
    return d


def _runner(service: dict[str, dict[str, str]], journal: dict[str, str]):
    def run(cmd: list[str]) -> str:
        if cmd[:3] == ["systemctl", "--user", "list-units"]:
            return "ai-audit-profile@acme.timer loaded active waiting acme\n"
        if cmd[:3] == ["systemctl", "--user", "list-timers"]:
            return json.dumps([{"unit": "ai-audit-batch.timer", "last": T0, "next": T0 + 86400_000000}])
        if cmd[:3] == ["systemctl", "--user", "show"]:
            return "\n".join(f"{k}={v}" for k, v in service.get(cmd[3], {}).items())
        if cmd[0] == "journalctl":
            return journal.get(cmd[3], "")
        raise AssertionError(cmd)
    return run


def test_collect_names_every_shipped_service_and_profile_and_ranks_failures_first(tmp_path: Path) -> None:
    run = _runner({
        "ai-audit-batch.service": {"Description": "AI Code Auditor — nightly batch", "ActiveState": "inactive",
                                   "Result": "success", "ExecMainStartTimestamp": "@1796234000"},
        "ai-audit-batch.timer": {"TimersCalendar": "{ OnCalendar=*-*-* 01:30:00 ; next_elapse=@1 }",
                                 "UnitFileState": "enabled"},
        "ai-audit-loop.service": {"ActiveState": "failed", "Result": "exit-code"},
        "ai-audit-profile@acme.timer": {"UnitFileState": "disabled"},
    }, {"ai-audit-batch.service": "\n".join(JOURNAL.splitlines()[:6])})
    snap = timers.collect(tmp_path, runner=run, unit_dir=_units(tmp_path))
    by = {u["unit"]: u for u in snap["units"]}
    assert set(by) == {"ai-audit-batch", "ai-audit-loop", "ai-audit-profile@acme"}
    assert snap["units"][0]["unit"] == "ai-audit-loop"  # failed first
    b = by["ai-audit-batch"]
    assert (b["health"], b["schedule"], b["description"]) == ("ok", "*-*-* 01:30:00", "nightly batch")
    assert b["last_trigger"] == "2026-12-02T17:53:20+00:00" and b["next_run"] == "2026-12-03T17:53:20+00:00"
    assert b["last_start"] == "2026-12-02T17:53:20+00:00" and b["counts"] == {"success": 1, "skipped": 1}
    loop = by["ai-audit-loop"]
    assert (loop["health"], loop["started_by"], loop["enabled"], loop["schedule"]) == ("fail", "ai-audit-batch", True, "")
    assert by["ai-audit-profile@acme"]["health"] == "warn"  # its timer is off


def test_an_enabled_timer_that_never_ran_in_the_window_warns() -> None:
    svc, on = {"ActiveState": "inactive", "Result": "success"}, {"UnitFileState": "enabled"}
    assert timers.health(svc, on, []) == "warn"
    assert timers.health(svc, on, [{"result": "running"}]) == "warn"  # only a run the journal never saw end
    assert timers.health(svc, on, [{"result": "success"}]) == "ok"
    assert timers.health(svc, None, []) == "ok"  # no timer: started by another unit, which owns the schedule


def test_a_start_skipped_on_purpose_is_not_a_failure_and_hides_none() -> None:
    """The batch review's end starts the pack loop again; its ExecCondition skips that, and systemd's result says so."""
    svc, skip = {"ActiveState": "inactive", "Result": "exec-condition"}, {"result": "skipped"}
    assert timers.health(svc, None, [skip, {"result": "success"}]) == "ok"
    assert timers.health(svc, None, [skip, {"result": "failed"}]) == "fail"
    assert timers.health(svc, {"UnitFileState": "enabled"}, [skip]) == "ok"  # its timer fires


def test_a_job_s_stats_come_from_its_report_and_a_broken_one_is_left_blank(tmp_path: Path) -> None:
    (tmp_path / "watchdog.json").write_text(json.dumps({"ran_at": "t", "checks": [
        {"name": "a", "status": "ok"}, {"name": "canary", "status": "fail"}]}))
    assert timers._stats("ai-audit-watchdog", tmp_path) == {"summary": "1 ok, 0 warn, 1 fail: canary",
                                                            "link": "/audit/watchdog.json", "at": "t"}
    (tmp_path / "stranded.json").write_text("{not json")
    assert timers._stats("ai-audit-stranded", tmp_path) == {}
    assert timers._stats("ai-audit-unknown", tmp_path) == {}


@pytest.mark.parametrize("link", ["//elsewhere.example/x", "https://elsewhere.example/x", "/\\elsewhere.example/x",
                                  "/\t/elsewhere.example/x", "/\n/elsewhere.example/x"])
def test_stats_rejects_external_links_at_the_producer(tmp_path: Path, monkeypatch, link: str) -> None:
    monkeypatch.setitem(timers.STATS, "ai-audit-batch", lambda _out: {"summary": "unsafe", "link": link})
    snap = timers.collect(tmp_path, runner=_runner({"ai-audit-batch.service": {"ActiveState": "inactive"}}, {}), unit_dir=_units(tmp_path))
    assert next(u for u in snap["units"] if u["unit"] == "ai-audit-batch")["stats"] == {"summary": "unsafe"}


@pytest.mark.parametrize("link", ["/ui/runs/repo-audit-20261229164510344688", "/audit/watchdog.json", "/ui/x?a=1&b=2#c", "/"])
def test_a_link_to_a_page_of_this_site_is_kept(tmp_path: Path, monkeypatch, link: str) -> None:
    monkeypatch.setitem(timers.STATS, "ai-audit-batch", lambda _out: {"link": link})
    snap = timers.collect(tmp_path, runner=_runner({}, {}), unit_dir=_units(tmp_path))
    assert next(u for u in snap["units"] if u["unit"] == "ai-audit-batch")["stats"] == {"link": link}


def test_a_call_that_failed_leaves_the_last_snapshot_and_says_why(tmp_path: Path, monkeypatch) -> None:
    """Read as empty, it would say every timer is off; the old snapshot goes stale, which the watchdog reports."""
    (tmp_path / timers.REPORT_NAME).write_text("the last good one")
    monkeypatch.setattr(timers.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(
        cmd, 1, stdout="", stderr="Failed to connect to bus: No medium found\n"))
    with pytest.raises(subprocess.SubprocessError, match="systemctl --user .*exited 1: Failed to connect to bus"):
        timers.write(tmp_path, unit_dir=_units(tmp_path))
    assert (tmp_path / timers.REPORT_NAME).read_text() == "the last good one"


def test_the_journal_is_asked_only_for_the_messages_a_run_is_read_from() -> None:
    asked: list[list[str]] = []
    timers.runs("ai-audit-x", lambda cmd: asked.append(cmd) or "")
    assert {a.removeprefix("MESSAGE_ID=") for a in asked[0] if a.startswith("MESSAGE_ID=")} == {
        timers.MSG_STARTING, timers.MSG_JOB_DONE, timers.MSG_UNIT_FAILED, timers.MSG_SKIPPED, timers.MSG_RESOURCES}


def test_the_route_serves_the_snapshot(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(audit_api.app)
    assert client.get("/audit/timers.json").status_code == 404
    (tmp_path / timers.REPORT_NAME).write_text(json.dumps({"generated_at": "t", "run_days": 14, "units": []}))
    assert client.get("/audit/timers.json").json()["units"] == []


def test_a_run_whose_end_the_journal_lost_is_not_still_running() -> None:
    """pack-ai-code-auditor-0e33febfcd: a start with no end before the next start stayed "running"."""
    journal = "\n".join([_j(timers.MSG_STARTING, 0, "Starting x..."), _j(timers.MSG_STARTING, 500, "Starting x...")])
    rs = timers.runs("ai-audit-x", lambda _cmd: journal)
    assert [r["result"] for r in rs] == ["running", "unknown"]  # newest first: only the last one may still run


def test_a_job_paused_on_purpose_reads_paused_not_a_broken_timer(tmp_path: Path, set_limits) -> None:
    off = {"UnitFileState": "disabled"}
    svc = {"ActiveState": "inactive", "Result": "success"}
    assert timers.health(svc, off, []) == "warn"  # a timer that is off by mistake still asks for a look
    assert timers.health(svc, off, [], "paused on purpose") == "paused"
    assert timers.health(svc, {"UnitFileState": "enabled"}, [{"result": "success"}], "why") == "paused"
    assert timers.health({"ActiveState": "failed", "Result": "exit-code"}, off, [], "why") == "fail"  # never hidden
    assert timers.paused("ai-audit-wiki-refresh") is None
    set_limits({"wiki.refresh_paused": True})
    assert "wiki.refresh_paused" in timers.paused("ai-audit-wiki-refresh")
    d = tmp_path / "units"
    d.mkdir()
    (d / "ai-audit-wiki-refresh.service").write_text("[Unit]\n")
    (d / "ai-audit-wiki-refresh.timer").write_text("")
    run = _runner({"ai-audit-wiki-refresh.service": svc, "ai-audit-wiki-refresh.timer": off}, {})
    u, = timers.collect(tmp_path, runner=lambda c: "" if c[:3] == ["systemctl", "--user", "list-units"] else run(c),
                        unit_dir=d)["units"]
    assert u["health"] == "paused" and "wiki.refresh_paused" in u["paused"]


def test_an_opt_in_job_left_off_reads_paused_and_once_enabled_is_checked_like_any(tmp_path: Path) -> None:
    d = tmp_path / "units"
    d.mkdir()
    (d / "ai-audit-pack-loop-day.service").write_text("[Unit]\n")
    (d / "ai-audit-pack-loop-day.timer").write_text("")
    svc = {"ActiveState": "inactive", "Result": "success"}

    def unit(timer: dict[str, str]) -> dict:
        run = _runner({"ai-audit-pack-loop-day.service": svc, "ai-audit-pack-loop-day.timer": timer}, {})
        u, = timers.collect(tmp_path, runner=lambda c: "" if c[:3] == ["systemctl", "--user", "list-units"] else run(c),
                            unit_dir=d)["units"]
        return u

    for off in ({}, {"UnitFileState": "disabled"}):  # never installed (systemd knows no such unit), or turned off
        u = unit(off)
        assert u["health"] == "paused" and "--day-pack-loop" in u["paused"]
    assert unit({"UnitFileState": "enabled"})["health"] == "warn"  # enabled but never ran: a look, as for any timer
    assert timers.opted_out("ai-audit-rest", {"UnitFileState": "disabled"}) is None  # not opt-in: off is a fault


def test_a_cleanup_crew_never_installed_reads_paused_and_one_switched_off_is_a_fault(tmp_path: Path) -> None:
    # The checkout ships the timer files; "never installed" is systemd knowing no such unit (empty UnitFileState),
    # which reads paused. Installed and switched off (disabled) is a fault: health warn, not an opt-out.
    d = tmp_path / "units"
    d.mkdir()
    svc = {"ActiveState": "inactive", "Result": "success"}
    shown: dict[str, dict[str, str]] = {}
    for bot in timers.CREW:
        (d / f"{bot}.service").write_text("[Unit]\n")
        (d / f"{bot}.timer").write_text("")
        shown[f"{bot}.service"] = svc

    def units(timer: dict[str, str]) -> dict[str, dict]:
        for bot in timers.CREW:
            shown[f"{bot}.timer"] = timer
        run = _runner(shown, {})
        got = timers.collect(tmp_path, runner=lambda c: "" if c[:3] == ["systemctl", "--user", "list-units"] else run(c),
                             unit_dir=d)["units"]
        return {u["unit"]: u for u in got}

    for missing in ({}, {"UnitFileState": ""}):
        got = units(missing)
        for bot in timers.CREW:
            assert got[bot]["health"] == "paused" and "--cleanup-crew" in got[bot]["paused"]
    off = units({"UnitFileState": "disabled"})
    for bot in timers.CREW:
        assert off[bot]["health"] == "warn" and off[bot]["paused"] == ""


def test_a_job_that_ended_while_the_snapshot_was_read_still_has_its_next_run(tmp_path: Path) -> None:
    """systemd lists no next run while the job runs; read then, it looked like a timer that won't fire."""
    run = _runner({"ai-audit-batch.service": {"ActiveState": "inactive", "Result": "success"},
                   "ai-audit-batch.timer": {"UnitFileState": "enabled"}}, {})
    lists: list[int] = []

    def running_at_first(cmd: list[str]) -> str:
        if cmd[:3] == ["systemctl", "--user", "list-timers"]:
            lists.append(1)
            if len(lists) == 1:
                return json.dumps([{"unit": "ai-audit-batch.timer", "last": T0, "next": 0}])
        return run(cmd)

    units = timers.collect(tmp_path, runner=running_at_first, unit_dir=_units(tmp_path))["units"]
    assert next(u for u in units if u["unit"] == "ai-audit-batch")["next_run"] == "2026-12-03T17:53:20+00:00"


def test_the_spend_forecast_expects_nothing_from_a_paused_job() -> None:
    from auditor import spend_forecast

    unit = {"unit": "ai-audit-wiki-refresh", "enabled": True, "schedule": "Sun *-*-* 04:30:00",
            "next_run": "2026-12-12T20:30:00+00:00", "runs": []}
    now = spend_forecast._epoch("2026-12-11T00:00:00+00:00")
    assert spend_forecast.occurrences(unit, {}, now, 7 * 86400)
    assert spend_forecast.occurrences(unit | {"paused": "paused on purpose"}, {}, now, 7 * 86400) == []


def test_collect_refuses_a_unit_name_that_escapes_the_unit_dir(tmp_path: Path) -> None:
    # pack-ai-code-auditor-12e6c7af94: a systemd name was joined under unit_dir unchecked
    units = _units(tmp_path)
    outside = tmp_path / "outside.timer"
    outside.write_text("")

    calls: list[list[str]] = []

    def run(cmd: list[str]) -> str:
        calls.append(cmd)
        if cmd[:3] == ["systemctl", "--user", "list-units"]:
            return "../../outside.timer loaded active waiting x\n"
        if cmd[:3] == ["systemctl", "--user", "list-timers"]:
            return "[]"
        if cmd[:3] == ["systemctl", "--user", "show"]:
            return "ActiveState=inactive\nResult=success\n"
        if cmd[0] == "journalctl":
            return ""
        raise AssertionError(cmd)

    snap = timers.collect(tmp_path, runner=run, unit_dir=units)
    assert not [u["unit"] for u in snap["units"]
                if ".." in u["unit"] or "/" in u["unit"] or "outside" in u["unit"]]
    # the escaped name must never reach systemctl or journalctl either
    asked = [c for c in calls if c[:3] != ["systemctl", "--user", "list-units"]]
    assert not [c for c in asked if any("outside" in a or ".." in a for a in c)]
    assert {u["unit"] for u in snap["units"]} >= {"ai-audit-batch", "ai-audit-loop"}


def test_stats_drops_backslash_and_whitespace_protocol_relative_links(tmp_path: Path, monkeypatch) -> None:
    units = _units(tmp_path)

    def run(cmd: list[str]) -> str:
        if cmd[:3] == ["systemctl", "--user", "list-units"]:
            return "ai-audit-batch.timer loaded active waiting x\n"
        if cmd[:3] == ["systemctl", "--user", "list-timers"]:
            return "[]"
        if cmd[:3] == ["systemctl", "--user", "show"]:
            return "ActiveState=active\nResult=success\n"
        if cmd[0] == "journalctl":
            return ""
        raise AssertionError(cmd)

    for bad in ("/\\evil.example", "/\t/evil.example", "/\n/evil.example", " //evil.example", "//evil.example"):
        monkeypatch.setitem(timers.STATS, "ai-audit-batch", lambda _out, v=bad: {"link": v, "label": "x"})
        snap = timers.collect(tmp_path, runner=run, unit_dir=units)
        batch = next(u for u in snap["units"] if u["unit"] == "ai-audit-batch")
        assert "link" not in batch["stats"], bad
        assert batch["stats"]["label"] == "x"
