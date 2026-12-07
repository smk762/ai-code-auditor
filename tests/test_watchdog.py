"""Early warning (auditor/watchdog.py, #364). Each test recreates a failure that went unnoticed for days: a model
endpoint that 404'd every merge audit, semgrep refusing --config=auto with metrics off, merges the poll stopped
retrying, and a repo the poll's token can't see."""
from __future__ import annotations

import io
import json
import logging
import sqlite3
import subprocess
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from auditor import static_tools, watchdog
from auditor.merge_poll import fetch_branch_tip, poll_dev_tips
from auditor.spend_ledger import SpendLedger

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
    assert [c.name for c in watchdog.check_lanes(ledger_path=spent_again, now=stop + 3.2 * DAY)] == ["lanes"]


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
    assert [c.status for c in watchdog.check_lanes(ledger_path=db, now=T0 + 8 * DAY)] == ["ok"]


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
    monkeypatch.delenv("AI_AUDIT_MERGE_RETRY_MAX", raising=False)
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


@pytest.mark.parametrize(("code", "stdout"), [
    (1, '{"error": "settings failed to load"}'),
    (0, '{"checks": []}'),
    (0, "[]"),
    (0, '{"checks": [{"detail": "no name or status"}]}'),
], ids=["error_object", "empty_checks", "not_an_object", "malformed_entry"])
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


def test_a_webhook_that_fails_leaves_the_alert_to_be_sent_next_run(tmp_path: Path) -> None:
    def broken(status: dict) -> None:
        raise OSError("webhook down")

    fail = watchdog.Check("poll", "fail", "dragonhound-site 404")
    assert watchdog.alert([fail], tmp_path, notify=broken, now=T0)["sent"] == []
    assert watchdog.alert([fail], tmp_path, notify=lambda s: None, now=T0 + 60)["sent"] == ["poll"]


def test_a_crashing_check_is_reported_and_the_rest_still_run(monkeypatch) -> None:
    def boom() -> list:
        raise ValueError("bad state")

    monkeypatch.setitem(watchdog.RUNNERS, "retries", boom)
    monkeypatch.setitem(watchdog.RUNNERS, "poll", lambda: [watchdog.Check("poll", "ok", "fine")])
    checks = watchdog.run_checks(["retries", "poll"])
    assert [(c.name, c.status) for c in checks] == [("retries", "fail"), ("poll", "ok")]


def test_the_report_route_serves_the_last_run(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))
    client = TestClient(audit_api.app)
    assert client.get("/audit/watchdog.json").status_code == 404
    watchdog.write_report([watchdog.Check("poll", "ok", "fine")], tmp_path)
    body = client.get("/audit/watchdog.json").json()
    assert body["checks"] == [{"name": "poll", "status": "ok", "detail": "fine", "next_step": ""}]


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
