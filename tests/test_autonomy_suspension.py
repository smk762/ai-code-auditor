"""The autonomy kill switch (#273): a suspended scope opens nothing and accepts no agent writes; a zero-tolerance
breach suspends and notifies; resume waits for the zero-tolerance gates and the ones that suspended it; the record is append-only."""
from __future__ import annotations

import inspect
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
