"""The autonomy kill switch (#273): a suspended scope opens nothing and accepts no agent writes; a zero-tolerance
breach suspends and notifies; resume waits for the zero-tolerance gates and the ones that suspended it; the record is append-only."""
from __future__ import annotations

import inspect
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, audit_api, authority_log, autonomy, suspension
from auditor.agent_pack import rebuild_index, write_pack
from tests.test_agent_pack import _mk_pack

REASON = "agent PRs reverted twice this week, investigating"


def _gate(gid: str, status: str, op: str = "<=", threshold: float = 0.0, informational: bool = False) -> dict:
    return {"id": gid, "status": status, "op": op, "threshold": threshold, "informational": informational}


def _report(*gates: dict) -> dict:
    return {"at": datetime.now(UTC).isoformat(), "gates": list(gates)}


def _green() -> dict:
    return _report(_gate("evidence.seeded_false_proof", "pass"), _gate("evidence.lint_only", "pass", "<=", 0.05))


def test_a_suspended_scope_opens_no_pr_and_others_are_untouched(tmp_path: Path) -> None:
    cfg = autonomy.Config()
    suspension.suspend(reason=REASON, repo="argus-halo", agent="cursor", output_dir=tmp_path)
    d = autonomy.decide("argus-halo", "bug", agent="cursor", output_dir=tmp_path, cfg=cfg)
    assert (d.rank, d.level) == ("report", "report") and not d.may_open_pr and "suspended" in d.reason
    assert autonomy.decide("argus-halo", "bug", agent="claude-code", output_dir=tmp_path, cfg=cfg).may_open_pr
    assert autonomy.decide("argus-cull", "bug", agent="cursor", output_dir=tmp_path, cfg=cfg).may_open_pr
    suspension.suspend(reason=REASON, output_dir=tmp_path)  # everything
    assert not autonomy.decide("argus-cull", "", agent="", output_dir=tmp_path, cfg=cfg).may_open_pr


def test_the_conductor_starts_no_missions_in_a_suspended_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import conductor.session as cs
    from tests.test_session_packs import _found, _setup, _task

    created = _setup(monkeypatch, tmp_path, [_task("t1", "a", tmp_path)], [_found("t1", "bug in a")],
                     freeze_after_first=False, pr_repos={"a"})
    built: list[str] = []
    real = cs.build_tasks_from_scanners
    monkeypatch.setattr(cs, "build_tasks_from_scanners", lambda **k: built.append(k["repo"]) or real(**k))
    suspension.suspend(reason=REASON, output_dir=tmp_path / "out")
    out = cs.run_rest_session(force=True, enable_pr_review=False, enable_draft_prs=True, send_webhook=False, ingest_rag=False)
    assert built == [] and created == []
    assert any(d["id"].startswith("suspended-") for d in out["status"]["decisions_needed"])


@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    p = _mk_pack("pack-a", kind="nightly")
    write_pack(p, tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "t" * 25)
    return TestClient(audit_api.app, raise_server_exceptions=False)


def test_a_suspended_agent_writes_nothing_but_reads_and_a_person_still_work(api: TestClient, tmp_path: Path) -> None:
    from auditor.agent_pack import load_pack

    repo = load_pack(tmp_path, "pack-a")["repo"]["name"]
    tok = agent_tokens.add("cursor", "work")
    suspension.suspend(reason=REASON, repo=repo, agent="cursor", output_dir=tmp_path)
    r = api.post("/audit/packs/pack-a/status", headers={"X-API-Token": tok}, json={"status": "claimed"})
    assert r.status_code == 423 and "suspended" in r.json()["detail"]
    assert r.headers.get("x-person-only") == "1"  # a person's token isn't suspended: the web app asks for one
    r = api.post("/audit/validate_patch", headers={"X-API-Token": tok}, json={"repo": repo, "patch": "", "pack_id": "pack-a"})
    assert r.status_code == 423
    assert api.get("/audit/packs/pack-a").status_code == 200
    other = agent_tokens.add("claude-code", "work")
    assert api.post("/audit/packs/pack-a/status", headers={"X-API-Token": other}, json={"status": "claimed"}).status_code == 200
    shared = api.post("/audit/packs/pack-a/status", headers={"X-API-Token": "shared-" + "t" * 25},
                      json={"status": "open", "force": True})
    assert shared.status_code == 200


def test_a_zero_tolerance_breach_suspends_everything_and_notifies_once(tmp_path: Path) -> None:
    sent: list[dict] = []
    red = {"gates": [_gate("evidence.seeded_false_proof", "fail"), _gate("evidence.lint_only", "fail", "<=", 0.05),
                     _gate("guards.dodge_recall", "fail", ">=", 1.0, informational=True)]}
    row = suspension.auto_suspend(red, output_dir=tmp_path, notify=sent.append)
    assert row["gates"] == ["evidence.seeded_false_proof"] and (row["repo"], row["finding_class"], row["agent"]) == ("*",) * 3
    assert sent == [row]
    assert suspension.auto_suspend(red, output_dir=tmp_path, notify=sent.append) is None  # once per breach
    assert suspension.auto_suspend({"gates": [_gate("evidence.lint_only", "fail", "<=", 0.05)]},
                                   output_dir=tmp_path / "b", notify=sent.append) is None  # not zero-tolerance


def test_a_failing_notice_never_undoes_the_suspension(tmp_path: Path) -> None:
    def boom(_row: dict) -> None:
        raise RuntimeError("webhook down")

    suspension.auto_suspend({"gates": [_gate("evidence.seeded_false_proof", "fail")]}, output_dir=tmp_path, notify=boom)
    assert len(suspension.active(tmp_path)) == 1


def test_resume_is_refused_while_the_gates_are_red(tmp_path: Path) -> None:
    row = suspension.auto_suspend({"gates": [_gate("evidence.seeded_false_proof", "fail")]}, output_dir=tmp_path,
                                  notify=lambda _r: None)
    with pytest.raises(suspension.ResumeRefused, match="reason"):
        suspension.resume(row["id"], reason="ok", gates_report=_green(), output_dir=tmp_path)
    still_red = _report(_gate("evidence.seeded_false_proof", "pass"), _gate("rules.fixtures", "fail", ">=", 1.0))
    with pytest.raises(suspension.ResumeRefused, match="still failing.*rules.fixtures"):
        suspension.resume(row["id"], reason=REASON, gates_report=still_red, output_dir=tmp_path)
    unproven = _report(_gate("evidence.seeded_false_proof", "insufficient"), _gate("evidence.lint_only", "pass", "<=", 0.05))
    with pytest.raises(suspension.ResumeRefused, match="haven't passed"):
        suspension.resume(row["id"], reason=REASON, gates_report=unproven, output_dir=tmp_path)
    assert suspension.active(tmp_path)
    suspension.resume(row["id"], reason=REASON, gates_report=_green(), output_dir=tmp_path)
    assert suspension.active(tmp_path) == []


def test_a_threshold_gate_past_its_bar_does_not_hold_a_resume(tmp_path: Path) -> None:
    """sus-382acadadf (2026-12-13): a broken semgrep failed rules.fixtures and suspended everything. Once fixed, the
    resume was still refused because gc.reopen_rate (a rate with a 10% bar, which can't suspend anything) was red
    from closures an old, since-fixed GC rule made. What can suspend is what holds a resume."""
    row = suspension.auto_suspend({"gates": [_gate("rules.fixtures", "fail", ">=", 1.0)]}, output_dir=tmp_path,
                                  notify=lambda _r: None)
    cured = _report(_gate("rules.fixtures", "pass", ">=", 1.0), _gate("gc.reopen_rate", "fail", "<=", 0.10))
    suspension.resume(row["id"], reason=REASON, gates_report=cured, output_dir=tmp_path)
    assert suspension.active(tmp_path) == []
    assert suspension.zero_tolerance_breaches(cured) == []  # and the threshold gate could not have suspended


def test_the_record_is_append_only(tmp_path: Path) -> None:
    log = tmp_path / suspension.LOG_NAME
    s = suspension.suspend(reason=REASON, output_dir=tmp_path)
    first = log.read_text()
    suspension.resume(s["id"], reason=REASON, gates_report=_green(), output_dir=tmp_path)
    assert log.read_text().startswith(first) and len(log.read_text().splitlines()) == 2
    # the module writes only through authority_log.append, which writes only through fsutil.append_line
    for module in (suspension, authority_log):
        src = inspect.getsource(module)
        assert not re.search(r"\bopen\(|write_text|write_bytes|unlink|os\.replace|truncate", src), module.__name__
    assert "append_line(" in inspect.getsource(authority_log.append)


@pytest.mark.parametrize("case", ["no_report", "empty_gates", "no_at", "unparseable_at", "stale",
                                  "before_the_suspension", "placeholder_gate", "no_verdict", "nothing_passed"])
def test_resume_is_refused_on_a_vacuous_or_stale_gate_report(tmp_path: Path, case: str) -> None:
    # An empty or old gate report proves nothing: it must not lift a suspension.
    now = datetime.now(UTC)
    s = suspension.suspend(reason=REASON, output_dir=tmp_path, now=now - timedelta(minutes=10))
    green = _green()["gates"]
    gates_report = {
        "no_report": {},
        "empty_gates": {"at": now.isoformat(), "gates": []},
        "no_at": {"gates": green},
        "unparseable_at": {"at": "now", "gates": green},
        "stale": {"at": (now - timedelta(days=2)).isoformat(), "gates": green},
        "before_the_suspension": {"at": (now - timedelta(minutes=20)).isoformat(), "gates": green},
        # pack-ai-code-auditor-d97faa7fd8: a placeholder entry, or gates that judged nothing, proved nothing.
        "placeholder_gate": {"at": now.isoformat(), "gates": [{}]},
        "no_verdict": {"at": now.isoformat(), "gates": [*green, {"id": "trust.reverted"}]},
        "nothing_passed": {"at": now.isoformat(), "gates": [_gate("trust.reverted", "insufficient"),
                                                             _gate("scan.persistence", "pass", informational=True)]},
    }[case]
    with pytest.raises(suspension.ResumeRefused):
        suspension.resume(s["id"], reason=REASON, gates_report=gates_report, output_dir=tmp_path, now=now)
    assert suspension.active(tmp_path)


def test_an_automatic_suspension_without_a_reason_still_records(tmp_path: Path) -> None:
    """pack-ai-code-auditor-817c1c1f25: auto: skips the length check, so a None reason crashed on .strip()."""
    row = suspension.suspend(reason=None, by="auto:gate", output_dir=tmp_path)
    assert row["reason"] == "" and row["by"] == "auto:gate"


@pytest.mark.parametrize("sus_at", [None, "", "yesterday"])
def test_a_suspension_with_no_readable_time_refuses_resume(sus_at: str | None) -> None:
    """pack-ai-code-auditor-1a04556415: a missing or bad suspension time skipped the 'after the suspension'
    check, so a report from before it could lift it."""
    sus = {"id": "x"} if sus_at is None else {"id": "x", "at": sus_at}
    with pytest.raises(suspension.ResumeRefused, match="no readable time"):
        suspension._check_fresh(_green(), sus, datetime.now(UTC))


def test_a_suspension_covers_the_agent_however_its_model_id_is_spelled(tmp_path: Path) -> None:
    # `autonomy suspend --scope */*/claude-code:claude-opus-5-5` (the API's model id) must cover the agent the
    # server resolves from its token, claude-code:claude-opus-5.5, and the other way round.
    suspension.suspend(reason="a reason of twenty characters", agent="claude-code:claude-opus-5-5",
                       output_dir=tmp_path)
    assert suspension.covering("r", "", "claude-code:claude-opus-5.5", output_dir=tmp_path)
    assert suspension.covering("r", "", "claude-code:claude-opus-5-5", output_dir=tmp_path)
    assert suspension.covering("r", "", "claude-code:claude-sonnet-5.5", output_dir=tmp_path) is None
    assert suspension.covering("r", "", "", output_dir=tmp_path) is None  # unknown: only * covers it


# ── an automatic suspension lifts itself once its gates pass on data from after it ─────────────────────────────────


def _seeded_at(out: Path, at: datetime) -> None:
    (out / "eval_seeded.json").write_text(f'{{"at": "{at.isoformat()}"}}', encoding="utf-8")


def _auto(out: Path, gate: str = "evidence.seeded_recall", at: datetime | None = None) -> dict:
    return suspension.suspend(reason="", by=f"auto:{gate}", gates=[gate], output_dir=out,
                              now=at or datetime.now(UTC) - timedelta(days=1))


def _passing(gate: str = "evidence.seeded_recall") -> dict:
    return _report(_gate(gate, "pass", ">=", 1.0))


def test_an_automatic_suspension_lifts_the_night_its_gate_passes_on_a_fresh_eval(tmp_path: Path) -> None:
    sus = _auto(tmp_path)
    _seeded_at(tmp_path, datetime.now(UTC) - timedelta(hours=2))  # re-run after the suspension
    lifted, held = suspension.auto_resume(_passing(), output_dir=tmp_path)
    assert [r["suspension"] for r in lifted] == [sus["id"]] and held == {}
    assert lifted[0]["by"] == suspension.AUTO_RESUME_BY and suspension.active(tmp_path) == []
    assert suspension.resumed(tmp_path)[sus["id"]]["gates_at"]


def test_the_eval_that_suspended_it_never_lifts_it(tmp_path: Path) -> None:
    """sus-d0d739270a: the seeded eval runs weekly, so the next nights' gates are judged on the same report that
    failed. A gate reading "pass" from a report older than the suspension proves no fix."""
    sus = _auto(tmp_path)
    _seeded_at(tmp_path, datetime.now(UTC) - timedelta(days=2))
    lifted, held = suspension.auto_resume(_passing(), output_dir=tmp_path)
    assert lifted == [] and "from before the suspension" in held[sus["id"]]
    (tmp_path / "eval_seeded.json").unlink()
    assert "can't be read" in suspension.auto_resume(_passing(), output_dir=tmp_path)[1][sus["id"]]
    assert suspension.active(tmp_path)


def test_a_failing_or_unproven_gate_keeps_it_and_a_persons_suspension_is_never_lifted(tmp_path: Path) -> None:
    sus = _auto(tmp_path, gate="rules.fixtures")  # a gate measured afresh by every evaluation
    mine = suspension.suspend(reason=REASON, by="cli", output_dir=tmp_path)
    for gates in (_report(_gate("rules.fixtures", "fail", ">=", 1.0)),
                  _report(_gate("rules.fixtures", "insufficient", ">=", 1.0), _gate("evidence.lint_only", "pass", "<=", 0.05))):
        assert suspension.auto_resume(gates, output_dir=tmp_path)[0] == []
    lifted, _ = suspension.auto_resume(_passing("rules.fixtures"), output_dir=tmp_path)
    assert [r["suspension"] for r in lifted] == [sus["id"]]
    assert [s["id"] for s in suspension.active(tmp_path)] == [mine["id"]]


def test_the_nightly_step_lifts_and_says_so(tmp_path: Path, monkeypatch) -> None:
    sent: list[dict] = []
    monkeypatch.setattr("conductor.webhook.notify_extra_targets", lambda *, status: sent.append(status) or [])
    sus = _auto(tmp_path, gate="rules.fixtures")
    (tmp_path / "trust_eval.json").write_text(json.dumps(_passing("rules.fixtures")), encoding="utf-8")
    msg = suspension.auto_suspend_quietly(tmp_path)
    assert msg.startswith("no zero-tolerance breach; resumed " + sus["id"])
    assert [s["type"] for s in sent] == ["autonomy_resumed"] and suspension.active(tmp_path) == []


def test_a_suspension_is_due_three_days_after_it_and_its_gates_are_held(tmp_path: Path) -> None:
    at = datetime(2026, 12, 16, 19, 39, tzinfo=UTC)
    sus = _auto(tmp_path, at=at)
    assert suspension.due(sus) == at + timedelta(days=3)
    suspension.suspend(reason=REASON, by="cli", output_dir=tmp_path)
    assert suspension.held_gates(tmp_path) == {"evidence.seeded_recall"}


def test_suspend_with_none_by(tmp_path: Path) -> None:
    row = suspension.suspend(reason=REASON, by=None, output_dir=tmp_path)
    assert row["by"] == "cli"
    assert len(suspension.active(tmp_path)) == 1



def test_an_unusable_conductor_model_does_not_abort_the_session(monkeypatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    import conductor.session as cs

    monkeypatch.setattr(cs, "load_ecosystem_config", lambda: SimpleNamespace(repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(cs, "sync_mirrors", lambda: [])
    monkeypatch.setattr(cs, "conductor_agent", lambda: (_ for _ in ()).throw(ValueError("bad model id")))
    got = cs.run_rest_session(force=True, dry_run=True, enable_pr_review=False, enable_draft_prs=False,
                              send_webhook=False, ingest_rag=False, output_dir=tmp_path)
    assert isinstance(got, dict) and got.get("status", {}).get("run_id")


def test_a_bare_string_gate_is_one_gate_not_its_characters(tmp_path: Path) -> None:
    # `list("gate1")` splits the string into characters; a bare gate id must be recorded as one gate
    row = suspension.suspend(reason="", by="auto:evidence.seeded_recall", gates="evidence.seeded_recall",
                             output_dir=tmp_path)
    assert row["gates"] == ["evidence.seeded_recall"]
    assert suspension.held_gates(tmp_path) == {"evidence.seeded_recall"}


def test_a_gate_report_stamped_ahead_of_the_clock_is_refused(tmp_path: Path) -> None:
    """pack-ai-code-auditor-e2f1821991: a report stamped up to MAX_GATES_AGE in the future passed the
    freshness check, so it stayed accepted for about twice the age limit. A future stamp beyond a small
    clock-skew tolerance is refused; a stamp a few seconds ahead (ordinary skew) is still accepted."""
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    row = suspension.suspend(reason=REASON, now=now - timedelta(hours=2), output_dir=tmp_path)
    ahead = _green()
    ahead["at"] = (now + timedelta(minutes=30)).isoformat()
    with pytest.raises(suspension.ResumeRefused, match="not fresh"):
        suspension.resume(row["id"], reason=REASON, gates_report=ahead, output_dir=tmp_path, now=now)
    skewed = _green()
    skewed["at"] = (now + timedelta(seconds=5)).isoformat()
    suspension.resume(row["id"], reason=REASON, gates_report=skewed, output_dir=tmp_path, now=now)


@pytest.mark.parametrize("scope", ["r/ssrf/claude-code:claude-opus-5.5/extra", "smk762/r/ssrf/*", "", "/ssrf/*",
                                   "r//*", "r/ssrf/"])
def test_the_cli_refuses_a_scope_it_would_have_to_guess_at(tmp_path: Path, monkeypatch, scope: str) -> None:
    """A fourth part was dropped and an empty one read as any, so the suspension wasn't the one asked for."""
    import cli

    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr("sys.argv", ["ai-audit", "autonomy", "suspend", "--scope", scope, "--reason", REASON])
    with pytest.raises(SystemExit, match="repo/class/agent"):
        cli.main()
    assert suspension.active(tmp_path) == []


@pytest.mark.parametrize(("scope", "want"), [("r", ("r", "*", "*")), ("r/ssrf", ("r", "ssrf", "*")),
                                             ("*/*/*", ("*", "*", "*"))])
def test_the_cli_still_takes_a_short_scope(tmp_path: Path, monkeypatch, scope: str, want: tuple[str, ...]) -> None:
    import cli

    monkeypatch.delenv("AI_AUDIT_AUTH_TOKEN", raising=False)
    monkeypatch.setattr(cli, "load_ecosystem_config", lambda: SimpleNamespace(
        auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr("sys.argv", ["ai-audit", "autonomy", "suspend", "--scope", scope, "--reason", REASON])
    cli.main()
    (row,) = suspension.active(tmp_path)
    assert (row["repo"], row["finding_class"], row["agent"]) == want
