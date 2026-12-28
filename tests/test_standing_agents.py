"""Standing agents (auditor/standing_agents.py): the six parts, a job's state from its runs, the prompt, the watchdog
check, the routes and the CLI."""
from __future__ import annotations

import copy
import dataclasses
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    assert standing_agents.load(profile.REPO_ROOT / "config/standing_agents.yaml")


def test_memory_audit_session_may_spend(tmp_path: Path) -> None:
    """A zero cap stops memory-audit on its first paid call, before it can finish its key result.

    The job is a weekly Claude session: it reads notes, issues and PRs and proposes edits as
    AskUserQuestion prompts. That call records spend. 0 forbids any paid call and stops the job.
    """
    now = datetime(2026, 12, 27, 2, tzinfo=UTC)  # started that midnight; still inside the term
    path = profile.REPO_ROOT / "config/standing_agents.yaml"
    agent = standing_agents.get("memory-audit", path)
    assert "AskUserQuestion" in agent.look_at, "memory-audit's operations changed; revisit the cap"
    # One weekly session, at the house pack-loop session cap. A zero cap stops on any of this.
    session_usd = 3.0
    assert agent.spend_cap_usd > session_usd
    recorded = standing_agents.record(
        "memory-audit", tmp_path, outcome="quiet", cost_usd=session_usd, now=now, path=path,
    )
    assert recorded.status == "ok", recorded.why
    assert "no calls to a paid model" not in standing_agents.prompt(agent, recorded, now=now)


# cadence.when is words plus a time zone (the file header). UTC/GMT, or an IANA name zoneinfo accepts.
_ZONE = re.compile(r"\b(?:UTC|GMT|[A-Za-z_]+/[A-Za-z0-9_+-]+)\b")


def _names_a_zone(when: str) -> bool:
    for name in _ZONE.findall(when):
        if name in ("UTC", "GMT"):
            return True
        try:
            ZoneInfo(name)
        except ZoneInfoNotFoundError:
            continue
        else:
            return True
    return False


def test_each_cadence_when_names_a_time_zone() -> None:
    """'the host's clock' is not a zone, so a missed run cannot be read from the config alone."""
    jobs = standing_agents.load(profile.REPO_ROOT / "config/standing_agents.yaml")
    assert jobs
    missing = sorted(agent.id for agent in jobs.values() if "host's clock" in agent.when or not _names_a_zone(agent.when))
    assert missing == []
    # The host clock the timers use (docker-compose TZ default) is Australia/Perth, same as agent-box-trial.
    for aid in ("conflict-resolution-bot", "red-ci-bot", "review-bot", "merge-bot", "issues-audit-bot"):
        assert "Australia/Perth" in jobs[aid].when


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


@pytest.mark.parametrize("part,key,val,match", [
    ("cadence", "every_hours", 0, "every_hours must be a number above 0"),
    ("cadence", "every_hours", float("nan"), "every_hours must be a number above 0"),
    ("cadence", "grace_hours", -1, "grace_hours must be a number of 0 or more"),
    ("term", "stop_after_failures", 0, "stop_after_failures must be a whole number from 1"),
    ("term", "stop_after_failures", True, "stop_after_failures must be a whole number from 1"),
    ("term", "spend_cap_usd", float("inf"), "spend_cap_usd must be a number of 0 or more"),
    ("term", "until", "2025-12-30", r"term\.until is before it started"),
    ("term", "until", "until told to stop", "until must be a date"),
    ("cadence", "evry_hours", 3, r"unknown key\(s\) in cadence: evry_hours"),
])
def test_a_term_or_cadence_that_never_ends_or_fires_is_refused(tmp_path: Path, part: str, key: str, val,
                                                               match: str) -> None:
    job = copy.deepcopy(JOB)
    job[part][key] = val
    with pytest.raises(ValueError, match=match):
        standing_agents.load(_cfg(tmp_path, job))


def test_a_job_with_duplicate_id_is_refused(tmp_path: Path) -> None:
    """Duplicate job ids under ``agents`` must raise ValueError naming the job instead of silently keeping the last."""
    first = yaml.safe_dump({"dup-job": {**JOB, "responsibility": "First."}}).rstrip()
    second = yaml.safe_dump({"dup-job": {**JOB, "responsibility": "Second."}}).rstrip()
    indented = "\n".join(f"  {line}" for line in f"{first}\n{second}".splitlines())
    cfg = tmp_path / "standing_agents.yaml"
    cfg.write_text(f"agents:\n{indented}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"dup-job.*twice"):
        standing_agents.load(cfg)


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
    [notice] = watchdog.check_standing(output_dir=tmp_path, now=now, path=cfg)
    for said in (res["prompt"], notice.next_step):  # the API serves its image's copy of the config
        assert "after its last run" in said and "rebuild the API" in said
    with pytest.raises(ValueError, match="stopped"):
        _record(cfg, tmp_path, "quiet", now)
    again = _cfg(tmp_path, {**JOB, "started": "2026-01-06"})
    assert _state(again, tmp_path, datetime(2026, 1, 6, 1, tzinfo=UTC)).status == "ok"


def test_a_job_with_no_stop_after_failures_never_crashes_the_state(tmp_path: Path) -> None:
    """`stop_after_failures` counts failed runs in a row: 0 is not 'never stop', and no job may hold one."""
    cfg = _cfg(tmp_path)
    agent = standing_agents.get("job", cfg)
    with pytest.raises(ValueError, match="stop_after_failures must be a whole number from 1"):
        dataclasses.replace(agent, stop_after_failures=0)
    hand_built = dataclasses.replace(agent)
    object.__setattr__(hand_built, "stop_after_failures", 0)  # a value the loader and the constructor both refuse
    assert standing_agents.state(hand_built, tmp_path, now=datetime(2026, 1, 2, 5, tzinfo=UTC)).status == "ok"


def test_a_job_that_has_not_started_is_not_told_to_run_or_record(tmp_path: Path) -> None:
    cfg, early = _cfg(tmp_path), datetime(2025, 12, 31, 9, tzinfo=UTC)
    text = standing_agents.handoff("job", tmp_path, "http://x", now=early, path=cfg)["prompt"]
    assert "don't run yet" in text and "starts 2026-01-01" in text
    assert "standing-agent record" not in text and "remove this scheduled job" not in text
    with pytest.raises(ValueError, match="hasn't started"):
        _record(cfg, tmp_path, "quiet", early)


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


def test_a_cap_of_zero_is_a_zero_cap_and_the_config_says_so(tmp_path: Path) -> None:
    """0 is a cap of zero, not an absent cap: the prompt forbids a paid call and any spend recorded stops the job."""
    job = copy.deepcopy(JOB)
    job["term"]["spend_cap_usd"] = 0
    cfg = _cfg(tmp_path, job)
    agent = standing_agents.get("job", cfg)
    st = standing_agents.state(agent, tmp_path, now=DAY2)
    assert "no calls to a paid model" in standing_agents.prompt(agent, st, now=DAY2)
    assert _record(cfg, tmp_path, "quiet", DAY2, cost_usd=0.01).status == "stopped"
    header = (profile.REPO_ROOT / "config/standing_agents.yaml").read_text(encoding="utf-8")
    assert "0 is a cap" in header and "(0: none)" not in header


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
        fh.write(b'[]\n{"at": 3, "outcome": "quiet"}\n\xff{"at"\n')
    # The damaged fragment is a line of its own, so the row recorded next starts on a fresh line and cannot be
    # glued onto it: a whole line, damaged, spoils only itself.
    assert log.read_bytes().endswith(b'\xff{"at"\n')
    job = standing_agents.get("job", cfg)
    # [] is not an object, {"at": 3} has no date, and the cut fragment is unparseable: all three are dropped
    # whole, and nothing is glued together.
    assert [(r["outcome"], r["note"]) for r in standing_agents.runs(job, tmp_path)] == [("quiet", "why")]
    _record(cfg, tmp_path, "messaged", DAY2 + timedelta(hours=1), note="two\nlines")
    rows = standing_agents.runs(job, tmp_path)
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


def test_a_profile_has_only_its_own_jobs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile_dir = tmp_path / "acme"
    profile_dir.mkdir()
    (profile_dir / "profile.yaml").write_text("budget_usd: 1\n", encoding="utf-8")
    (profile_dir / "ecosystem.yaml").write_text(
        "repos:\n  - name: acme-app\n    path: ~/mirrors/acme-app\n    branch: dev\n    enabled: true\n",
        encoding="utf-8",
    )
    (profile_dir / "repo_mirrors.yaml").write_text(
        "mirror_root: ~/mirrors\ndefault_branch: dev\nmirrors:\n"
        "  - name: acme-app\n    url: https://github.com/example/acme-app.git\n    path: ~/mirrors/acme-app\n",
        encoding="utf-8",
    )
    (profile_dir / "standing_agents.yaml").write_text(
        yaml.safe_dump({"agents": {"acme-job": JOB}}), encoding="utf-8"
    )
    monkeypatch.setenv(profile.PROFILE_ENV, str(profile_dir))

    assert profile.active() is not None
    jobs = standing_agents.load()
    assert set(jobs) == {"acme-job"}
    assert all(job_id.startswith("acme-") for job_id in jobs)
    assert "agent-box-trial" not in jobs


def test_the_routes(tmp_path: Path, monkeypatch) -> None:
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
