"""The nightly run of the Bombadil ingest (auditor/bombadil_nightly.py)."""
from __future__ import annotations

import json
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
from tests.test_bombadil import (
    BINARY,
    CLEAN,
    REACH,
    TRACE,
    VIOLATED,
    _artifact,
    _GitHub,
    _mirror,
    _script_mirror,
    _zip,
)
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


@pytest.mark.parametrize(("artifact", "title"), [
    (_artifact(out=BINARY, trace=CLEAN + VIOLATED), "noUncaughtExceptions"),
    (_artifact(out=BINARY, trace=CLEAN, reach=REACH), "reachCheck"),
])
def test_a_repo_that_runs_bombadil_through_its_own_script_is_ingested_too(
    memdb, tmp_path: Path, artifact: bytes, title: str,
) -> None:
    """argus-mask: its workflow names no Bombadil command, only the script that runs it. Its findings are carried to
    the next run, and a resolved pack holds, as for any other repo."""
    mirror, out, gh = _script_mirror(tmp_path), tmp_path / "reports", _GitHub(artifact)
    out.mkdir()
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    got = bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))
    assert got == {"repos": 1, "failed": [], "findings": 1, "packs": 1, "held": 0}
    assert _on_page(memdb, "night-1") == {title}
    [pack] = list_packs(out, kind="bombadil")
    update_pack_status(out, pack["id"], "resolved", override_reason="the fix is validated and its PR is open")
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=lambda repo, timeout_s: {})
    assert _on_page(memdb, "night-2") == {title}
    gh.run_id += 1
    again = bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))
    assert (again["findings"], again["packs"], again["held"]) == (1, 0, 1)


def test_a_deleted_workflows_findings_are_not_carried(memdb, tmp_path: Path) -> None:
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, _GitHub(_zip(TRACE))))
    wf = mirror.path / ".github" / "workflows" / WF
    wf.rename(wf.with_name("renamed-nightly.yml"))
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=lambda repo, timeout_s: {})
    assert _on_page(memdb, "night-2") == set()


def test_findings_are_kept_when_no_repo_can_be_read(memdb, tmp_path: Path) -> None:
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, _GitHub(_zip(TRACE))))
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    gone = Mirror(mirror.repo, mirror.slug, tmp_path / "nowhere")
    bombadil_nightly.run_quietly(out, mirrors=[gone], runner=lambda repo, timeout_s: {})
    assert _on_page(memdb, "night-2") == PROPERTIES


@pytest.mark.parametrize("sibling", [False, True])
def test_a_workflow_that_does_not_parse_is_a_failure_and_keeps_its_findings(memdb, tmp_path: Path, sibling: bool) -> None:
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, _GitHub(_zip(TRACE))))
    wf = mirror.path / ".github" / "workflows" / WF
    if sibling:
        wf.with_name("second-nightly.yml").write_text(wf.read_text())
    wf.write_text("on: [unclosed\n")
    wf.with_name("other.yml").write_text("on: [unclosed\n")  # not a Bombadil workflow: no failure of this step
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    got = bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=lambda repo, timeout_s: {})
    assert got["failed"] == ["argus-studio"] and got["repos"] == 1
    [seen] = watchdog.check_bombadil(output_dir=out)
    assert seen.status == "fail" and WF in seen.detail and "other.yml" not in seen.detail
    assert _on_page(memdb, "night-2") == PROPERTIES


def test_a_nightly_whose_script_is_gone_is_a_failure_and_keeps_its_findings(memdb, tmp_path: Path) -> None:
    mirror, out = _script_mirror(tmp_path), tmp_path / "reports"
    gh = _GitHub(_artifact(out=BINARY, trace=CLEAN + VIOLATED))
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))
    (mirror.path / "demo" / "bombadil" / "run.sh").unlink()
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    assert bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, gh))["failed"] == ["argus-mask"]
    [seen] = watchdog.check_bombadil(output_dir=out)
    assert seen.status == "fail" and WF in seen.detail
    assert _on_page(memdb, "night-2") == {"noUncaughtExceptions"}


def test_an_empty_mirror_set_is_a_failure_and_keeps_the_findings(memdb, tmp_path: Path) -> None:
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    _audit_run(memdb, "night-1", NOW - timedelta(days=2))
    bombadil_nightly.run_quietly(out, mirrors=[mirror], runner=_ingest(mirror, out, _GitHub(_zip(TRACE))))
    _audit_run(memdb, "night-2", NOW - timedelta(days=1))
    bombadil_nightly.run_quietly(out, mirrors=[])
    [seen] = watchdog.check_bombadil(output_dir=out)
    assert (seen.status, seen.alert_key) == ("fail", "no-mirrors")
    assert _on_page(memdb, "night-2") == PROPERTIES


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


def test_an_unread_repos_notice_keeps_its_key_when_the_wording_changes(memdb, tmp_path: Path) -> None:
    """A GitHub run that failed with no finding is one notice per repo. The reason's wording is not the key, so a
    later night that says the same thing differently is not sent again."""
    mirror = _named(tmp_path, "odd")

    def runner(reason: str):
        def run(repo: str, timeout_s: float):
            return {"skipped": [{"repo": repo, "workflow": WF, "reason": reason}]}
        return run

    bombadil_nightly.run_quietly(tmp_path, mirrors=[mirror], runner=runner(f"{WF} failed with no trace"))
    [seen] = [c for c in watchdog.check_bombadil(output_dir=tmp_path) if c.name == "bombadil:odd"]
    assert seen.status == "warn" and seen.alert_key == "unread:odd"
    assert f"{WF} failed with no trace" in seen.detail and seen.alert_key not in seen.detail
    sent: list[dict] = []
    assert watchdog.alert([seen], tmp_path, notify=sent.append, now=1.0)["notices"] == ["bombadil:odd"]

    bombadil_nightly.run_quietly(tmp_path, mirrors=[mirror],
                                 runner=runner(f"{WF} failed: exit 1, the log was rotated"))
    [again] = [c for c in watchdog.check_bombadil(output_dir=tmp_path) if c.name == "bombadil:odd"]
    assert again.alert_key == seen.alert_key == f"unread:{mirror.repo}"
    assert "the log was rotated" in again.detail and again.detail != seen.detail
    assert watchdog.alert([again], tmp_path, notify=sent.append, now=2.0)["notices"] == []
    assert len(sent) == 1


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


def test_the_nights_child_is_the_real_command(tmp_path: Path, monkeypatch) -> None:
    """``ai-audit bombadil`` itself, in a process of its own, with GitHub and the mirror set faked: its arguments, its
    login check, its log lines kept out of the JSON, and what it stores and writes."""
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    (tmp_path / "trace.zip").write_bytes(_zip(TRACE))
    root = Path(bombadil_nightly.__file__).resolve().parents[1]
    script = tmp_path / "cli.py"
    script.write_text(f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(root)!r})
import cli
from auditor import bombadil
from auditor.db import Base, engine
from tests.test_bombadil import _GitHub
Base.metadata.create_all(engine)
bombadil.mirrors_from_config = lambda *a, repos=None, **k: [
    m for m in [bombadil.Mirror({mirror.repo!r}, {mirror.slug!r}, Path({str(mirror.path)!r}))] if m.repo in repos]
forge = _GitHub(Path({str(tmp_path / "trace.zip")!r}).read_bytes())
real = bombadil.GitHub
bombadil.GitHub = lambda token="": real(token, opener=forge)
cli.main()
""")
    monkeypatch.setattr(bombadil_nightly, "CLI", script)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'audit.db'}")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    got = bombadil_nightly.run(out, mirrors=[mirror])
    [row] = got["repos"]
    assert row["status"] == "ok", row
    assert row["findings"] == row["packs"] == len(list_packs(out, kind="bombadil")) >= len(PROPERTIES)


def test_nothing_it_does_fails_the_night(tmp_path: Path, monkeypatch) -> None:
    real_mirrors_from_config = bombadil_nightly.mirrors_from_config

    def boom():
        raise ValueError("mirrors must be a list of mappings")

    monkeypatch.setattr(bombadil_nightly, "mirrors_from_config", boom)
    assert "ValueError" in bombadil_nightly.run_quietly(tmp_path)["error"]
    # a step that raises every night since it was installed is a failure, not the one notice of "never ran"
    [seen] = watchdog.check_bombadil(output_dir=tmp_path)
    assert (seen.status, seen.alert_key) == ("fail", "raised") and "ValueError" in seen.detail
    assert "list of mappings" not in seen.detail  # the report is served without login
    # and one that can't write that either doesn't raise
    monkeypatch.setattr(bombadil_nightly, "mirrors_from_config", real_mirrors_from_config)
    (tmp_path / "file").write_text("")
    result = bombadil_nightly.run_quietly(tmp_path / "file", mirrors=[])
    assert "NotADirectoryError" in result["error"]


def test_a_child_that_finds_no_workflow_where_the_step_did_is_a_failure(memdb, tmp_path: Path) -> None:
    mirror, empty = _mirror(tmp_path), tmp_path / "empty"
    empty.mkdir()
    got = bombadil_nightly.run_quietly(tmp_path, mirrors=[mirror], runner=lambda repo, timeout_s: ingest(
        [Mirror(mirror.repo, mirror.slug, empty)], output_dir=tmp_path, github=GitHub(opener=_GitHub(b"")),
        public_base_url=""))
    assert got["failed"] == ["argus-studio"]
    [seen] = watchdog.check_bombadil(output_dir=tmp_path)
    assert seen.status == "fail" and "found no nightly Bombadil workflow" in seen.detail


def test_an_ingest_that_stopped_running_fails_the_watchdog(tmp_path: Path) -> None:
    assert "bombadil" in watchdog.CHECKS and watchdog.RUNNERS["bombadil"] is watchdog.check_bombadil
    [never] = watchdog.check_bombadil(output_dir=tmp_path)
    assert (never.status, never.alert_key) == ("warn", "never")
    (tmp_path / "plain").mkdir()  # a mirror with no Bombadil workflow
    bombadil_nightly.run_quietly(tmp_path, mirrors=[Mirror("plain", "smk762/plain", tmp_path / "plain")])
    [fresh] = watchdog.check_bombadil(output_dir=tmp_path)
    assert fresh.status == "ok"
    late = datetime.now(UTC) + timedelta(hours=bombadil_nightly.STALE_H + 1)
    [stale] = watchdog.check_bombadil(output_dir=tmp_path, now=late)
    assert (stale.status, stale.alert_key) == ("fail", "stale")
    (tmp_path / bombadil_nightly.REPORT_NAME).write_text("[]")
    [bad] = watchdog.check_bombadil(output_dir=tmp_path)
    assert bad.status == "fail"


@pytest.mark.parametrize("row", [
    "not-a-row",
    None,
    {},
    {"status": "failed"},
    {"status": "failed", "repo": "argus"},
    {"status": "unread", "repo": "argus"},
    {"repo": "argus", "detail": "gone"},
])
def test_a_malformed_repo_row_is_an_unreadable_report_not_a_crashed_check(tmp_path: Path, row: object) -> None:
    """A repos entry that isn't a mapping, or lacks a key the check reads, used to raise out of the watchdog."""
    report = {"ran_at": datetime.now(UTC).isoformat(), "mirrors": 1, "repos": [row]}
    (tmp_path / bombadil_nightly.REPORT_NAME).write_text(json.dumps(report))
    [seen] = watchdog.check_bombadil(output_dir=tmp_path)
    assert (seen.status, seen.alert_key) == ("fail", "unreadable")
    assert bombadil_nightly.REPORT_NAME in seen.detail


def test_a_stale_report_does_not_read_as_a_repos_failure_clearing(tmp_path: Path) -> None:
    def crash(repo: str, timeout_s: float):
        raise RuntimeError("no result")

    def alert(now: datetime) -> dict[str, list[str]]:
        return watchdog.alert(watchdog.check_bombadil(output_dir=tmp_path, now=now), tmp_path,
                              notify=lambda status: None, now=now.timestamp())

    mirrors = [_named(tmp_path, "crash")]
    bombadil_nightly.run_quietly(tmp_path, mirrors=mirrors, runner=crash)
    now = datetime.now(UTC)
    late = now + timedelta(hours=bombadil_nightly.STALE_H + 1)
    assert alert(now)["sent"] == ["bombadil:crash"]
    assert alert(late) == {"sent": ["bombadil"], "recovered": [], "notices": []}
    bombadil_nightly.run_quietly(tmp_path, mirrors=mirrors, runner=lambda repo, timeout_s: {})
    assert alert(datetime.now(UTC))["recovered"] == ["bombadil", "bombadil:crash"]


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


@pytest.mark.parametrize("stamp", ["", "not-a-time", "None"])
def test_a_resolved_pack_with_no_readable_resolution_time_still_holds(memdb, tmp_path: Path, stamp: str) -> None:
    """An index entry written before ``status_updated_at`` was kept, or hand-edited, has no usable resolution time.
    Reading that as outside the hold window makes a new pack, and a paid session, on every nightly run."""
    _audit_run(memdb, "night-1", NOW)
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    gh = _GitHub(_zip('{"url":"http://127.0.0.1:4173/","violations":[{"name":"noResourceLeak","violation":{}}]}'))

    def night(run_id: int) -> dict:
        gh.run_id = run_id
        return ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")

    [pack] = night(1)["packs"]
    update_pack_status(out, pack, "resolved", override_reason="the fix is validated and its PR is open")
    index = out / "agent_packs" / "INDEX.json"
    entry = list_packs(out, kind="bombadil")[0]
    assert entry["status_updated_at"]  # the index does carry it, so replacing it is the whole edit
    index.write_text(index.read_text().replace(entry["status_updated_at"], stamp))
    for run_id in (2, 3, 4):
        got = night(run_id)
        assert got["packs"] == [] and [h["title"] for h in got["held"]] == ["noResourceLeak"]
    assert [p["id"] for p in list_packs(out, kind="bombadil")] == [pack]


def test_a_run_from_before_the_fix_could_merge_makes_no_pack_however_late_it_is_read(memdb, tmp_path: Path) -> None:
    """The schedule stopped after a failing run, or the audit read it hours later: the date of the run decides. A pack
    here would be work on a fixed bug, and count against the fix as the property coming back."""
    class Dated(_GitHub):
        created_at = ""

        def __call__(self, path: str) -> bytes:
            got = super().__call__(path)
            if "/workflows/" in path:
                got = json.dumps({"workflow_runs": [{**json.loads(got)["workflow_runs"][0],
                                                     "created_at": self.created_at}]}).encode()
            return got

    _audit_run(memdb, "night-1", NOW)
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    gh = Dated(_zip('{"url":"http://127.0.0.1:4173/","violations":[{"name":"noResourceLeak","violation":{}}]}'))
    hold = timedelta(days=bombadil.RESOLVED_HOLD_DAYS)

    def night(run_id: int, at: datetime) -> dict:
        gh.run_id, gh.created_at = run_id, at.strftime("%Y-%m-%dT%H:%M:%SZ")
        return ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")

    [pack] = night(1, NOW - timedelta(days=11))["packs"]
    update_pack_status(out, pack, "resolved", override_reason="the fix is validated and its PR is open")
    index = out / "agent_packs" / "INDEX.json"
    resolved = NOW - timedelta(days=10)
    index.write_text(index.read_text().replace(list_packs(out, kind="bombadil")[0]["status_updated_at"],
                                               resolved.isoformat()))
    got = night(2, resolved + hold - timedelta(hours=1))
    assert got["packs"] == [] and len(got["held"]) == 1 and len(got["findings"]) == 1
    [again] = night(3, resolved + hold + timedelta(hours=1))["packs"]
    assert again != pack


@pytest.mark.parametrize("name", ["ok", "without"])
def test_a_property_whose_name_has_no_word_to_match_is_one_pack_too(memdb, tmp_path: Path, name: str) -> None:
    _audit_run(memdb, "night-1", NOW)
    mirror, out = _mirror(tmp_path), tmp_path / "reports"
    gh = _GitHub(_zip('{"url":"http://127.0.0.1:4173/","violations":[{"name":"%s","violation":{}}]}' % name))
    made = []
    for run_id in (1, 2, 3):
        gh.run_id = run_id
        made += ingest([mirror], output_dir=out, github=GitHub(opener=gh), public_base_url="")["packs"]
    [pack] = list_packs(out, kind="bombadil")
    assert made == [pack["id"]] * 3 and pack["run_id"] == "bombadil-argus-studio-3"


def test_packs_that_could_not_be_written_are_an_error(memdb, tmp_path: Path, monkeypatch) -> None:
    import auditor.agent_pack

    def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(auditor.agent_pack, "emit_packs_from_findings", full)
    _audit_run(memdb, "night-1", NOW)
    got = ingest([_mirror(tmp_path)], output_dir=tmp_path / "reports", github=GitHub(opener=_GitHub(_zip(TRACE))),
                 public_base_url="")
    assert got["errors"] == [{"repo": "argus-studio", "error": "packs not written: OSError"}]
