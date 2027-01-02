"""History replay (#63): stored runs re-emitted into scratch, compared with the real packs."""
from __future__ import annotations

import hashlib
import json
import socket
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from auditor import history_replay as hr
from auditor import trust_eval
from auditor.agent_pack import (
    AgentCodingPack,
    emit_packs_from_findings,
    load_pack,
    upsert_index_entries,
    write_pack,
)
from auditor.db import AuditRun, Base, FindingRecord

T0 = datetime(2026, 11, 14, 17, 30, tzinfo=UTC)
CODE = "/m/x/app.py"


def day(n: float) -> datetime:
    return T0 + timedelta(days=n)


def run_id(n: int) -> str:
    return "repo-audit-" + day(n).strftime("%Y%m%d%H%M%S%f")


class World:
    """A temp audit DB and a real packs dir built the way the nightly pipeline built them."""

    def __init__(self, tmp: Path):
        self.engine = create_engine(f"sqlite:///{tmp / 'audit.db'}")
        Base.metadata.create_all(self.engine)
        self.out = tmp / "reports"
        self.out.mkdir()

    def scan(self, n: int, findings: list[tuple[str, str, int]], *, repos=("x",), unreviewed=None,
             emit: bool = True) -> str:
        rid = run_id(n)
        with Session(self.engine) as s:
            s.add(AuditRun(run_id=rid, pipeline="repo-audit", status="success", started_at=day(n),
                           metadata_json={"scanned_repos": list(repos),
                                          "extra": {"unreviewed_files": unreviewed or {}}}))
            for path, title, line in findings:
                s.add(FindingRecord(run_id=rid, repo="x", file_path=path, line=line, finding_type="bug",
                                    severity="HIGH", title=title, source="llm", created_at=day(n)))
            s.commit()
        if emit:  # what the real system did with the run
            emit_packs_from_findings([hr.finding_from_row({"repo": "x", "file_path": p, "line": ln, "finding_type": "bug",
                                                           "severity": "HIGH", "title": t, "source": "llm",
                                                           "created_at": day(n)}) for p, t, ln in findings],
                                     output_dir=self.out, kind="nightly", run_id=rid)
        return rid

    def status(self, pid: str, status: str, note: str, when: datetime) -> None:
        """A status change as an agent made it, dated *when*."""
        data = load_pack(self.out, pid)
        pack = AgentCodingPack.from_dict(data)
        pack.status, pack.status_note, pack.status_updated_at = status, note, when.isoformat()
        pack.status_history.append({"status": status, "note": note, "at": when.isoformat()})
        write_pack(pack, self.out, preserve_status=False)
        upsert_index_entries(self.out, [pack])

    def replay(self, **kw):
        with Session(self.engine) as s:
            return hr.run(self.out, session=s, landings=False, **kw)

    def pid(self, title: str) -> str:
        return next(p["work_item_id"] for p in hr.load_real_packs(self.out) if p["narrative"]["title"] == title)


def _tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            h.update(str(p.relative_to(root)).encode() + p.read_bytes())
    return h.hexdigest()


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_a, **_k):
        raise AssertionError("the history replay opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_a_faithful_history_is_reproduced_with_its_lifecycle_and_links(world: World, no_network) -> None:
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10), (CODE, "Unbounded retry loop on timeout", 40)])
    fixed = world.pid("Pickle loaded with weights_only=False")
    world.status(fixed, "claimed", "", day(0.2))
    world.status(fixed, "resolved", "validate_patch passed (repo=x, tool=pytest, evidence=repro)", day(0.3))
    # the next scan rewords both: the open one merges, the resolved one comes back as a recurrence
    world.scan(1, [(CODE, "Pickle loaded with weights_only=False again", 11),
                   (CODE, "Unbounded retry loop on timeout errors", 41)])
    rep = world.replay()
    ident = rep["identity"]
    assert ident["real"] == 3 and ident["same_id"] == 3 and ident["rate"] == 1.0
    assert ident["real_only"] == ident["replay_only"] == 0
    rc = rep["recurrence"]
    assert rc["same_link"] == 1 and rc["agreement"] == 1.0 and rc["linked_real"] == rc["linked_replay"] == 1
    assert rep["lifecycle_events"]["applied"] == 2


def test_the_replay_never_writes_the_real_packs_or_the_db(world: World, no_network) -> None:
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10)])
    world.status(world.pid("Pickle loaded with weights_only=False"), "claimed", "", day(0.2))
    world.scan(1, [(CODE, "Some other bug in the parser", 80)])
    packs_before = _tree_digest(world.out / "agent_packs")
    with Session(world.engine) as s:
        rows_before = s.execute(select(func.count()).select_from(FindingRecord)).scalar()
    world.replay()
    assert _tree_digest(world.out / "agent_packs") == packs_before
    assert sorted(p.name for p in world.out.iterdir()) == ["agent_packs", hr.REPORT_NAME]
    with Session(world.engine) as s:
        assert s.execute(select(func.count()).select_from(FindingRecord)).scalar() == rows_before
        # the DB is read in a read-only transaction: a write in it is refused
        hr.load_runs(s)
        hr._read_only(s)
        with pytest.raises(OperationalError):
            s.execute(FindingRecord.__table__.insert().values(
                run_id="r", repo="x", file_path="a", line=1, finding_type="bug", severity="LOW", title="t",
                source="llm", created_at=T0))


def test_read_only_does_not_leak_to_the_next_session_on_the_pooled_connection(tmp_path: Path) -> None:
    # one pooled connection: the next session gets the very connection the replay read on
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", pool_size=1, max_overflow=0)
    Base.metadata.create_all(engine)
    row = FindingRecord.__table__.insert().values(
        run_id="r", repo="x", file_path="a", line=1, finding_type="bug", severity="LOW", title="t",
        source="llm", created_at=T0)
    with Session(engine) as s:
        hr.load_runs(s)
        hr._read_only(s)
        with pytest.raises(OperationalError):
            s.execute(row)
    with Session(engine) as s:
        s.execute(row)
        s.commit()
        assert s.execute(select(func.count()).select_from(FindingRecord)).scalar() == 1


def test_read_only_never_touches_a_connection_the_session_already_let_go(tmp_path: Path) -> None:
    """pack-ai-code-auditor-585d0658c9: the switch-off runs while the connection is being handed back, not after.
    With NullPool the connection is closed on checkin, so a reset after it raised from the session's close."""
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", poolclass=NullPool)
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        s.add(AuditRun(run_id="r", pipeline="repo-audit", status="success", started_at=T0,
                       metadata_json={"scanned_repos": ["x"]}))
        s.add(FindingRecord(run_id="r", repo="x", file_path="a", line=1, finding_type="bug", severity="LOW",
                            title="t", source="llm", created_at=T0))
        s.commit()
    with Session(engine) as s:
        runs = hr.load_runs(s)
        assert [r.run_id for r in runs] == ["r"]  # the read path really ran
        assert [(f["file_path"], f["title"]) for f in runs[0].findings] == [("a", "t")]
        s.commit()  # ends the read-only transaction: must not run SQL on the closed connection
    with Session(engine) as s:
        s.execute(FindingRecord.__table__.insert().values(
            run_id="r", repo="x", file_path="b", line=2, finding_type="bug", severity="LOW", title="t2",
            source="llm", created_at=T0))
        s.commit()
    with Session(engine) as s:
        rows = s.execute(select(FindingRecord.file_path, FindingRecord.line)
                         .order_by(FindingRecord.file_path)).all()
        assert rows == [("a", 1), ("b", 2)]


def test_landings_only_read_the_mirrors(world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    mirror = tmp_path / "mirrors" / "x"
    subprocess.run(["git", "init", "-q", "-b", "dev", str(mirror)], check=True)
    monkeypatch.setattr("auditor.repo_paths.mirror_paths", lambda *_a, **_k: {"x": mirror})
    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy(cmd, *a, **k):
        calls.append(list(cmd))
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10)])
    with Session(world.engine) as s:
        hr.run(world.out, session=s, landings=True)
    git = [c[1] for c in calls if c and c[0] == "git"]
    assert git and set(git) <= {"rev-parse", "log"}


def test_system_changes_are_not_replayed_and_agent_ones_are(world: World) -> None:
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10)])
    pid = world.pid("Pickle loaded with weights_only=False")
    world.status(pid, "obsolete", "gc (not_rescanned): not reported by the last 2 nightly scans", day(0.5))
    world.status(pid, "wontfix", "false positive: the loader is only fed our own files", day(0.6))
    events, skipped = hr.lifecycle_events(hr.load_real_packs(world.out))
    assert [e["status"] for e in events] == ["wontfix"] and skipped == {"gc": 1}


def test_runs_whose_packs_the_real_dir_lost_are_left_out(world: World) -> None:
    world.scan(0, [(CODE, "An old bug from a wiped pack dir", 5)], emit=False)
    world.scan(1, [(CODE, "Pickle loaded with weights_only=False", 10)])
    rep = world.replay()
    assert rep["runs_without_packs"] == [run_id(0)] and rep["runs"] == 1
    assert rep["identity"]["rate"] == 1.0


def test_a_pack_born_outside_the_replayed_runs_is_seeded_with_its_lifecycle(world: World) -> None:
    # a merge refresh made this pack between the nightly runs and an agent fixed it; the next nightly
    # reported it again, so the real emit linked the comeback to it
    merge = AgentCodingPack.from_dict({
        "work_item_id": "pack-x-0123456789", "kind": "diff_audit", "repo": {"name": "x"},
        "location": {"file_path": CODE, "line": 10}, "narrative": {"title": "Pickle loaded with weights_only=False"},
        "provenance": {"run_id": f"merge-x-{int(day(0.5).timestamp())}", "detected_at": day(0.5).isoformat()}})
    world.scan(0, [(CODE, "Unrelated finding elsewhere", 90)])
    write_pack(merge, world.out)
    upsert_index_entries(world.out, [merge])
    world.status(merge.work_item_id, "resolved", "validate_patch passed (repo=x, tool=pytest, evidence=repro)",
                 day(0.6))
    world.scan(1, [(CODE, "Pickle loaded with weights_only=False here", 11)])
    rep = world.replay()
    assert rep["seeded_packs"] == 1
    assert rep["identity"]["same_id"] == rep["identity"]["real"] == 2
    assert rep["recurrence"]["same_link"] == 1 and rep["recurrence"]["linked_real"] == 1


def test_a_merge_pack_later_absorbed_by_a_nightly_run_is_still_seeded(world: World) -> None:
    """When an open merge-refresh pack (with ``merge-<repo>-<epoch>-<hex8>`` run id) absorbs multiple later nightly
    repeats, ``emit_packs_from_findings`` overwrites its ``provenance.run_id`` and ``kind='nightly'`` while keeping
    ``first_run_id`` / ``first_detected_at``. The replay must seed it at its true birth time before the first
    absorbing nightly scan, merge both repeats into the same id without leaving ``replay_only`` duplicates, and link
    downstream recurrences cleanly."""
    world.scan(0, [(CODE, "Unrelated finding elsewhere", 90)])
    merge_packs = emit_packs_from_findings(
        [hr.finding_from_row({"repo": "x", "file_path": CODE, "line": 10, "finding_type": "bug", "severity": "HIGH",
                              "title": "Pickle loaded with weights_only=False", "source": "llm",
                              "created_at": day(0.5)})],
        output_dir=world.out, kind="diff_audit", run_id=f"merge-x-{int(day(0.5).timestamp())}-a1b2c3d4",
    )
    merge_id = merge_packs[0].work_item_id
    # Nightly scans 1 and 2 both repeat the open merge-refresh pack and absorb into merge_id.
    world.scan(1, [(CODE, "Pickle loaded with weights_only=False", 11)])
    world.scan(2, [(CODE, "Pickle loaded with weights_only=False", 12)])
    stored = load_pack(world.out, merge_id)
    assert stored is not None
    assert stored["kind"] == "nightly" and stored["provenance"]["run_id"] == run_id(2)
    assert stored["provenance"]["first_run_id"].endswith("-a1b2c3d4")
    # Resolve the absorbed pack, then have scan 3 report a comeback so recurrence_of must link to merge_id.
    world.status(merge_id, "resolved", "validate_patch passed (repo=x, tool=pytest, evidence=repro)", day(2.3))
    world.scan(3, [(CODE, "Pickle loaded with weights_only=False again", 13)])
    rep = world.replay()
    assert rep["seeded_packs"] == 1
    assert rep["identity"]["real"] == rep["identity"]["replay"] == rep["identity"]["same_id"] == 3
    assert rep["identity"]["real_only"] == rep["identity"]["replay_only"] == 0
    assert rep["identity"]["rate"] == 1.0
    assert rep["recurrence"]["same_link"] == 1 and rep["recurrence"]["agreement"] == 1.0


def test_an_unabsorbed_outside_seed_is_not_counted_as_same_id(world: World) -> None:
    """An absorbed outside-born seed placed into scratch that no replayed nightly finding actually merges into stays
    ``kind='diff_audit'`` and must not be counted in ``identity.same_id`` or compared in ``recurrence``."""
    exact_title = "Pickle loaded with weights_only=False in model loader"
    world.scan(0, [(CODE, exact_title, 10)])
    # In reality run 0's pack was closed by a class guard (a system note not replayed) and run 1 absorbed into a
    # partial-title merge pack instead; during replay, run 0's pack stays open with a higher reworded_score (1.0), so
    # run 1 merges into run 0's pack and leaves the merge seed unabsorbed in scratch.
    p0 = world.pid(exact_title)
    world.status(p0, "claimed", "agent working", day(0.3))
    world.status(p0, "resolved", "class_guard (rule: S301)", day(0.4))
    merge_packs = emit_packs_from_findings(
        [hr.finding_from_row({"repo": "x", "file_path": CODE, "line": 15, "finding_type": "bug", "severity": "HIGH",
                              "title": "Pickle loaded with weights_only=False", "source": "llm",
                              "created_at": day(0.5)})],
        output_dir=world.out, kind="diff_audit", run_id="bombadil-x-9876543210",
    )
    merge_id = merge_packs[0].work_item_id
    assert merge_id != p0
    world.scan(1, [(CODE, exact_title, 10)])
    rep = world.replay()
    assert rep["seeded_packs"] == 1
    # Replay kept p0 open and merged scan 1 into p0 (rep_set=[p0]), whereas real has real_set=[p0, merge_id];
    # merge_id remained unabsorbed in scratch and must NOT be counted in same_id!
    assert rep["identity"]["real"] == 2
    assert rep["identity"]["replay"] == 1
    assert rep["identity"]["same_id"] == 1
    assert rep["identity"]["real_only"] == 1
    assert rep["identity"]["real_only_examples"][0]["id"] == merge_id
    assert rep["identity"]["real_only_examples"][0]["reason"] == "different_merge_target"
    assert rep["recurrence"]["packs_compared"] == 1


def test_a_miss_names_its_reason(world: World) -> None:
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10), ("/m/x/b.py", "Unrelated bug", 3)])
    world.scan(1, [(CODE, "Pickle loaded with weights_only=False again", 11)])
    # in reality that repeat merged into a pack whose record is gone (no replayed finding was born as it)
    pid = world.pid("Pickle loaded with weights_only=False again")
    data = load_pack(world.out, pid)
    (world.out / "agent_packs" / f"{pid}.yaml").unlink()
    (world.out / "agent_packs" / f"{pid}.md").unlink()
    data["work_item_id"] = "pack-x-ffffffffff"
    write_pack(AgentCodingPack.from_dict(data), world.out)
    rep = world.replay()
    ident = rep["identity"]
    assert ident["real"] == 2 and ident["same_id"] == 1 and ident["same_key_other_id"] == 1
    assert ident["real_only_by_reason"] == {"target_born_outside_replay": 1}
    assert ident["replay_only_by_reason"] == {"real_merged_it_elsewhere": 1}


def _resolve(world: World, title: str, when: float, evidence: str = "repro") -> None:
    world.status(world.pid(title), "resolved", f"validate_patch passed (repo=x, tool=pytest, evidence={evidence})",
                 day(when))


def test_a_blind_scan_never_counts_as_a_fix_sticking_or_coming_back(world: World) -> None:
    title = "Pickle loaded with weights_only=False"
    world.scan(0, [(CODE, title, 10)])
    _resolve(world, title, 0.3)
    # blind to the file: silent about it, and a row it shouldn't have doesn't count either
    world.scan(1, [], unreviewed={"x": ["app.py"]}, emit=False)
    world.scan(2, [(CODE, title, 10)], unreviewed={"x": ["app.py"]}, emit=False)
    fs = world.replay()["fixes_stuck"]
    assert fs["by_evidence"]["repro"] == {**fs["by_evidence"]["repro"], "resolved": 1, "observed": 0,
                                          "blind_only": 1, "stuck": 0, "rereported": 0}
    assert fs["by_evidence"]["repro"]["stuck_rate"] is None


def test_fixes_that_stuck_and_came_back_by_evidence_kind(world: World) -> None:
    world.scan(0, [(CODE, "Pickle loaded with weights_only=False", 10), (CODE, "Retry loop never gives up", 40),
                   ("/m/x/b.py", "Token logged in plain text", 3)])
    _resolve(world, "Pickle loaded with weights_only=False", 0.3)
    _resolve(world, "Retry loop never gives up", 0.3, "waiver")
    world.status(world.pid("Token logged in plain text"), "resolved", "Already fixed on dev", day(0.4))
    world.scan(1, [(CODE, "Retry loop never gives up on timeouts", 41)], unreviewed={"x": ["b.py"]})
    world.scan(2, [])
    fs = world.replay()["fixes_stuck"]
    by = fs["by_evidence"]
    assert (by["repro"]["stuck"], by["repro"]["observed"]) == (1, 1)
    assert (by["waiver"]["rereported"], by["waiver"]["stuck_rate"]) == (1, 0.0)
    assert [(r["evidence"], r["title"]) for r in fs["rereported"]] == [("waiver", "Retry loop never gives up")]
    assert (by["manual"]["stuck"], by["manual"]["observed"]) == (1, 1)  # run 2 reviewed b.py and was silent


def test_not_replayed_says_why() -> None:
    assert set(hr.NOT_REPLAYED) == {"classification", "class_packs", "pack_gc"}
    assert all(why.startswith("not replayed: ") for why in hr.NOT_REPLAYED.values())


def test_the_identity_gate_is_informational_and_never_passes_below_its_sample() -> None:
    now = datetime.now(UTC).isoformat()

    def gate(rep):
        return {g.id: g for g in trust_eval.build_gates({}, None, history_replay=rep)}["replay.identity"]

    assert gate(None).status == "insufficient"
    assert gate({"generated_at": now, "identity": {"rate": 1.0, "real": 99}}).status == "insufficient"
    assert gate({"generated_at": now, "identity": {"rate": 0.97, "real": 4000}}).status == "pass"
    old = (datetime.now(UTC) - timedelta(days=9)).isoformat()
    stale = gate({"generated_at": old, "identity": {"rate": 0.97, "real": 4000}})
    assert stale.status == "insufficient" and "days old" in stale.note
    assert "replay.identity" in trust_eval.INFORMATIONAL


def test_the_report_is_gitignored() -> None:
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(["git", "check-ignore", "-q", f"reports/{hr.REPORT_NAME}"], cwd=root, check=False)
    assert r.returncode == 0


def test_evaluate_reads_the_replay_report(tmp_path: Path) -> None:
    (tmp_path / hr.REPORT_NAME).write_text(json.dumps(
        {"generated_at": datetime.now(UTC).isoformat(), "identity": {"rate": 0.5, "real": 200}}))
    g = {x["id"]: x for x in trust_eval.evaluate(tmp_path, record=False)["gates"]}["replay.identity"]
    assert g["status"] == "fail" and g["informational"] and g["n"] == 200


def test_recurrence_counts_each_gc_reopen_event() -> None:
    run = hr.ReplayRun("run-1", T0, ["x"], [])
    real = [{
        "work_item_id": "pack-x-1", "kind": "nightly",
        "provenance": {"run_id": "run-1"},
        "status_history": [
            {"note": "reported again after pack GC (rule: stale)"},
            {"note": "reported again after pack GC (rule: stale)"},
            {"note": "reported again after pack GC closed it (gc)"},
        ],
        "governance": {},
    }]
    replayed = [{"work_item_id": "pack-x-1", "governance": {}}]

    report = hr.recurrence([run], real, replayed)

    assert report["gc_reopens_real"] == 2


def test_replay_does_not_apply_event_to_seed_born_after_event(tmp_path: Path) -> None:
    # Event at t1 (10:00) on a seed born at t2 (11:00), both before run.at (12:00):
    # the seed must not be written before the t1 event runs.
    seed_pack = {
        "work_item_id": "pack-demo-seed1",
        "kind": "nightly",
        "status": "open",
        "repo": {"name": "demo"},
        "provenance": {"run_id": "repo-audit-20261201110000000000", "detected_at": "2026-12-01T11:00:00+00:00"},
        "status_history": [
            {"status": "wontfix", "at": "2026-12-01T10:00:00+00:00", "note": "manual"},
        ],
        "problem": {"title": "t", "summary": "s", "files": ["a.py"]},
        "priority": {"severity": "MEDIUM"},
        "governance": {},
    }
    run = hr.ReplayRun("run-2", datetime(2026, 12, 1, 12, 0, tzinfo=UTC), ["demo"], [])
    res = hr.replay([run], [seed_pack], tmp_path)
    assert res["events"].get("applied", 0) == 0
