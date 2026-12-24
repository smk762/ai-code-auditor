"""The nightly run of the Bombadil ingest (auditor/bombadil_nightly.py)."""
from __future__ import annotations

import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

import pipelines.nightly_repo_audit as nightly
from auditor import bombadil, bombadil_nightly, watchdog
from auditor.agent_pack import list_packs, update_pack_status
from auditor.bombadil import BombadilError, GitHub, Mirror, ingest
from auditor.db import AuditRun, FindingRecord
from tests.test_bombadil import TRACE, _GitHub, _mirror, _zip
from tests.test_nightly_repo_audit_batch4 import _harness

NOW = datetime.now(UTC)
WF = "bombadil-nightly.yml"
PROPERTIES = {"noUncaughtExceptions", "noHorizontalScroll", "noHttpErrorCodes", "noResourceLeak"}


def _audit_run(memdb, run_id: str, at: datetime) -> None:
    with memdb() as s:
        s.add(AuditRun(run_id=run_id, pipeline="repo-audit", status="success", started_at=at, finished_at=at,
                       metadata_json={"scanned_repos": ["argus-studio"]}))


def _on_page(memdb, run_id: str) -> set[str]:
    with memdb() as s:
        return {r.title for r in s.execute(select(FindingRecord).where(
            FindingRecord.run_id == run_id, FindingRecord.source == "bombadil")).scalars()} - {"leakCheck"}


def _ingest(mirror: Mirror, out: Path, gh: _GitHub):
    return lambda repo, timeout_s: ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")


def _failing(status: list[watchdog.Check]) -> set[str]:
    return {c.name for c in status if c.status == "fail"}


# ── where it runs ────────────────────────────────────────────────────────────

def test_the_nightly_pipeline_ingests_after_its_run_is_recorded_and_before_the_loop_starts(tmp_path, monkeypatch) -> None:
    import auditor.night_start
    import auditor.pack_classes

    order: list[str] = []

    def step(name: str):
        return lambda *a, **k: order.append(name)

    _harness(tmp_path, monkeypatch, lambda repo, llm=None, unreviewed=None, lease_events=None: ([], []))
    monkeypatch.setattr(nightly, "record_run_finish", step("recorded"))
    monkeypatch.setattr(bombadil_nightly, "run_quietly", step("bombadil"))
    monkeypatch.setattr(auditor.pack_classes, "run_quietly", step("classes"))
    monkeypatch.setattr(auditor.night_start, "packs_ready", step("loop"))
    nightly.run()
    assert order == ["recorded", "bombadil", "classes", "loop"]


# ── the findings stay on the page ────────────────────────────────────────────

def test_findings_follow_the_newest_run_and_a_failed_ingest_keeps_them(memdb, tmp_path: Path) -> None:
    mirror, out, gh = _mirror(tmp_path), tmp_path / "reports", _GitHub(_zip(TRACE))
    _audit_run(memdb, "night-1", NOW - timedelta(days=3))
    assert bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))["failed"] == []
    assert _on_page(memdb, "night-1") == PROPERTIES

    def github_down(repo: str, timeout_s: float):
        def refuse(path: str) -> bytes:
            raise BombadilError("GitHub unreachable")
        return ingest([mirror], output_dir=out, github=GitHub(opener=refuse), public_base_url="")

    _audit_run(memdb, "night-2", NOW - timedelta(days=2))
    assert bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=github_down)["failed"] == ["argus-studio"]
    assert _on_page(memdb, "night-2") == PROPERTIES
    assert bombadil.carry_forward(lambda repo, wf: True) == 0  # a second ingest on one run copies nothing twice
    # read again, the workflow's findings replace the copies; a green night clears them, and they stay cleared
    gh.trace = _zip('{"url":"http://127.0.0.1:4173/","violations":[{"name":"onlyThis","violation":{}}]}')
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))
    assert _on_page(memdb, "night-2") == {"onlyThis"}
    _audit_run(memdb, "night-3", NOW - timedelta(days=1))
    gh.conclusion = "success"
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))
    assert _on_page(memdb, "night-3") == set()


def test_a_deleted_workflows_findings_are_not_carried(memdb, tmp_path: Path) -> None:
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, _GitHub(_zip(TRACE))))
    wf = mirror.path / ".github" / "workflows" / WF
    wf.rename(wf.with_name("renamed-nightly.yml"))
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=lambda repo, timeout_s: {})
    assert _on_page(memdb, "night-2") == set()


# ── one bad repo, one bad night ──────────────────────────────────────────────

def _named(tmp_path: Path, name: str) -> Mirror:
    root = tmp_path / name
    root.mkdir()
    return Mirror(name, f"smk762/{name}", _mirror(root).path)


def test_each_failure_is_its_own_repos_and_the_watchdog_says_so(memdb, tmp_path: Path) -> None:
    mirrors = [_named(tmp_path, n) for n in ("crash", "hang", "odd", "good")]
    mirrors.append(Mirror("absent", "smk762/absent", tmp_path / "nowhere"))
    asked: list[str] = []

    def runner(repo: str, timeout_s: float):
        asked.append(repo)
        if repo == "crash":
            raise RuntimeError("the ingest ended with exit code 1 and no result")
        if repo == "hang":
            raise subprocess.TimeoutExpired("x", timeout_s)
        if repo == "odd":
            return {"skipped": [{"repo": repo, "workflow": WF, "reason": f"{WF} failed with no trace"}]}
        return {"skipped": [{"repo": repo, "workflow": WF, "reason": f"no completed run of {WF}"}]}

    got = bombadil_nightly.run_quietly(tmp_path, mirrors=mirrors, runner=runner)
    assert asked == ["crash", "hang", "odd", "good"] and got["failed"] == ["crash", "hang"]
    seen = watchdog.check_bombadil(output_dir=tmp_path)
    assert _failing(seen) == {"bombadil:crash", "bombadil:hang"}
    # a run that failed with nothing to read, and a mirror that isn't there: a notice each, sent once
    assert {c.name for c in seen if c.status == "warn" and c.alert_key} == {"bombadil:odd", "bombadil:mirrors"}
    assert str(tmp_path) not in " ".join(c.detail for c in seen)  # the report is served without login


def test_the_step_stops_when_its_time_is_spent(memdb, tmp_path: Path) -> None:
    mirrors = [_named(tmp_path, n) for n in ("a", "b", "c")]
    now = [0.0]
    given: list[float] = []

    def slow(repo: str, timeout_s: float):
        given.append(timeout_s)
        now[0] += bombadil_nightly.NIGHT_TIMEOUT_S * 0.75
        return {}

    got = bombadil_nightly.run_quietly(tmp_path, mirrors=mirrors, runner=slow, clock=lambda: now[0])
    assert given == [bombadil_nightly.REPO_TIMEOUT_S, bombadil_nightly.NIGHT_TIMEOUT_S * 0.25]
    assert got["failed"] == ["c"]


def test_a_hung_ingest_is_killed_and_a_crash_has_no_result(tmp_path: Path, monkeypatch) -> None:
    cli = tmp_path / "cli.py"
    monkeypatch.setattr(bombadil_nightly, "CLI", cli)
    cli.write_text("import time\ntime.sleep(60)\n")
    with pytest.raises(subprocess.TimeoutExpired):
        bombadil_nightly.ingest_repo("r", 0.5)
    cli.write_text("raise SystemExit('no database')\n")
    with pytest.raises(RuntimeError, match="exit code 1 and no result"):
        bombadil_nightly.ingest_repo("r", 30)
    # a workflow's error exits 1 with the result printed: that result is used
    cli.write_text("import json, sys\nprint(json.dumps({'argv': sys.argv[1:]}))\nsys.exit(1)\n")
    assert bombadil_nightly.ingest_repo("r", 30) == {"argv": ["bombadil", "--repo", "r", "--json"]}


def test_nothing_it_does_fails_the_night(tmp_path: Path, monkeypatch) -> None:
    def boom():
        raise ValueError("mirrors must be a list of mappings")

    monkeypatch.setattr(bombadil_nightly, "mirrors_from_config", boom)
    assert "ValueError" in bombadil_nightly.run_quietly(tmp_path)["error"]


def test_an_ingest_that_stopped_running_fails_the_watchdog(tmp_path: Path) -> None:
    assert "bombadil" in watchdog.CHECKS and watchdog.RUNNERS["bombadil"] is watchdog.check_bombadil
    [never] = watchdog.check_bombadil(output_dir=tmp_path)
    assert (never.status, never.alert_key) == ("warn", "never")
    bombadil_nightly.run_quietly(tmp_path, mirrors=[])
    [fresh] = watchdog.check_bombadil(output_dir=tmp_path)
    assert fresh.status == "ok"
    late = datetime.now(UTC) + timedelta(hours=bombadil_nightly.STALE_H + 1)
    [stale] = watchdog.check_bombadil(output_dir=tmp_path, now=late)
    assert (stale.status, stale.alert_key) == ("fail", "stale")
    (tmp_path / bombadil_nightly.REPORT_NAME).write_text("[]")
    [bad] = watchdog.check_bombadil(output_dir=tmp_path)
    assert bad.status == "fail"


# ── one pack per property ────────────────────────────────────────────────────

def test_a_property_that_fails_every_night_is_one_pack_also_after_it_resolves(memdb, tmp_path: Path) -> None:
    _audit_run(memdb, "night-1", NOW)
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    gh = _GitHub(_zip('{"url":"http://127.0.0.1:4173/","violations":[{"name":"noResourceLeak","violation":{}}]}'))
    gh.leak = "success"

    def night(run_id: int) -> dict:
        gh.run_id = run_id
        return ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")

    [pack] = night(1)["packs"]
    assert night(2)["packs"] == [pack]
    assert night(2)["packs"] == []  # the same run read again
    assert [p["id"] for p in list_packs(out, kind="bombadil")] == [pack]
    update_pack_status(out, pack, "resolved", override_reason="the fix is validated and its PR is open")
    # the same run read again, then new failing runs while the fix waits for its merge: no new pack
    for run_id in (2, 3, 4):
        got = night(run_id)
        assert got["packs"] == [] and [h["title"] for h in got["held"]] == ["noResourceLeak"]
        assert len(got["findings"]) == 1  # still on the findings page
    assert len(list_packs(out, kind="bombadil")) == 1
    # still failing once the hold is over: the fix didn't hold, and that is new work
    index = out / "agent_packs" / "INDEX.json"
    entry = list_packs(out, kind="bombadil")[0]
    old = (datetime.now(UTC) - timedelta(days=bombadil.RESOLVED_HOLD_DAYS, hours=1)).isoformat()
    index.write_text(index.read_text().replace(entry["status_updated_at"], old))
    [again] = night(5)["packs"]
    assert again != pack
    assert night(6)["packs"] == [again]


def test_packs_that_could_not_be_written_are_an_error(memdb, tmp_path: Path, monkeypatch) -> None:
    import auditor.agent_pack

    def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(auditor.agent_pack, "emit_packs_from_findings", full)
    _audit_run(memdb, "night-1", NOW)
    got = ingest([_mirror(tmp_path)], output_dir=tmp_path / "reports", github=GitHub(opener=_GitHub(_zip(TRACE))),
                 public_base_url="")
    assert got["errors"] == [{"repo": "argus-studio", "error": "packs not written: OSError"}]
