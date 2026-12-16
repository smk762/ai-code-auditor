"""Standing agents (auditor/standing_agents.py): the six parts, a job's state from its runs, the prompt, the watchdog
check, the routes and the CLI."""
from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from auditor import profile, standing_agents, watchdog

JOB = {
    "started": "2026-01-01", "responsibility": "Own the thing.",
    "operations": {"look_at": "Read the log.", "ask_first": "Changing config."},
    "cadence": {"every_hours": 24, "when": "daily at 09:00 UTC"},
    "key_result": {"done_when": "Each failure has a cause.", "checked_by": "a script"},
    "engagement": "Message only for a decision.",
    "term": {"until": "2026-01-10", "stop_after_failures": 2, "spend_cap_usd": 1},
}
DAY2 = datetime(2026, 1, 2, 9, tzinfo=UTC)


def _cfg(tmp_path: Path, job: dict | None = None) -> Path:
    p = tmp_path / "standing_agents.yaml"
    p.write_text(yaml.safe_dump({"agents": {"job": job or JOB}}))
    return p


def _state(cfg: Path, out: Path, now: datetime) -> standing_agents.State:
    return standing_agents.state(standing_agents.get("job", cfg), out, now=now)


def _record(cfg: Path, out: Path, outcome: str, now: datetime, **kw) -> standing_agents.State:
    return standing_agents.record("job", out, outcome=outcome, note=kw.pop("note", "why"), now=now, path=cfg, **kw)


def test_the_checked_in_jobs_load() -> None:
    path = profile.REPO_ROOT / "config/standing_agents.yaml"
    assert path.is_file()
    standing_agents.load(path)  # none is fine: a finished job is taken out


@pytest.mark.parametrize("text,ok", [("", True), ("agents:\n", True), ("agents: {}\n", True), ("agents: []\n", False),
                                     ("agentz:\n", False), ("- job\n", False)])
def test_a_file_with_no_jobs_left_loads_and_a_misshapen_one_does_not(tmp_path: Path, text: str, ok: bool) -> None:
    cfg = tmp_path / "standing_agents.yaml"
    cfg.write_text(text)
    if ok:
        assert standing_agents.load(cfg) == {}
    else:
        with pytest.raises(ValueError, match="mapping"):
            standing_agents.load(cfg)


LEAVES = [(k,) for k in ("started", "responsibility", "operations", "cadence", "key_result", "engagement", "term")] + [
    (part, key) for part in ("operations", "cadence", "key_result", "term") for key in JOB[part]]


@pytest.mark.parametrize("blank", [None, "", "missing"])
@pytest.mark.parametrize("where", LEAVES, ids=".".join)
def test_a_job_with_a_part_missing_or_empty_is_refused(tmp_path: Path, where: tuple[str, ...], blank) -> None:
    job = copy.deepcopy(JOB)
    parent = job if len(where) == 1 else job[where[0]]
    if blank == "missing":
        del parent[where[-1]]
    else:
        parent[where[-1]] = blank
    with pytest.raises(ValueError, match="job"):
        standing_agents.load(_cfg(tmp_path, job))


@pytest.mark.parametrize("part,key,val", [
    ("cadence", "every_hours", 0), ("cadence", "every_hours", float("nan")), ("cadence", "grace_hours", -1),
    ("term", "stop_after_failures", 0), ("term", "stop_after_failures", True), ("term", "spend_cap_usd", float("inf")),
    ("term", "until", "2025-12-30"), ("term", "until", "until told to stop"), ("cadence", "evry_hours", 3),
    ("term", "until", "9999-12-31"), ("cadence", "every_hours", 1e12),
])
def test_a_term_or_cadence_that_never_ends_or_fires_is_refused(tmp_path: Path, part: str, key: str, val) -> None:
    job = copy.deepcopy(JOB)
    job[part][key] = val
    with pytest.raises(ValueError, match="job"):
        standing_agents.load(_cfg(tmp_path, job))


def test_a_quiet_run_counts_and_a_missed_one_shows(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert _state(cfg, tmp_path, datetime(2025, 12, 31, tzinfo=UTC)).status == "waiting"
    assert _state(cfg, tmp_path, datetime(2026, 1, 2, 5, tzinfo=UTC)).status == "ok"
    assert _state(cfg, tmp_path, datetime(2026, 1, 2, 7, tzinfo=UTC)).status == "overdue"  # 24 h and 6 h grace
    assert _record(cfg, tmp_path, "quiet", DAY2, note="").status == "ok"
    assert _state(cfg, tmp_path, DAY2 + timedelta(hours=30)).status == "ok"
    late = _state(cfg, tmp_path, DAY2 + timedelta(hours=31))
    assert late.status == "overdue" and "2026-01-02T09:00" in late.why


def test_failed_runs_in_a_row_stop_the_job_until_a_person_restarts_it(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    _record(cfg, tmp_path, "failed", DAY2)
    _record(cfg, tmp_path, "quiet", DAY2 + timedelta(days=1))  # a good run breaks the streak
    assert _record(cfg, tmp_path, "failed", DAY2 + timedelta(days=2)).status == "ok"
    assert _record(cfg, tmp_path, "failed", DAY2 + timedelta(days=3), note="no docker").status == "stopped"
    now = DAY2 + timedelta(days=4)
    res = standing_agents.handoff("job", tmp_path, "http://x", now=now, path=cfg)
    assert "don't run" in res["prompt"] and "no docker" in res["prompt"] and "Read the log." not in res["prompt"]
    with pytest.raises(ValueError, match="stopped"):
        _record(cfg, tmp_path, "quiet", now)
    again = _cfg(tmp_path, {**JOB, "started": "2026-01-06"})
    assert _state(again, tmp_path, datetime(2026, 1, 6, 1, tzinfo=UTC)).status == "ok"


def test_a_job_that_has_not_started_is_not_told_to_run_or_record(tmp_path: Path) -> None:
    cfg, early = _cfg(tmp_path), datetime(2025, 12, 31, 9, tzinfo=UTC)
    text = standing_agents.handoff("job", tmp_path, "http://x", now=early, path=cfg)["prompt"]
    assert "don't run yet" in text and "starts 2026-01-01" in text
    assert "standing-agent record" not in text and "remove this scheduled job" not in text
    with pytest.raises(ValueError, match="hasn't started"):
        _record(cfg, tmp_path, "quiet", early)


def test_a_run_log_that_cannot_be_read_is_an_error_not_a_job_with_no_runs(tmp_path: Path) -> None:
    (tmp_path / standing_agents.RUNS_DIR / "job.jsonl").mkdir(parents=True)  # any OSError but a missing file
    with pytest.raises(ValueError, match="can't be read"):
        _state(_cfg(tmp_path), tmp_path, DAY2)


def test_a_profiles_prompt_records_in_that_profile(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    agent = standing_agents.get("job", _cfg(tmp_path))
    st = standing_agents.state(agent, tmp_path, now=DAY2)
    assert "--profile" not in standing_agents.prompt(agent, st, now=DAY2)
    monkeypatch.setattr(profile, "active", lambda: SimpleNamespace(dir=Path("/p/my repos")))
    assert "ai-audit --profile '/p/my repos' standing-agent record job" in standing_agents.prompt(agent, st, now=DAY2)


def test_spend_over_the_cap_stops_the_job(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert _record(cfg, tmp_path, "quiet", DAY2, cost_usd=1.0).status == "ok"  # at the cap, not over
    assert _record(cfg, tmp_path, "quiet", DAY2, cost_usd=0.01).status == "stopped"
    for bad in (-1.0, float("nan")):
        with pytest.raises(ValueError, match="cost_usd"):
            standing_agents.record("job", tmp_path / "other", outcome="quiet", cost_usd=bad, now=DAY2, path=cfg)


def test_the_term_ends_with_a_verdict_and_says_so_without_one(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)

    def text(now: datetime) -> str:
        return standing_agents.handoff("job", tmp_path, "http://x", now=now, path=cfg)["prompt"]

    assert "final run" not in text(datetime(2026, 1, 9, 9, tzinfo=UTC))
    assert "final run" in text(datetime(2026, 1, 10, 9, tzinfo=UTC))
    after = datetime(2026, 1, 11, tzinfo=UTC)
    assert _state(cfg, tmp_path, after).status == "expired"
    assert "final run" in text(after)  # a late verdict is still wanted
    assert _record(cfg, tmp_path, "done", after, note="keep it").status == "ended"
    assert "don't run" in text(after)


def test_the_prompt_says_all_six_parts_and_how_to_record(tmp_path: Path) -> None:
    res = standing_agents.handoff("job", tmp_path, "http://x/", now=DAY2 - timedelta(hours=5), path=_cfg(tmp_path))
    for part in ("Responsibility", "Operations", "Cadence", "Key result", "Engagement", "Term"):
        assert f"## {part}\n" in res["prompt"]
    for said in ("Own the thing.", "Ask the user first: Changing config.", "Checked by: a script",
                 "standing-agent record job", "at most $1.00"):
        assert said in res["prompt"]
    assert res["url"] == "http://x/audit/standing-agents/job/handoff?format=text" and res["url"] in res["instruction"]


def test_a_run_other_than_quiet_needs_a_note_and_a_damaged_line_spoils_only_itself(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    for outcome in ("messaged", "failed", "done"):
        with pytest.raises(ValueError, match="note"):
            _record(cfg, tmp_path, outcome, DAY2, note=" ")
    _record(cfg, tmp_path, "quiet", DAY2)
    log = tmp_path / standing_agents.RUNS_DIR / "job.jsonl"
    with log.open("ab") as fh:
        fh.write(b'[]\n{"at": 3, "outcome": "quiet"}\n\xff{"at"')
    _record(cfg, tmp_path, "messaged", DAY2 + timedelta(hours=1), note="two\nlines")
    rows = standing_agents.runs(standing_agents.get("job", cfg), tmp_path)
    assert [(r["outcome"], r["note"]) for r in rows] == [("quiet", "why"), ("messaged", "two lines")]


def test_the_watchdog_notices_a_missed_stopped_or_unfinished_job_once(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    assert "standing" in watchdog.CHECKS and watchdog.RUNNERS["standing"] is watchdog.check_standing

    def check(now: datetime) -> watchdog.Check:
        [c] = watchdog.check_standing(output_dir=tmp_path, now=now, path=cfg)
        return c

    _record(cfg, tmp_path, "quiet", DAY2)
    assert check(DAY2).status == "ok"
    missed = check(DAY2 + timedelta(days=2))
    assert (missed.name, missed.status) == ("standing:job", "warn") and missed.next_step
    assert missed.alert_key == check(DAY2 + timedelta(days=3)).alert_key  # the same miss: one notice
    expired = check(datetime(2026, 1, 12, tzinfo=UTC))
    assert expired.alert_key and expired.alert_key != missed.alert_key
    sent: list[dict] = []
    for _ in range(2):
        watchdog.alert([missed], tmp_path, notify=sent.append)
    assert len(sent) == 1 and "standing:job" in sent[0]["summary"]


def test_a_profile_has_only_its_own_jobs() -> None:
    assert "standing_agents.yaml" in profile.REPO_SET_FILES


def test_the_routes_and_the_page(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(standing_agents, "CONFIG_PATH", _cfg(tmp_path))
    client = TestClient(audit_api.app)
    [row] = client.get("/audit/standing-agents.json").json()["agents"]
    assert row["id"] == "job" and row["status"] == "expired"
    text = client.get("/audit/standing-agents/job/handoff", params={"format": "text"})
    assert text.status_code == 200 and "## Responsibility" in text.text
    assert client.get("/audit/standing-agents/job/handoff").json()["prompt"] == text.text
    assert client.get("/audit/standing-agents/nope/handoff").status_code == 404
    assert "/audit/standing-agents.json" in client.get("/ui/timers").text


def test_the_cli_records_a_run(tmp_path: Path, monkeypatch, capsys) -> None:
    import cli

    today = datetime.now(UTC).date()
    job = {**JOB, "started": str(today), "term": {**JOB["term"], "until": str(today + timedelta(days=3))}}
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(standing_agents, "CONFIG_PATH", _cfg(tmp_path, job))

    def run(*argv: str) -> str:
        monkeypatch.setattr("sys.argv", ["ai-audit", "standing-agent", *argv])
        cli.main()
        return capsys.readouterr().out

    assert "recorded quiet for job; now ok" in run("record", "job", "--outcome", "quiet")
    assert "job" in run("list") and "## Term" in run("prompt", "job")
    for bad in (("record", "job"), ("record", "job", "--outcome", "failed"), ("prompt", "nope")):
        with pytest.raises(SystemExit) as exc:
            run(*bad)
        assert exc.value.code not in (0, None)
