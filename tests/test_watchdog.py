"""Early warning (auditor/watchdog.py, #364). Each test recreates a failure that went unnoticed for days: a model
endpoint that 404'd every merge audit, semgrep refusing --config=auto with metrics off, merges the poll stopped
retrying, and a repo the poll's token can't see."""
from __future__ import annotations

import io
import json
import logging
import re
import sqlite3
import subprocess
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from auditor import static_tools, validate_circuit, watchdog
from auditor.merge_poll import fetch_branch_tip, poll_dev_tips
from auditor.merge_state import StateUnreadable
from auditor.spend_ledger import SpendLedger
from tests.repo_files import repo_files

DAY = 86400.0
T0 = datetime(2026, 11, 14, tzinfo=timezone.utc).timestamp()


# ── model ───────────────────────────────────────────────────────────────────

def test_a_stale_endpoint_fails_the_model_check_and_each_conductor_model_is_probed_once(monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_CONDUCTOR_MODEL", "anthropic/claude-opus-5-5")
    monkeypatch.setenv("AI_AUDIT_WORKER_MODEL", "anthropic/claude-opus-5-5")
    monkeypatch.setenv("AI_AUDIT_PR_REVIEW_MODEL", "xai/grok-4.7")
    probed: list[str] = []
    checks = watchdog.check_models(
        scan_probe=lambda: (False, "Anthropic probe failed at http://192.168.1.109:11434/api/generate: 404",
                            "anthropic/claude-haiku-5-5"),
        probe=lambda m: probed.append(m) or "")
    by = {c.name: c for c in checks}
    scan = by["model:scan (anthropic/claude-haiku-5-5)"]
    assert scan.status == "fail" and "404" in scan.detail and "recreate" in scan.next_step
    assert by["model:conductor+workers (anthropic/claude-opus-5-5)"].status == "ok"
    assert by["model:pr_review (xai/grok-4.7)"].detail.startswith("not probed")
    assert probed == ["claude-opus-5-5"]  # one probe per model, the provider prefix dropped


def test_a_probe_that_raises_is_a_failure_not_a_crash(monkeypatch) -> None:
    def boom() -> tuple[bool, str, str]:
        raise RuntimeError("no key")

    checks = watchdog.check_models(scan_probe=boom, probe=lambda m: "")
    assert checks[0].status == "fail" and "no key" in checks[0].detail


# ── lanes ───────────────────────────────────────────────────────────────────

def _ledger(tmp_path: Path, rows: list[tuple[float, str]]) -> Path:
    path = tmp_path / "spend.db"
    SpendLedger(path)  # the real schema
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, profile) "
                     "VALUES (?, ?, 'm', 1, 1, 0.01, '')", rows)
    conn.commit()
    conn.close()
    return path


def test_a_lane_that_stops_is_flagged_until_it_spends_again(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", raising=False)
    # Merge audits every few hours for a week, then nothing: the 2026-11-22 endpoint break.
    rows = [(T0 + h * 3600, "audit") for h in range(0, 7 * 24, 5)]
    db = _ledger(tmp_path, rows)
    stop = rows[-1][0]

    def failing(now: float) -> list[str]:
        return [c.name for c in watchdog.check_lanes(ledger_path=db, now=now) if c.status == "fail"]

    assert failing(stop + 12 * 3600) == []           # under a day: not yet
    assert failing(stop + 1.5 * DAY) == ["lanes:audit"]
    assert failing(stop + 9 * DAY) == ["lanes:audit"]  # still flagged once its busy week has aged out
    [gone] = [c for c in watchdog.check_lanes(ledger_path=db, now=stop + 30.5 * DAY) if c.name == "lanes:audit"]
    assert gone.status == "ok" and "no longer watched" in gone.detail
    (tmp_path / "again").mkdir()
    spent_again = _ledger(tmp_path / "again", [*rows, (stop + 3 * DAY, "audit")])
    # pack-ai-code-auditor-0e78205333: the one aggregate "lanes" check, and ok (it is also how a missing or
    # unreadable ledger reports, as warn or fail)
    assert [(c.name, c.status) for c in watchdog.check_lanes(ledger_path=spent_again, now=stop + 3.2 * DAY)] == [
        ("lanes", "ok")]


def test_a_nightly_lane_that_skips_a_night_is_not_flagged_but_two_quiet_days_past_its_usual_gap_are(
        tmp_path: Path) -> None:
    nights = [T0 + d * DAY for d in (0, 1, 2, 4, 5, 6)]  # one skipped night: its usual gap is 2 days
    db = _ledger(tmp_path, [(t, "audit_batch") for t in nights])
    quiet = [c for c in watchdog.check_lanes(ledger_path=db, now=nights[-1] + 1.8 * DAY) if c.status == "fail"]
    assert quiet == []
    late = [c for c in watchdog.check_lanes(ledger_path=db, now=nights[-1] + 2.5 * DAY) if c.status == "fail"]
    assert [c.name for c in late] == ["lanes:audit_batch"] and "48h" in late[0].detail


def test_campaign_lanes_and_lanes_active_on_too_few_days_are_not_flagged(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", "eval")
    rows = [(T0 + d * DAY, "eval") for d in range(5)] + [(T0 + d * DAY, "ask") for d in (0, 1)]
    db = _ledger(tmp_path, rows)
    (ok,) = watchdog.check_lanes(ledger_path=db, now=T0 + 7.5 * DAY)
    assert ok.status == "ok" and ok.detail.startswith("1 lane(s) spent")  # eval isn't watched, so isn't counted


def test_a_cleanup_crew_lane_with_nothing_to_do_is_not_flagged(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", raising=False)
    db = _ledger(tmp_path, [(T0 + d * DAY, lane) for d in range(5) for lane in ("pr_scanner", "issues_audit")])
    assert [c.status for c in watchdog.check_lanes(ledger_path=db, now=T0 + 7 * DAY)] == ["ok"]


def test_another_profiles_spend_does_not_count(tmp_path: Path, monkeypatch) -> None:
    db = _ledger(tmp_path, [(T0 + d * DAY, "audit") for d in range(5)])
    conn = sqlite3.connect(db)
    conn.execute("UPDATE spend SET profile = 'client'")
    conn.commit()
    conn.close()
    assert [c.status for c in watchdog.check_lanes(ledger_path=db, now=T0 + 7 * DAY)] == ["ok"]


# ── retries and the poll ───────────────────────────────────────────────────

def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def test_merges_the_poll_stopped_retrying_fail_and_old_ones_warn(tmp_path: Path, monkeypatch) -> None:
    now = T0 + 10 * DAY
    state = tmp_path / "state.json"
    err = "the model couldn't review 15 of the 15 changed file(s)"
    state.write_text(json.dumps({"repos": {}, "pending": {
        "argus-lens": {"before": "a", "after": "b", "attempts": 3, "error": err, "first_failed_at": _iso(now - DAY)},
        "argus-cull": {"before": "c", "after": "d", "attempts": 1, "error": err,
                       "first_failed_at": _iso(now - 3 * DAY)},
        "argus-echo": {"before": "e", "after": "f", "attempts": 1, "error": err, "first_failed_at": _iso(now - 3600)},
    }}))
    by = {c.name: c for c in watchdog.check_retries(state_path=state, now=now)}
    assert by["retries:exhausted"].status == "fail"
    assert "argus-lens" in by["retries:exhausted"].detail and err in by["retries:exhausted"].detail
    assert by["retries:old"].status == "warn" and "argus-cull" in by["retries:old"].detail
    assert "argus-echo" not in json.dumps([c.detail for c in by.values()])


def test_a_repo_the_poll_cannot_read_is_remembered_and_fails_after_a_day(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    monkeypatch.setattr("auditor.merge_poll.time.sleep", lambda _s: None)
    state, mirrors = tmp_path / "state.json", tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n"
                       "  - name: argus-lens\n    url: https://github.com/smk762/argus-lens.git\n    path: /x\n"
                       "  - name: dragonhound-site\n    url: https://github.com/smk762/dragonhound-site.git\n"
                       "    path: /y\n", encoding="utf-8")

    def tip(slug: str, branch: str, **kw) -> str:
        if slug.endswith("dragonhound-site"):
            raise RuntimeError("GitHub 404 for smk762/dragonhound-site on dev, main, master: GITHUB_TOKEN can't see "
                               "the repo")
        return "a" * 40

    with patch("auditor.merge_poll.fetch_branch_tip", side_effect=tip):
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})
        first = json.loads(state.read_text())["repos"]["dragonhound-site"]["failing_since"]
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})
    repos = json.loads(state.read_text())["repos"]
    assert repos["dragonhound-site"]["failing_since"] == first  # the first failure is kept, not the latest
    assert "error" not in repos["argus-lens"]
    since = datetime.fromisoformat(first).timestamp()
    assert watchdog.check_poll(state_path=state, now=since + 3600)[0].status == "warn"
    [late] = watchdog.check_poll(state_path=state, now=since + 25 * 3600)
    assert late.status == "fail" and "dragonhound-site" in late.detail and "GITHUB_TOKEN" in late.next_step

    with patch("auditor.merge_poll.fetch_branch_tip", return_value="b" * 40):
        poll_dev_tips(mirrors_path=mirrors, state_path=state, dispatch=lambda ev: {"accepted": True})
    assert "failing_since" not in json.loads(state.read_text())["repos"]["dragonhound-site"]


def test_a_404_on_every_branch_names_the_token_not_master() -> None:
    def not_found(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}'))

    with patch("auditor.merge_poll.urllib.request.urlopen", side_effect=not_found), \
            pytest.raises(RuntimeError) as err:
        fetch_branch_tip("smk762/dragonhound-site", "dev", token="t")
    assert "on dev, main, master" in str(err.value) and "can't see the repo" in str(err.value)


# ── canary ──────────────────────────────────────────────────────────────────

def test_semgrep_refusing_auto_config_fails_the_canary_with_its_own_error(monkeypatch) -> None:
    def refused(repo: str, targets: list[str]) -> list:
        logging.getLogger(static_tools.__name__).warning(
            "semgrep failed (exit 2) for %s; its findings are missing from this scan: %s", repo,
            "[ERROR]: Cannot create auto config when metrics are off.")
        return []

    monkeypatch.setattr(static_tools, "_run_semgrep", refused)
    checks = watchdog.check_canary(which=lambda tool: "/usr/bin/semgrep" if tool == "semgrep" else None)
    by = {c.name: c for c in checks}
    assert by["canary:semgrep"].status == "fail" and "metrics are off" in by["canary:semgrep"].detail
    assert by["canary:bandit"].status == "warn" and "not installed" in by["canary:bandit"].detail


def test_a_scanner_that_flags_the_canary_passes(monkeypatch) -> None:
    seen: list[str] = []

    def flags(repo: str, targets: list[str]) -> list:
        seen.append(Path(targets[0]).read_text())
        return ["finding"]

    monkeypatch.setattr(static_tools, "_run_semgrep", flags)
    [c] = [c for c in watchdog.check_canary(which=lambda t: "/x" if t == "semgrep" else None)
           if c.name == "canary:semgrep"]
    assert c.status == "ok" and "shell=True" in seen[0] and "eval(" in seen[0]


def test_the_canary_failure_remediation_does_not_ask_for_shell_true(monkeypatch) -> None:
    """pack-ai-code-auditor-716fb70c0f: the canary checks that the scanners flag shell=True, so its failure
    must not tell operators to reproduce with shell=True."""
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda repo, targets: [])
    [c] = [c for c in watchdog.check_canary(which=lambda t: "/x" if t == "semgrep" else None)
           if c.name == "canary:semgrep"]
    assert c.status == "fail"
    assert "shell=True" not in c.next_step and "shell=True" not in c.step
    assert "semgrep" in c.next_step and "rule config" in c.next_step


# ── the container ──────────────────────────────────────────────────────────

def test_the_container_checks_are_named_for_it_and_an_old_image_says_rebuild() -> None:
    report = {"checks": [{"name": "canary:semgrep", "status": "fail", "detail": "flagged nothing", "next_step": "x"}]}
    ok = watchdog.check_container("audit-api", runner=lambda cmd: subprocess.CompletedProcess(
        cmd, 1, stdout=json.dumps(report), stderr=""))
    assert [(c.name, c.status) for c in ok] == [("audit-api: canary:semgrep", "fail")]
    old = watchdog.check_container("audit-api", runner=lambda cmd: subprocess.CompletedProcess(
        cmd, 2, stdout="", stderr="ai-audit: error: argument command: invalid choice: 'watchdog'"))
    assert old[0].name == "audit-api: reachable" and "--build" in old[0].next_step

    def down(cmd: list[str]) -> subprocess.CompletedProcess:
        raise FileNotFoundError("docker")

    assert watchdog.check_container("audit-api", runner=down)[0].status == "fail"


def test_every_hint_to_start_a_container_builds_its_image() -> None:
    """The compose file's command may need a newer image than the one on the host, which then doesn't start."""
    files = [f for f in repo_files("*.py", "*.md", "*.sh", "*.yaml", "*.yml", "*.ts", "*.tsx", "*.service") if "tests" not in f.parts]
    told = {f: f.read_text(encoding="utf-8", errors="replace") for f in files}
    assert sum("compose up -d --build" in text for text in told.values()) >= 5
    assert not [str(f) for f, text in told.items() if re.search(r"compose up -d(?! --build)", text)]


@pytest.mark.parametrize(("code", "stdout"), [
    (1, '{"error": "settings failed to load"}'),
    (0, '{"checks": []}'),
    (0, "[]"),
    (0, '{"checks": [{"detail": "no name or status"}]}'),
    (0, '{"checks": 5}'),  # pack-ai-code-auditor-0cb293d98f: a non-list raised TypeError out of the run
    (0, '{"checks": true}'),
], ids=["error_object", "empty_checks", "not_an_object", "malformed_entry", "checks_a_number", "checks_true"])
def test_a_container_payload_with_no_usable_checks_fails(code: int, stdout: str) -> None:
    got = watchdog.check_container("audit-api", runner=lambda cmd: subprocess.CompletedProcess(
        cmd, code, stdout=stdout, stderr=""))
    fails = [c for c in got if c.status == "fail" and c.name == "audit-api: reachable"]
    assert fails and f"exit {code}" in fails[0].detail, got
    if "error" in stdout:
        assert "settings failed to load" in fails[0].detail


def test_the_container_runs_only_its_checks_without_alerting_or_recursing() -> None:
    cmds: list[list[str]] = []
    watchdog.check_container("audit-api", runner=lambda c: cmds.append(c) or subprocess.CompletedProcess(
        c, 0, stdout='{"checks": []}', stderr=""))
    assert cmds[0][:3] == ["docker", "exec", "audit-api"]
    assert {"--no-alert", "--no-container", "--json"} <= set(cmds[0]) and "model,canary" in cmds[0]


# ── alerting ────────────────────────────────────────────────────────────────

def test_a_failure_alerts_once_a_day_per_reason_and_a_recovery_once(tmp_path: Path) -> None:
    sent: list[dict] = []
    fail = watchdog.Check("lanes:audit", "fail", "nothing since 11-21")
    assert watchdog.alert([fail], tmp_path, notify=sent.append, now=T0)["sent"] == ["lanes:audit"]
    assert watchdog.alert([fail], tmp_path, notify=sent.append, now=T0 + 3600)["sent"] == []
    changed = watchdog.Check("lanes:audit", "fail", "nothing since 11-20")
    assert watchdog.alert([changed], tmp_path, notify=sent.append, now=T0 + 7200)["sent"] == ["lanes:audit"]
    assert watchdog.alert([changed], tmp_path, notify=sent.append, now=T0 + 7200 + DAY)["sent"] == ["lanes:audit"]
    ok = watchdog.Check("lanes", "ok", "none went quiet")
    assert watchdog.alert([ok], tmp_path, notify=sent.append, now=T0 + 2 * DAY + 7200)["recovered"] == ["lanes:audit"]
    assert watchdog.alert([ok], tmp_path, notify=sent.append, now=T0 + 3 * DAY)["recovered"] == []
    assert len(sent) == 4 and "FAIL lanes:audit" in sent[0]["summary"] and "cleared" in sent[-1]["summary"]


def test_an_unreachable_container_or_an_only_run_never_clears_other_failures(tmp_path: Path) -> None:
    sent: list[dict] = []
    watchdog.alert([watchdog.Check("audit-api: canary:semgrep", "fail", "flagged nothing"),
                    watchdog.Check("retries:exhausted", "fail", "17 merges")], tmp_path, notify=sent.append, now=T0)
    res = watchdog.alert([watchdog.Check("audit-api: reachable", "fail", "exit 1"),
                          watchdog.Check("model:scan (x)", "ok", "ok")], tmp_path, notify=sent.append, now=T0 + 60)
    assert res["recovered"] == [] and res["sent"] == ["audit-api: reachable"]


def _broken(path: Path) -> Path:
    path.write_text("not what it should be", encoding="utf-8")
    return path


def _merges(at: float, **kw: object) -> list[watchdog.Check]:
    return watchdog.check_merges(report={"at": datetime.fromtimestamp(at, timezone.utc).isoformat(), **kw}, now=T0)


def _circuits(out: Path, text: str) -> list[watchdog.Check]:
    out.mkdir(exist_ok=True)
    (out / validate_circuit.STATE_NAME).write_text(text, encoding="utf-8")
    return watchdog.check_circuits(output_dir=out)


# held failure → the check that couldn't look, and the one that looked and found it gone
UNREAD = {
    "lanes: no ledger": ("lanes:audit", lambda d: watchdog.check_lanes(ledger_path=d / "none.db", now=T0),
                         lambda d: watchdog.check_lanes(ledger_path=_ledger(d, []), now=T0)),
    "lanes: unreadable ledger": ("lanes:audit", lambda d: watchdog.check_lanes(ledger_path=_broken(d / "bad.db"), now=T0),
                                 lambda d: watchdog.check_lanes(ledger_path=_ledger(d, []), now=T0)),
    "spend: no ledger": ("spend:xai:stopped", lambda d: watchdog.check_spend(ledger_path=d / "none.db", now=T0),
                         lambda d: watchdog.check_spend(ledger_path=_ledger(d, []), now=T0)),
    "spend: unreadable ledger": ("spend:xai:stopped",
                                 lambda d: watchdog.check_spend(ledger_path=_broken(d / "bad.db"), now=T0),
                                 lambda d: watchdog.check_spend(ledger_path=_ledger(d, []), now=T0)),
    "merges: stale": ("merges:identity_unlogged", lambda d: _merges(T0 - 3 * DAY), lambda d: _merges(T0)),
    "merges: no report": ("merges:identity_unlogged", lambda d: watchdog.check_merges(report={}, now=T0),
                          lambda d: _merges(T0)),
    "merges: a repo not read": ("merges:identity_unlogged", lambda d: _merges(T0, errors=["demo"]), lambda d: _merges(T0)),
    "retries: no state": ("retries:exhausted", lambda d: watchdog.check_retries(state_path=d / "none.json", now=T0),
                          lambda d: watchdog.check_retries(state_path=_state(d), now=T0)),
    "poll: no state": ("poll", lambda d: watchdog.check_poll(state_path=d / "none.json", now=T0),
                       lambda d: watchdog.check_poll(state_path=_state(d), now=T0)),
    "canary: uninstalled": ("canary:semgrep", lambda d: watchdog.check_canary(which=lambda tool: None),
                            lambda d: [watchdog.Check("canary:semgrep", "ok", "flagged the canary")]),
    "circuits: unreadable": ("circuits:demo", lambda d: _circuits(d, "{"), lambda d: _circuits(d, "{}")),
}


def _state(d: Path) -> Path:
    path = d / "poll.json"
    path.write_text(json.dumps({"repos": {"demo": {"sha": "a" * 40}}, "pending": {}}), encoding="utf-8")
    return path


@pytest.mark.parametrize("case", UNREAD)
def test_a_check_that_could_not_look_clears_nothing_and_a_real_recovery_still_clears(tmp_path: Path, case: str) -> None:
    held, blind, looked = UNREAD[case]
    sent: list[dict] = []
    failing = watchdog.Check(held, "fail", "as before")
    watchdog.alert([failing], tmp_path, notify=sent.append, now=T0)
    assert watchdog.alert(blind(tmp_path), tmp_path, notify=sent.append, now=T0 + 60)["recovered"] == []
    # it was never forgotten either: the same failure seen again is no new alert
    assert watchdog.alert([failing], tmp_path, notify=sent.append, now=T0 + 120)["sent"] == []
    watchdog.alert(blind(tmp_path), tmp_path, notify=sent.append, now=T0 + 180)
    assert held in watchdog.alert(looked(tmp_path), tmp_path, notify=sent.append, now=T0 + 240)["recovered"]


@pytest.mark.parametrize(("key", "held", "fine"), [
    ("services", "services:db", "services:db"), ("jobs", "jobs:ai-audit-rest", "jobs"),
    ("suspensions", "suspension:overdue:s1", "suspension")])
def test_a_crashed_check_clears_nothing(tmp_path: Path, monkeypatch, key: str, held: str, fine: str) -> None:
    def run(now: float, runner) -> dict[str, list[str]]:
        monkeypatch.setitem(watchdog.RUNNERS, key, runner)
        return watchdog.alert(watchdog.run_checks([key]), tmp_path, notify=lambda s: None, now=now)

    def crash() -> list[watchdog.Check]:
        raise RuntimeError("boom")

    assert run(T0, lambda: [watchdog.Check(held, "fail", "down")])["sent"] == [held]
    assert run(T0 + 60, crash) == {"sent": [key], "recovered": [], "notices": []}
    assert run(T0 + 120, lambda: [watchdog.Check(fine, "ok", "up")])["recovered"] == sorted([held, key])


@pytest.mark.parametrize("check", [watchdog.check_retries, watchdog.check_poll])
def test_a_poll_state_that_cannot_be_read_is_not_all_clear(tmp_path: Path, check) -> None:
    with pytest.raises(StateUnreadable):  # run_checks reports it as a failure that clears nothing
        check(state_path=_broken(tmp_path / "poll.json"), now=T0)


def test_a_check_that_crashed_in_the_container_clears_nothing(tmp_path: Path) -> None:
    def alert(now: float, **row: object) -> dict[str, list[str]]:
        out = json.dumps({"checks": [row]})
        checks = watchdog.check_container("audit-api", runner=lambda c: subprocess.CompletedProcess(c, 0, out, ""))
        return watchdog.alert(checks, tmp_path, notify=lambda s: None, now=now)

    held = "audit-api: canary:semgrep"
    assert alert(T0, name="canary:semgrep", status="fail")["sent"] == [held]
    assert alert(T0 + 60, name="canary", status="fail", detail="the check crashed", unread=True)["recovered"] == []
    assert held in alert(T0 + 120, name="canary:semgrep", status="ok")["recovered"]


def test_a_webhook_that_fails_leaves_the_alert_to_be_sent_next_run(tmp_path: Path) -> None:
    def broken(status: dict) -> None:
        raise OSError("webhook down")

    fail = watchdog.Check("poll", "fail", "dragonhound-site 404")
    assert watchdog.alert([fail], tmp_path, notify=broken, now=T0)["sent"] == []
    assert watchdog.alert([fail], tmp_path, notify=lambda s: None, now=T0 + 60)["sent"] == ["poll"]


def test_an_alert_no_target_took_is_sent_again_and_one_some_took_is_not(tmp_path: Path) -> None:
    """``notify_extra_targets`` never raises: it answers one result per target, and none without a target."""
    down, took = {"sent": False, "status_code": 503}, {"sent": True, "status_code": 200}
    fail, ok = watchdog.Check("poll", "fail", "dragonhound-site 404"), watchdog.Check("poll", "ok", "fine")
    note = watchdog.Check("keys:gemini", "warn", "shared key", alert_key="shared")
    nothing = {"sent": [], "recovered": [], "notices": []}

    def alert(checks: list[watchdog.Check], at: float, *results: dict) -> dict[str, list[str]]:
        return watchdog.alert(checks, tmp_path, notify=lambda s: list(results), now=T0 + at)

    assert alert([fail, note], 0, down, down) == nothing
    assert alert([fail, note], 60, took, down) == {"sent": ["poll"], "recovered": [], "notices": ["keys:gemini"]}
    assert alert([fail, note], 120, took, took) == nothing  # one target has it: not sent to that one again
    assert alert([ok, note], 180, down) == nothing
    assert alert([ok, note], 240, took)["recovered"] == ["poll"]


def test_an_alert_with_no_target_configured_is_not_retried(tmp_path: Path) -> None:
    fail, asked = watchdog.Check("poll", "fail", "dragonhound-site 404"), []
    for at in (0, 60):
        watchdog.alert([fail], tmp_path, notify=lambda s: asked.append(s) or [], now=T0 + at)
    assert len(asked) == 1


def test_a_crashing_check_is_reported_and_the_rest_still_run(monkeypatch) -> None:
    def boom() -> list:
        raise ValueError("bad state")

    monkeypatch.setitem(watchdog.RUNNERS, "retries", boom)
    monkeypatch.setitem(watchdog.RUNNERS, "poll", lambda: [watchdog.Check("poll", "ok", "fine")])
    checks = watchdog.run_checks(["retries", "poll"])
    assert [(c.name, c.status) for c in checks] == [("retries", "fail"), ("poll", "ok")]


def test_the_report_route_serves_the_last_run(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import api_app

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    client = TestClient(api_app.app)
    assert client.get("/audit/watchdog.json").status_code == 404
    watchdog.write_report([watchdog.Check("poll", "ok", "fine")], tmp_path)
    body = client.get("/audit/watchdog.json").json()
    assert body["checks"] == [{"name": "poll", "status": "ok", "detail": "fine", "next_step": "", "alert_key": "",
                               "affects": [], "commands": [], "since": ""}]


def test_the_timer_runs_hourly_and_the_installer_enables_it() -> None:
    root = Path(__file__).resolve().parents[1]
    assert "OnCalendar=hourly" in (root / "contrib/systemd/user/ai-audit-watchdog.timer").read_text()
    assert "ai-audit watchdog" in (root / "contrib/systemd/user/ai-audit-watchdog.service").read_text()
    installer = (root / "scripts/install_overnight_timers.sh").read_text()
    assert installer.count("ai-audit-watchdog.timer") >= 3  # copied, enabled, listed


def test_a_missing_branch_is_never_answered_with_another_branchs_tip() -> None:
    """pack-ai-code-auditor-e510e0562b: a 404 on dev returned main's sha as if it were dev's tip."""
    def only_main(req, timeout=None):
        if req.full_url.endswith("/heads/main"):
            return io.BytesIO(json.dumps({"object": {"sha": "e" * 40}}).encode())
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"message":"Not Found"}'))

    with patch("auditor.merge_poll.urllib.request.urlopen", side_effect=only_main), \
            pytest.raises(RuntimeError) as err:
        fetch_branch_tip("smk762/x", "dev", token="t")
    assert "no dev branch" in str(err.value)


# ── spend per provider and prices (#501) ───────────────────────────────────

def _at(day: int, hour: float = 12.0) -> float:
    """A UTC timestamp in November 2026: the budget month Nov 1 – Dec 1."""
    return datetime(2026, 11, day, tzinfo=timezone.utc).timestamp() + hour * 3600


NOW = _at(24)


@pytest.fixture
def lim(tmp_path: Path, monkeypatch):
    """A limits file of the test's own, so a threshold comes from limits.yaml and not from this host's values."""
    from auditor import limits

    def write(gemini_usd: float = 30, **watch: float) -> None:
        body = {"spend": {"total_usd": 1000, "providers": {"gemini_usd": gemini_usd, "xai_usd": 30, "openai_usd": 10}},
                "watchdog": {"provider_quiet_hours": 24, "provider_active_days": 3, "jump_factor": 3,
                             "jump_floor_usd": 10, "cap_margin_pct": 10, "price_change_notice_days": 14, **watch}}
        p = tmp_path / "limits.yaml"
        p.write_text(json.dumps(body), encoding="utf-8")  # JSON is YAML
        monkeypatch.setattr(limits, "SHARED", p)
        limits._cache = None

    write()
    monkeypatch.delenv("AI_AUDIT_WATCHDOG_QUIET_IGNORE", raising=False)
    yield write
    limits._cache = None


def _spend(tmp_path: Path, rows: list[tuple[float, str, str, float]], name: str = "spend.db") -> Path:
    """A ledger with the real schema and (ts, lane, model, usd) rows, in another profile than the default too:
    one account pays for every profile."""
    path = tmp_path / name
    SpendLedger(path)
    conn = sqlite3.connect(path)
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, profile) "
                     "VALUES (?, ?, ?, 1, 1, ?, 'client')", rows)
    conn.commit()
    conn.close()
    return path


def _fails(checks: list[watchdog.Check]) -> dict[str, watchdog.Check]:
    return {c.name: c for c in checks if c.status == "fail"}


def test_a_provider_that_stops_spending_is_flagged_but_a_campaign_or_no_history_is_not(tmp_path: Path, lim) -> None:
    # Grok in the council every 6h for a week, then nothing: a revoked key.
    rows = [(_at(10) + h * 3600, "council", "xai/grok-4.7", 0.05) for h in range(0, 7 * 24, 6)]
    stop = rows[-1][0]
    db = _spend(tmp_path, rows)
    assert _fails(watchdog.check_spend(ledger_path=db, now=stop + 12 * 3600)) == {}
    gone = _fails(watchdog.check_spend(ledger_path=db, now=stop + 1.5 * DAY))
    assert list(gone) == ["spend:xai:stopped"] and "XAI_API_KEY" in gone["spend:xai:stopped"].next_step
    # The same spend in a campaign lane (an eval) is expected to stop.
    evals = _spend(tmp_path, [(t, "eval", m, c) for t, _lane, m, c in rows], "eval.db")
    assert _fails(watchdog.check_spend(ledger_path=evals, now=stop + 1.5 * DAY)) == {}
    # No history at all: nothing expected, nothing flagged.
    empty = _spend(tmp_path, [], "empty.db")
    assert [(c.name, c.status) for c in watchdog.check_spend(ledger_path=empty, now=NOW)] == [("spend", "ok")]


def test_a_jump_over_the_factor_and_the_floor_fails_once_a_day_not_per_figure(tmp_path: Path, lim) -> None:
    week = [(_at(d), "council", "gemini/gemini-3.8-flash", 1.0) for d in range(16, 23)]  # $1/day
    db = _spend(tmp_path, [*week, (NOW - 3600, "council", "gemini/gemini-3.8-flash", 20.0)])
    jump = _fails(watchdog.check_spend(ledger_path=db, now=NOW))["spend:gemini:jump"]
    assert "$20.00 in the last 24h" in jump.detail and "20.0x" in jump.detail and jump.alert_key == "jump"
    # The figure grows by the next hour; the alert isn't sent again for it.
    sent: list[dict] = []
    assert watchdog.alert([jump], tmp_path, notify=sent.append, now=NOW)["sent"] == ["spend:gemini:jump"]
    later = watchdog.Check(jump.name, "fail", jump.detail.replace("$20.00", "$23.00"), alert_key="jump")
    assert watchdog.alert([later], tmp_path, notify=sent.append, now=NOW + 3600)["sent"] == []
    assert len(sent) == 1


def test_a_jump_below_the_floor_or_with_no_history_stays_quiet(tmp_path: Path, lim) -> None:
    week = [(_at(d), "council", "gemini/gemini-3.8-flash", 1.0) for d in range(16, 23)]
    small = _spend(tmp_path, [*week, (NOW - 3600, "council", "gemini/gemini-3.8-flash", 8.0)])  # 8x, under $10
    assert "spend:gemini:jump" not in _fails(watchdog.check_spend(ledger_path=small, now=NOW))
    first = _spend(tmp_path, [(NOW - 3600, "council", "xai/grok-4.7", 25.0)], "first.db")  # no week before it
    assert "spend:xai:jump" not in _fails(watchdog.check_spend(ledger_path=first, now=NOW))


def test_the_jump_thresholds_come_from_limits_yaml(tmp_path: Path, lim) -> None:
    week = [(_at(d), "council", "gemini/gemini-3.8-flash", 1.0) for d in range(16, 23)]
    db = _spend(tmp_path, [*week, (NOW - 3600, "council", "gemini/gemini-3.8-flash", 8.0)])
    lim(jump_floor_usd=5)
    assert "spend:gemini:jump" in _fails(watchdog.check_spend(ledger_path=db, now=NOW))
    lim(jump_floor_usd=5, jump_factor=10)
    assert "spend:gemini:jump" not in _fails(watchdog.check_spend(ledger_path=db, now=NOW))


def test_a_provider_heading_for_its_cap_fails_and_one_well_under_it_does_not(tmp_path: Path, lim) -> None:
    # $1/day all month: $23 spent by the 24th, ~$29 by the Dec 1 reset at the 7-day burn: within 10% of $30.
    db = _spend(tmp_path, [(_at(d), "council", "gemini/gemini-3.8-flash", 1.0) for d in range(1, 24)])
    cap = _fails(watchdog.check_spend(ledger_path=db, now=NOW))["spend:gemini:cap"]
    assert "$23.00 of its $30.00 cap (spend.providers.gemini_usd)" in cap.detail and cap.alert_key == "near"
    assert "within 10% of the cap" in cap.detail
    lim(cap_margin_pct=0)  # the margin comes from limits.yaml: at 0% only reaching the cap counts
    assert "spend:gemini:cap" not in _fails(watchdog.check_spend(ledger_path=db, now=NOW))
    lim(gemini_usd=100)
    assert "spend:gemini:cap" not in _fails(watchdog.check_spend(ledger_path=db, now=NOW))
    over = _spend(tmp_path, [(_at(20), "council", "gemini/gemini-3.8-flash", 120.0)], "over.db")
    assert _fails(watchdog.check_spend(ledger_path=over, now=NOW))["spend:gemini:cap"].alert_key == "over"


def test_the_cap_forecast_does_not_count_today_twice(tmp_path: Path, lim) -> None:
    """At noon the month holds today's spend already: half a day and six whole ones are left to the Dec 1 reset."""
    rows = [(_at(d), "council", "gemini/gemini-3.8-flash", 1.0) for d in range(1, 25)]
    db = _spend(tmp_path, rows)
    noon = _at(24) + 60
    left = (datetime(2026, 12, 1).timestamp() - noon) / 86400
    assert 6 < left < 7
    lim(gemini_usd=24 + 7, cap_margin_pct=0)  # $24 and a full day for the 24th again would reach it
    assert "spend:gemini:cap" not in _fails(watchdog.check_spend(ledger_path=db, now=noon))
    lim(gemini_usd=24 + 6, cap_margin_pct=0)
    cap = _fails(watchdog.check_spend(ledger_path=db, now=noon))["spend:gemini:cap"]
    assert f"it heads for ${24 + left:.2f} by the 2026-12-01 reset" in cap.detail


def test_recorded_credit_that_runs_out_before_the_reset_fails(tmp_path: Path, lim) -> None:
    db = _spend(tmp_path, [(_at(d), "council", "xai/grok-4.7", 1.0) for d in range(10, 24)])
    SpendLedger(db).record_credit("xai", 5.0, ts=_at(20, 0))
    credit = _fails(watchdog.check_spend(ledger_path=db, now=NOW))["spend:xai:credit"]
    assert "credit ~$1.00 left ($5.00 read 2026-11-20, $4.00 spent since)" in credit.detail
    SpendLedger(db).record_credit("xai", 500.0, ts=_at(23, 18))
    assert "spend:xai:credit" not in _fails(watchdog.check_spend(ledger_path=db, now=NOW))


def test_an_unpriced_model_used_or_configured_is_a_notice_naming_it(tmp_path: Path, lim) -> None:
    db = _spend(tmp_path, [(NOW - DAY, "council", "xai/grok-9-mystery", 0.5),
                           (NOW - DAY, "audit", "claude-opus-5-5-20261201", 0.5),  # a dated alias is priced
                           (NOW - DAY, "audit", "anthropic/claude-haiku-5-5", 0.1)])
    checks = watchdog.check_prices(ledger_path=db, now=NOW, configured=lambda: [
        ("scan (openai)", "gpt-9", True), ("pack loop opus", "claude-opus-5-5", True)])
    by = {c.name: c for c in checks}
    assert sorted(by) == ["prices:gpt-9", "prices:xai/grok-9-mystery"]
    assert all(c.status == "warn" and c.alert_key == "unpriced" for c in checks)
    assert "1 ledger row(s)" in by["prices:xai/grok-9-mystery"].detail
    assert "configured in scan (openai)" in by["prices:gpt-9"].detail
    # A notice is sent once, not daily, and forgotten without a "cleared" message once priced.
    sent: list[dict] = []
    assert watchdog.alert(checks, tmp_path, notify=sent.append, now=NOW)["notices"] == sorted(by)
    assert watchdog.alert(checks, tmp_path, notify=sent.append, now=NOW + 2 * DAY)["notices"] == []
    ok = [watchdog.Check("prices", "ok", "all priced")]
    assert watchdog.alert(ok, tmp_path, notify=sent.append, now=NOW + 3 * DAY) == {
        "sent": [], "recovered": [], "notices": []}
    assert len(sent) == 1 and "NOTE prices:gpt-9" in sent[0]["summary"]
    assert [c.status for c in watchdog.check_prices(ledger_path=db, now=NOW, configured=lambda: [])] == ["warn"]


def test_a_model_only_an_agent_id_names_is_a_notice_too(tmp_path: Path, lim, monkeypatch) -> None:
    """An interactive agent's spend is in no ledger row: its model is seen through its agent id, from the token
    store and the action log, and flagged when PRICES has no rate for it. No price is added."""
    from auditor import action_log, agent_tokens

    agent_tokens.add("grok-cli:grok-4", "work")
    agent_tokens.add("claude-code:claude-opus-5.5", "work")  # priced: no notice
    when = datetime.fromtimestamp(NOW - DAY, timezone.utc)
    action_log.append({"at": when.isoformat(timespec="seconds"), "caller": "agent:mystery-cli:mystery-7",
                       "method": "POST", "route": "/audit/packs/{pack_id}/status", "status": 200})
    action_log.append({"at": datetime.fromtimestamp(NOW - 40 * DAY, timezone.utc).isoformat(timespec="seconds"),
                       "caller": "agent:old-cli:old-1", "method": "POST", "route": "/x", "status": 200})
    checks = watchdog.check_prices(ledger_path=tmp_path / "none.db", now=NOW, configured=lambda: [])
    by = {c.name: c for c in checks}
    assert sorted(by) == ["prices:grok-4", "prices:mystery-7"]  # older than 30 days: not in use
    assert "named by agent token grok-cli:grok-4" in by["prices:grok-4"].detail
    assert "named by requests by mystery-cli:mystery-7" in by["prices:mystery-7"].detail
    assert all(c.status == "warn" and c.alert_key == "unpriced" for c in checks)
    from auditor.spend_ledger import is_priced

    assert not is_priced("grok-4")


def test_an_unreadable_action_log_still_returns_token_store_models(monkeypatch, caplog) -> None:
    """A source that can't be read yields nothing; the token store still counts (agent_models)."""
    from auditor import action_log, agent_tokens

    agent_tokens.add("grok-cli:grok-4", "work")

    def boom(*_a, **_k):
        raise OSError("permission denied")

    monkeypatch.setattr(action_log, "read", boom)
    with caplog.at_level(logging.INFO, logger="auditor.watchdog"):
        got = watchdog.agent_models(NOW)
    assert got == [("agent token grok-cli:grok-4", "grok-4")]
    assert "prices: action log unreadable" in caplog.text


def test_a_price_change_is_reminded_only_within_its_notice_window(tmp_path: Path, lim) -> None:
    def changes(day: datetime) -> list[watchdog.Check]:
        return [c for c in watchdog.check_prices(ledger_path=tmp_path / "none.db", now=day.timestamp(),
                                                 configured=lambda: []) if c.name.startswith("prices:change")]

    assert changes(datetime(2026, 12, 17, 12)) == []  # 15 days before
    [note] = changes(datetime(2026, 12, 18, 12))
    assert note.name == "prices:change:gemini-3.8-flash:2027-01-01" and note.status == "warn"
    assert "from $0.75/$3.75 to $1.50/$7.50 per 1M tokens (input/output) on 2027-01-01, in 14 day(s)" in note.detail
    assert changes(datetime(2027, 1, 2, 12)) == []  # past
    lim(price_change_notice_days=30)
    assert len(changes(datetime(2026, 12, 7, 12))) == 1


def test_every_configured_default_model_is_priced(monkeypatch) -> None:
    from auditor import job_models
    from auditor.model_registry import REGISTRY
    from auditor.spend_ledger import is_priced

    for var in ("AI_AUDIT_LLM_PROVIDER", "AI_AUDIT_LLM_MODEL", "AI_AUDIT_CONDUCTOR_MODEL", "AI_AUDIT_WORKER_MODEL",
                "AI_AUDIT_PR_REVIEW_MODEL", "AI_AUDIT_TOOL_LOOP_MODEL", "AI_AUDIT_OUTSIDE_MODELS",
                *(v for job in REGISTRY.jobs for v in job_models.env_names(job))):
        monkeypatch.delenv(var, raising=False)
    configured = watchdog.configured_models()
    wheres = {w for w, _m, _u in configured}
    assert {"conductor", "workers", "pr_review", "hunter loop", "outside models", "pack loop haiku"} <= wheres
    unpriced = sorted({f"{m} ({w})" for w, m, in_use in configured if in_use and not is_priced(m)})
    assert unpriced == [], "a model the defaults run is missing from auditor/spend_ledger.PRICES"


def test_configured_models_deduplicates_selected_provider(tmp_path: Path, monkeypatch) -> None:
    gen = tmp_path / "generator.yaml"
    gen.write_text(
        "provider: openai\n"
        "model: gpt-4o\n"
        "providers:\n"
        "  openai:\n"
        "    model: gpt-4o\n"
        "  anthropic:\n"
        "    model: claude-3-5-sonnet\n"
        "    endpoint: https://localhost.example-proxy.com/v1\n"
        "  relay:\n"
        "    model: relay-model\n"
        "    endpoint: https://api.example.com/127.0.0.1-relay\n"
        "  local:\n"
        "    model: local-model\n"
        "    endpoint: http://127.0.0.1:11434/v1\n"
    )
    monkeypatch.setattr("auditor.profile.REPO_ROOT", tmp_path)
    # config_path looks relative to REPO_ROOT or config subdirectory
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(exist_ok=True)
    gen_config = cfg_dir / "generator.yaml"
    gen_config.write_text(gen.read_text())

    configured = watchdog.configured_models(root=tmp_path)
    # Check that openai appears exactly once, with in_use=True
    openai_entries = [(w, m, u) for w, m, u in configured if "openai" in w]
    assert len(openai_entries) == 1
    assert openai_entries[0] == ("scan (openai)", "gpt-4o", True)
    # Anthropic should appear as not in use
    anthropic_entries = [(w, m, u) for w, m, u in configured if "anthropic" in w]
    assert len(anthropic_entries) == 1
    assert anthropic_entries[0] == ("generator.yaml providers.anthropic", "claude-3-5-sonnet", False)
    assert ("generator.yaml providers.relay", "relay-model", False) in configured
    assert not any("providers.local" in where for where, _model, _in_use in configured)


def test_an_open_timeout_circuit_fails_the_watchdog_once_per_commit(tmp_path) -> None:
    from auditor import validate_circuit

    assert [c.status for c in watchdog.check_circuits(output_dir=tmp_path)] == ["ok"]
    for _ in range(2):
        validate_circuit.record(tmp_path, "r", "a" * 40, timed_out_run=True, timeout_s=1200)
    [c] = watchdog.check_circuits(output_dir=tmp_path)
    assert c.status == "fail" and c.name == "circuits:r" and "aaaaaaaaaaaa" in c.detail
    assert c.alert_key == "r@" + "a" * 40 and "circuits/clear" in c.next_step


def test_a_poll_failure_of_unknown_age_fails_rather_than_waits(tmp_path: Path) -> None:
    """pack-ai-code-auditor-084f6e5c42: an error with no readable failing_since may be weeks old, so it is a fail."""
    state = tmp_path / "poll.json"
    for since in ({}, {"failing_since": "not a time"}):
        state.write_text(json.dumps({"repos": {"argus-x": {"error": "GitHub 404", **since}}}))
        [got] = watchdog.check_poll(state_path=state, now=1e9)
        assert got.status == "fail" and "argus-x (failing since: unknown)" in got.detail


def test_an_agent_box_refusing_sessions_is_one_alert_until_one_runs_there(tmp_path: Path) -> None:
    d = tmp_path / "pack_loop"
    d.mkdir()
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    ci = d / "ci-2026-12-20.jsonl"

    def add(at: str, repo: str = "a", **kw) -> list[watchdog.Check]:
        row = {"started_at": f"2026-12-20T{at}:00+00:00", "repo": repo, "model": "claude-opus-5-5", "cost_usd": 0.0, **kw}
        with ci.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return [c for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if c.status == "fail"]

    no = {"box_refused": True, "error": "BoxRefused: docker network secret-name"}
    (d / "2026-12-20.jsonl").write_text(json.dumps(
        {"started_at": "2026-12-20T01:00:00+00:00", "pick": {"repo": "a"}, "model": "claude-haiku-5-5", **no}) + "\n")
    assert add("02:00", error="LogUnreadable: none") == []  # one refusal may be a passing one
    [got] = add("03:00", "b", url="u/1", **no)  # packs and PRs, any provider and repo: one alert
    assert got.name == "refusals:box" and "2 session(s)" in got.detail and "1 PR(s) wait" in got.detail
    assert "agent-box check" in got.next_step and "secret-name" not in got.detail + got.next_step
    [again] = add("04:00", "b", url="u/1", **no)
    assert again.alert_key == got.alert_key != ""  # the same reason: not sent again for a higher count
    assert add("05:00", "a", cost_usd=0.2) != []  # a session on the host says nothing of the box
    assert add("06:00", "a", box="n", cost_usd=0.2) != []  # b's are refused still
    assert add("07:00", "b", box="n", refused=True) == []  # the provider turned it away, so the box had started it


def test_a_boxed_local_session_clears_the_box_alert_by_its_tokens(tmp_path: Path) -> None:
    """A local model's session costs nothing, so its tokens are what says the box started it."""
    d = tmp_path / "pack_loop"
    d.mkdir()
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)

    def add(at: str, **kw) -> list[str]:
        row = {"started_at": f"2026-12-20T{at}:00+00:00", "repo": "a", "model": "ollama/qwen3.6:35b", "cost_usd": 0.0, **kw}
        with (d / "ci-2026-12-20.jsonl").open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return list(_fails(watchdog.check_refusals(output_dir=tmp_path, now=now)))

    no = {"box_refused": True, "error": "BoxRefused: docker network"}
    add("01:00", **no)
    assert add("02:00", **no) == ["refusals:box"]
    assert add("03:00", box="n", tokens={"input": 0, "output": 0}) == ["refusals:box"]  # nothing says it started
    assert add("04:00", box="n", tokens={"input": 900, "output": 40}) == []


@pytest.mark.parametrize("last", [
    {"outage": "spending_cap", "ended_night": "spending_cap"},  # a pack's session
    {"url": "u/1"}])  # a PR's: its line names no outage
def test_a_reached_spending_cap_is_named_in_the_alert_with_the_way_out(tmp_path: Path, last: dict) -> None:
    from auditor.model_outage import SPENDING_CAP_WHY

    (tmp_path / "pack_loop").mkdir()
    row = {"started_at": "2026-12-27T03:00:00+00:00", "model": "gemini/gemini-4-neon", "cost_usd": 0.0, "refused": True,
           "error": f"session ended on error: HTTPError: 429 Client Error: Too Many Requests ({SPENDING_CAP_WHY})", **last}
    (tmp_path / "pack_loop" / "ci-2026-12-27.jsonl").write_text((json.dumps(row) + "\n") * 2)
    got = _fails(watchdog.check_refusals(output_dir=tmp_path, now=datetime(2026, 12, 27, 12, tzinfo=timezone.utc)))
    check = got["refusals:gemini"]
    assert "spending cap is reached" in check.detail and "Raise the monthly spending cap" in check.next_step


def test_a_provider_refusing_its_sessions_is_an_alert_until_it_answers_one(tmp_path: Path) -> None:
    """2026-12-20: Google answered 402 all day with no alert. A refused PR session gives its attempt back, so the PR
    no longer reaches a person either."""
    d = tmp_path / "pack_loop"
    d.mkdir()
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)

    def row(at: str, model: str = "gemini/gemini-4-hydrogen", **kw) -> str:
        return json.dumps({"started_at": f"2026-12-{at}:00+00:00", "model": model, "cost_usd": 0.0, **kw}) + "\n"

    def failing() -> dict[str, watchdog.Check]:
        return _fails(watchdog.check_refusals(output_dir=tmp_path, now=now))

    e402 = "session ended on error: HTTPError: 402 Client Error: Payment Required for url: https://x.example/?key=abc"
    assert failing() == {}  # no log yet
    (d / "2026-12-19.jsonl").write_text(row("19T09:00", error=e402) + row("19T21:09", error=e402))  # one is too old
    assert failing() == {}
    ci = d / "ci-2026-12-20.jsonl"
    ci.write_text(row("20T03:24", refused=True, error=e402, url="u/1")
                  + row("20T04:00", "claude-opus-5-5", refused=True) + row("20T05:00", "claude-opus-5-5", cost_usd=0.4)
                  + row("20T06:00", "claude-opus-5-5", refused=True) + row("20T06:30", error="LogUnreadable: none")
                  + "{cut short\n")
    got = failing()
    assert list(got) == ["refusals:gemini"]
    text = got["refusals:gemini"].detail
    assert "last 2 session(s) (HTTP 402)" in text and "1 PR(s) wait" in text and "key=abc" not in text
    with ci.open("a") as fh:
        fh.write(row("20T11:00", cost_usd=0.1))
    assert failing() == {}


def test_merges_unidentified_no_repo_pr_distinct_alert_keys() -> None:
    [check_a] = _merges(T0, flagged=[{"category": "identity_unlogged", "merge_sha": None, "merged_by": "alice"}])
    [check_b] = _merges(T0, flagged=[{"category": "identity_unlogged", "merge_sha": None, "merged_by": "bob"}])
    assert check_a.alert_key != check_b.alert_key
    assert "None#None" not in (check_a.alert_key or "")
    assert "None#None" not in (check_b.alert_key or "")
