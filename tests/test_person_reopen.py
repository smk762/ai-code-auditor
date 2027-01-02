"""A person's reopening lasts: no nightly sync and no pack GC closes the pack again on what was known by then
(``auditor/proposal_approval.py``, ``person_close.reopened_at``). Something found after it still does."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import (
    agent_pack,
    agent_tokens,
    audit_api,
    class_packs,
    pack_decisions,
    pack_feedback,
    pack_gc,
    person_close,
    proposal_approval,
    reconsider,
    shared_helper_packs,
    structure,
    untrusted,
    verification_packs,
    verification_targets as vt,
)
from auditor.agent_pack import (
    AgentCodingPack,
    PersonClosed,
    load_pack,
    pack_file_path,
    rebuild_index,
    update_pack_status,
    write_pack,
)
from auditor.trust_metrics import Scan, load_packs
from tests import (
    test_architecture_packs as arch,
    test_class_packs as cls,
    test_extraction as extr,
    test_pack_decisions as page,
    test_pack_gc as gc,
    test_person_close as closing,
    test_readiness_packs as ready,
    test_shared_helper_packs as shared,
    test_spin_workflow as spin,
    test_structure_packs as cyc,
    test_verification_packs as vt_tests,
)
from tests.test_agent_pack import _mk_pack

world, caps, out, api = extr.world, ready.caps, page.out, page.api
NOTE = "The finding holds after all: move the limit out."
NOW = datetime.now(UTC)


def status(o: Path, pid: str) -> str:
    return load_pack(o, pid)["status"]


def reopen(o: Path, pid: str, *, close: str = "obsolete") -> None:
    """A person closes the pack and, later, takes it back to work."""
    why = {"override_reason": "Read it, and it is done already."} if close == "resolved" else {}
    update_pack_status(o, pid, close, "Not worth a change now.", person="token", **why)
    proposal_approval.set_status(o, pid, "open", NOTE, person="token")
    rebuild_index(o)


# ── a proposal the person dismissed or withdrew ──────────────────────────────

class Proposal:
    def __init__(self, world: dict, monkeypatch, kind: str) -> None:
        self.out, self.kind = world["out"], kind
        name = {"extraction": "EXTRACTION", "cycle": "STRUCTURE", "private import": "PRIVATE_IMPORT"}[kind]
        self.file = Path(world["decisions"])
        self.file.parent.mkdir(exist_ok=True)
        made = {"extraction": closing._extraction, "cycle": closing._cycle, "private import": closing._private_import}[kind]
        _, self.pid, self.decide, self.withdraw, self.sync = made(world, monkeypatch)
        monkeypatch.setenv(f"AI_AUDIT_{name}_DECISIONS_PATH", str(self.file))

    def end(self, how: str) -> None:
        self.decide("approved", "token")
        (self.withdraw("token") if how == "withdrawn" else self.decide("dismissed", "token"))
        rebuild_index(self.out)

    def decision(self) -> dict | None:
        return next(iter(json.loads(self.file.read_text())["decisions"].values()), None)

    def answer(self, answer: str = "reopen") -> None:
        reconsider.ask(self.out, self.pid, message="The defect is back in the new code.", agent=page.OPUS)
        shown = pack_decisions.item(self.out, self.pid)["version"]
        pack_decisions.answer(self.out, self.pid, answer=answer, note=NOTE, by="token", version=shown)


ENDED = [("extraction", "dismissed"), ("extraction", "withdrawn"), ("cycle", "dismissed"), ("cycle", "withdrawn"),
         ("private import", "dismissed")]


@pytest.mark.parametrize("way", ["answer", "status"])
@pytest.mark.parametrize("kind,how", ENDED)
def test_reopening_a_proposals_pack_approves_it_again_and_lasts(world: dict, monkeypatch, kind: str, how: str, way: str) -> None:
    p = Proposal(world, monkeypatch, kind)
    p.decide("approved", "token")
    first = p.decision()
    p.end(how)
    ended, closed = p.file.read_text(), load_pack(p.out, p.pid)
    if way == "answer":
        p.answer()
    else:
        proposal_approval.set_status(p.out, p.pid, "open", person="token")
    now = p.decision()
    assert now["status"] == "approved" and {k for k in first if now[k] != first[k]} <= {"decided_at"}  # as it was approved
    for _ in range(2):
        p.sync()
        assert status(p.out, p.pid) == "open" and p.decision()["status"] == "approved"
    if way == "answer":
        pack_decisions.undo(p.out, p.pid, by="token")
        assert json.loads(p.file.read_text()) == json.loads(ended)
        after = load_pack(p.out, p.pid)
        assert (after["status"], after["status_note"]) == (closed["status"], closed["status_note"])
        assert after["governance"][person_close.KEY]["at"] == closed["governance"][person_close.KEY]["at"]
        p.sync()
        with pytest.raises(PersonClosed):
            update_pack_status(p.out, p.pid, "claimed")
    else:
        assert update_pack_status(p.out, p.pid, "claimed")["status"] == "claimed"


def test_keeping_it_closed_approves_nothing(world: dict, monkeypatch) -> None:
    p = Proposal(world, monkeypatch, "cycle")
    p.end("dismissed")
    before = p.file.read_text()
    p.answer("keep_closed")
    assert p.file.read_text() == before


@pytest.mark.parametrize("fails", ["the decisions", "the pack", "the answer"])
@pytest.mark.parametrize("step", ["reopen", "undo"])
def test_a_failed_write_leaves_the_proposal_and_the_pack_as_they_were(world: dict, monkeypatch, step: str, fails: str) -> None:
    p = Proposal(world, monkeypatch, "cycle")
    p.end("dismissed")
    reconsider.ask(p.out, p.pid, message="The defect is back in the new code.", agent=page.OPUS)

    def go() -> None:
        if step == "undo":
            pack_decisions.undo(p.out, p.pid, by="token")
        else:
            pack_decisions.answer(p.out, p.pid, answer="reopen", note=NOTE, by="token",
                                  version=pack_decisions.item(p.out, p.pid)["version"])
    if step == "undo":
        pack_decisions.answer(p.out, p.pid, answer="reopen", note=NOTE, by="token",
                              version=pack_decisions.item(p.out, p.pid)["version"])

    def state() -> tuple:
        return json.loads(p.file.read_text()), load_pack(p.out, p.pid), pack_feedback.for_pack(p.out, p.pid)

    def full(*_a, **_k):
        raise OSError("disk full")
    before = state()
    with monkeypatch.context() as m:
        if fails == "the decisions":
            m.setattr(proposal_approval, "save_decisions", full)
        elif fails == "the pack":
            m.setattr(agent_pack, "write_pack", full)
        else:
            m.setattr(pack_feedback, "record" if step == "reopen" else "take_back", full)
        with pytest.raises(OSError):
            go()
    assert state() == before
    go()


def test_a_decision_made_since_outlives_taking_the_reopening_back(world: dict, monkeypatch) -> None:
    p = Proposal(world, monkeypatch, "cycle")
    p.end("dismissed")
    p.answer()
    row = json.loads(p.file.read_text())
    for d in row["decisions"].values():
        d.pop("reopened")  # decided again: the record of the reopening is gone with the entry it was on
    p.file.write_text(json.dumps(row))
    pack_decisions.undo(p.out, p.pid, by="token")
    assert json.loads(p.file.read_text()) == row


def test_an_approval_ended_after_the_pack_was_closed_is_kept_for_who_reopens_it(world: dict, monkeypatch) -> None:
    p = Proposal(world, monkeypatch, "cycle")
    p.decide("approved", "token")
    update_pack_status(p.out, p.pid, "wontfix", "Not worth a change now.", person="token")
    p.decide("dismissed", "token")  # moves no pack: it is closed already
    proposal_approval.set_status(p.out, p.pid, "open", person="token")
    p.sync()
    assert status(p.out, p.pid) == "open" and p.decision()["status"] == "approved"


def test_a_pack_whose_proposal_was_never_approved_points_to_the_approval(world: dict, monkeypatch) -> None:
    p = Proposal(world, monkeypatch, "extraction")
    p.end("dismissed")
    pack = AgentCodingPack.from_dict(load_pack(p.out, p.pid))
    del pack.governance["approval"]
    write_pack(pack, p.out, preserve_status=False)
    before = p.file.read_text(), load_pack(p.out, p.pid)
    with pytest.raises(proposal_approval.NotApproved, match="/ui/architecture"):
        p.answer()
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", page.SHARED)
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "0")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(p.out))
    got = TestClient(audit_api.app).post(f"/audit/packs/{p.pid}/status", headers={"X-API-Token": page.SHARED}, json={"status": "open"})
    assert got.status_code == 422 and "/ui/architecture" in got.json()["detail"]
    assert (p.file.read_text(), load_pack(p.out, p.pid)) == before


def test_the_status_route_and_the_cli_approve_it_again_too(world: dict, monkeypatch) -> None:
    import cli

    p = Proposal(world, monkeypatch, "cycle")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(p.out))
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    p.end("dismissed")
    monkeypatch.setattr("sys.argv", ["ai-audit", "packs", "--id", p.pid, "--set-status", "open"])
    cli.main()
    p.sync()
    assert status(p.out, p.pid) == "open"
    p.end("withdrawn")
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", page.SHARED)
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "0")
    got = TestClient(audit_api.app).post(f"/audit/packs/{p.pid}/status", headers={"X-API-Token": page.SHARED}, json={"status": "open"})
    p.sync()
    assert got.status_code == 200 and status(p.out, p.pid) == "open"


def _structure(o: Path, files: dict[str, str], when: datetime) -> None:
    (o / structure.REPORT_NAME).write_text(json.dumps(
        {"at": when.isoformat(), "repos": {"mono": structure.scan_sources(files)}}))


@pytest.mark.parametrize("kind", ["cycle", "private import"])
@pytest.mark.parametrize("auto", [False, True])
def test_only_a_scan_made_since_says_that_its_defect_is_gone(world: dict, monkeypatch, kind: str, auto: bool) -> None:
    p = Proposal(world, monkeypatch, kind)
    p.decide("approved", "token")
    if auto and kind == "private import":  # one no decision is on record for
        p.file.write_text('{"decisions": {}}')
        monkeypatch.setattr(proposal_approval.Approval, "grant", lambda *_a: None)
        p.sync = lambda: cyc.sp.sync_private_import_packs(p.out, auto_emit_unapproved=True)
    gone = cyc.FIXED if kind == "cycle" else spin.PRIVATE_FIXED
    _structure(p.out, gone, datetime.now(UTC) - timedelta(hours=1))
    reopen(p.out, p.pid)
    p.sync()
    assert status(p.out, p.pid) == "open"
    _structure(p.out, gone, datetime.now(UTC) + timedelta(hours=1))
    p.sync()
    assert status(p.out, p.pid) == "obsolete"


def test_an_extraction_reopened_with_every_copy_gone_is_not_resolved_again_at_once(world: dict, monkeypatch) -> None:
    p = Proposal(world, monkeypatch, "extraction")
    p.decide("approved", "token")
    texts = {world["mirrors"] / r / f: (world["mirrors"] / r / f).read_text() for r, f, _ in extr.SHA}
    for path in texts:
        path.write_text("from argus_cortex.hashing import sha256\n")
    p.sync()
    assert status(p.out, p.pid) == "resolved"
    reopen(p.out, p.pid)
    p.sync()
    p.sync()
    assert status(p.out, p.pid) == "open"
    for path, text in texts.items():
        path.write_text(text)
    p.sync()
    for path in texts:
        path.write_text("from argus_cortex.hashing import sha256\n")
    p.sync()
    assert status(p.out, p.pid) == "resolved"  # they came back and went: that is news


# ── pack GC ──────────────────────────────────────────────────────────────────

LATER = NOW + timedelta(days=60)


@pytest.fixture
def made(tmp_path: Path):
    """Write a finding pack last reported 20 days ago."""
    def make(**kw) -> tuple[Path, str]:
        view = {"kind": "nightly", "path": "app/calc.py", "snip": gc.snippet(1, gc.CODE), **kw}
        pack = _mk_pack("p", repo="x", kind=view["kind"], severity="HIGH")
        pack.location = {"file_path": view["path"], "line": 2, "code_snippet": view["snip"]}
        pack.narrative["title"] = "add subtracts instead of adding"
        pack.provenance = {"detected_at": (NOW - timedelta(days=20)).isoformat(), "run_id": "r0", "source": "semgrep",
                           "finding_id": "semgrep:some-rule:app/calc.py:2"}
        write_pack(pack, tmp_path)
        rebuild_index(tmp_path)
        return tmp_path, "p"
    return make


def _gc(o: Path, scans: list[float], mirror: pack_gc.Mirror, now: datetime = LATER, **kw) -> str:
    """Plan and apply GC with a silent scan at each of *scans* (days from now). The pack's status after it."""
    seq = [Scan(run_id=f"s{d}", repo="x", at=NOW + timedelta(days=d), findings=[]) for d in scans]
    found = pack_gc.plan(load_packs(o), seq, {"x": mirror}, now=now, misses=3, unchanged_misses=5, force=True, **kw)
    pack_gc.apply(o, found["closures"])
    return status(o, "p")


BEFORE = [-19 + n for n in range(15)]
OLD, NEW = NOW - timedelta(days=10), NOW + timedelta(days=2)


def _mirror(lines: list[str] | None, changed: datetime | None = None, path: str = "app/calc.py") -> gc.FakeMirror:
    return gc.FakeMirror({path: lines} if lines is not None else {"other.py": ["x"]}, {path: changed} if changed else {})


def test_silent_scans_count_from_the_reopening(made) -> None:
    o, pid = made()
    still = _mirror(gc.CODE, OLD)
    assert _gc(o, BEFORE, still) == "obsolete"  # what closes one nobody reopened
    update_pack_status(o, pid, "open")  # an agent: as before
    assert _gc(o, BEFORE, still) == "obsolete"
    reopen(o, pid)
    assert _gc(o, BEFORE, still) == "open"
    assert _gc(o, [*BEFORE, 1, 2, 3, 4], still) == "open"
    assert _gc(o, [*BEFORE, 1, 2, 3, 4, 5], still) == "obsolete"


@pytest.mark.parametrize("snip,lines", [(gc.snippet(1, gc.CODE), gc.FIXED), ("", gc.CODE)])
def test_a_change_from_before_the_reopening_needs_scans_from_after_it(made, snip: str, lines: list[str]) -> None:
    o, pid = made(snip=snip)
    reopen(o, pid)
    assert _gc(o, BEFORE, _mirror(lines, OLD)) == "open"
    assert _gc(o, [*BEFORE, 1, 2], _mirror(lines, NEW)) == "open"
    assert _gc(o, [*BEFORE, 1, 2, 3], _mirror(lines, NEW)) == "obsolete"


def test_an_old_change_to_the_file_alone_does_not_shorten_the_wait(made) -> None:
    o, pid = made(snip="")
    reopen(o, pid)
    assert _gc(o, [1, 2, 3], _mirror(gc.CODE, OLD)) == "open"
    assert _gc(o, [1, 2, 3, 4, 5], _mirror(gc.CODE, OLD)) == "obsolete"


def test_a_file_gone_before_the_reopening_closes_nothing_and_one_deleted_after_does(made) -> None:
    o, pid = made()
    assert _gc(o, [], _mirror(None, OLD)) == "obsolete"
    reopen(o, pid)
    assert _gc(o, [], _mirror(None, OLD)) == "open" == _gc(o, [], _mirror(None))
    assert _gc(o, [], _mirror(None, NEW)) == "obsolete"


@pytest.mark.parametrize("path,old,new", [
    ("docs/config.md", ([], OLD), ([], NEW)),        # no scan reads it: the file has to change
    ("app/calc.py", (BEFORE, OLD), ([*BEFORE, 1], OLD)),  # a scan since says so
])
def test_cited_lines_gone_before_the_reopening(made, path: str, old: tuple, new: tuple) -> None:
    o, pid = made(kind="diff_audit", path=path)
    assert _gc(o, BEFORE, _mirror(gc.FIXED, OLD, path), NOW) == "obsolete"
    reopen(o, pid)
    assert _gc(o, old[0], _mirror(gc.FIXED, old[1], path), NOW) == "open"
    assert _gc(o, new[0], _mirror(gc.FIXED, new[1], path), NOW) == "obsolete"


@pytest.mark.parametrize("why", ["rule", "glob", "vendored"])
def test_what_no_scan_reads_stays_open_once_a_person_reopened_it(made, monkeypatch, why: str) -> None:
    o, pid = made()
    kw: dict = {"rule": {"excluded": {"some-rule": "noisy"}}, "glob": {"path_excludes": {"x": ("app/**",)}}}.get(why, {})
    mirror = _mirror(gc.CODE, OLD)
    if why == "vendored":
        monkeypatch.setattr(mirror, "vendored_why", lambda _p: "a vendored copy", raising=False)
    assert _gc(o, [], mirror, **kw) == "obsolete"
    reopen(o, pid)
    assert _gc(o, [1, 2, 3, 4, 5, 6], mirror, **kw) == "open"


def test_a_ttl_runs_from_the_reopening(made) -> None:
    o, pid = made(kind="diff_audit")
    reopen(o, pid)
    still = _mirror(gc.CODE, OLD)
    assert _gc(o, [], still, NOW + timedelta(days=15), ttl_days=30) == "open"
    assert _gc(o, [], still, NOW + timedelta(days=31), ttl_days=30) == "obsolete"


def test_a_report_since_the_reopening_puts_it_back_under_the_usual_rules(made) -> None:
    o, pid = made()
    reopen(o, pid)
    d = AgentCodingPack.from_dict(load_pack(o, pid))
    d.provenance["detected_at"] = (NOW + timedelta(days=1)).isoformat()
    write_pack(d, o, preserve_status=False)
    assert _gc(o, [], _mirror(None, OLD)) == "obsolete"


# ── the other steps that close an open pack ──────────────────────────────────

def test_a_pack_reopened_as_no_duplicate_is_not_closed_as_one_again(out: Path) -> None:
    one, two = closing._emit(out, closing.TITLE, "run-1"), closing._emit(out, "Session tokens never expire", "run-2")
    d = AgentCodingPack.from_dict(load_pack(out, two))
    d.narrative["title"] = closing.AGAIN
    write_pack(d, out, preserve_status=False)
    (dupe,) = agent_pack.dedupe_packs(out)
    pid = dupe["id"]
    assert status(out, pid) == "wontfix" and {pid, dupe["duplicate_of"]} == {one, two}
    update_pack_status(out, pid, "open", "Not the same route.", person="token", duplicate_of="")
    assert pid not in {x["id"] for x in agent_pack.dedupe_packs(out, dry_run=True)}
    agent_pack.dedupe_packs(out)
    assert status(out, pid) == "open"


def test_a_pack_reopened_while_duplicates_are_looked_for_stays_open(out: Path, monkeypatch) -> None:
    one, two = closing._emit(out, closing.TITLE, "run-1"), closing._emit(out, "Session tokens never expire", "run-2")
    d = AgentCodingPack.from_dict(load_pack(out, two))
    d.narrative["title"] = closing.AGAIN
    write_pack(d, out, preserve_status=False)
    rebuild_index(out)
    lock, taken = agent_pack.pack_lock, []

    def reopened_first(o):  # what a person does between the plan, which reads the index under the lock, and the closing
        taken.append(o)
        if len(taken) == 1:
            return lock(o)
        monkeypatch.setattr(agent_pack, "pack_lock", lock)
        for pid in (one, two):
            reopen(out, pid)
        return lock(o)
    monkeypatch.setattr(agent_pack, "pack_lock", reopened_first)
    agent_pack.dedupe_packs(out)
    assert (status(out, one), status(out, two)) == ("open", "open")


def test_readiness_closes_it_again_only_on_a_later_report(tmp_path: Path, caps) -> None:
    pid, other = ready.rp.pack_id("demo", "ci_tests"), ready.rp.pack_id("demo", "linter")
    ready._write_report(tmp_path, {"demo": {"ci_tests": ready.FAIL, "linter": ready.FAIL}})
    ready.rp.sync_packs(tmp_path)
    ready._write_report(tmp_path, {"demo": {"ci_tests": ready.PASS}})  # passes, and no longer has the other check
    for p in (pid, other):
        reopen(tmp_path, p)
    ready.rp.sync_packs(tmp_path)
    assert (status(tmp_path, pid), status(tmp_path, other)) == ("open", "open")
    report = json.loads((tmp_path / ready.rr.REPORT_NAME).read_text())
    report["generated_at"] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    (tmp_path / ready.rr.REPORT_NAME).write_text(json.dumps(report))
    ready.rp.sync_packs(tmp_path)
    assert (status(tmp_path, pid), status(tmp_path, other)) == ("resolved", "obsolete")


def test_a_check_that_finds_it_again_is_not_a_person_reopening_it(tmp_path: Path, caps) -> None:
    pid = ready.rp.pack_id("demo", "ci_tests")
    ready._write_report(tmp_path, {"demo": {"ci_tests": ready.FAIL}})
    ready.rp.sync_packs(tmp_path)
    update_pack_status(tmp_path, pid, "resolved", override_reason="Green on dev since this morning.", person="token")
    ready._write_report(tmp_path, {"demo": {"ci_tests": ready.FAIL}})
    ready.rp.sync_packs(tmp_path)
    assert status(tmp_path, pid) == "open"
    assert person_close.reopened_at(load_pack(tmp_path, pid)["status_history"]) is None


def test_a_verification_target_a_person_closed_or_reopened_is_moved_by_no_older_report(tmp_path: Path) -> None:
    target = vt.assess(vt_tests.DictTree(vt_tests._fixture_files("python")))["targets"][0]

    def sync(targets: list, days: int) -> dict:
        at = (datetime.now(UTC) + timedelta(days=days)).isoformat()
        return verification_packs.sync_packs(tmp_path, {"generated_at": at, "repos": {"demo": {"targets": targets}}})
    (pid,) = sync([target], -2)["opened"]
    update_pack_status(tmp_path, pid, "obsolete", "Not worth a property test.", person="token")
    got = sync([target], -1)  # still ranked: an obsolete pack would open again, and a person's stays
    assert got["kept_closed"] == [pid] and not got["reopened"] and status(tmp_path, pid) == "obsolete"
    update_pack_status(tmp_path, pid, "open", person="token")
    assert not sync([], -1)["obsoleted"] and status(tmp_path, pid) == "open"
    assert sync([], 1)["obsoleted"] == [pid] and status(tmp_path, pid) == "obsolete"


def test_a_shared_helper_report_from_before_closes_nothing(tmp_path: Path) -> None:
    import os

    row = {"repo": "argus-mint", "pin": "v1.3.0", "reaches": True, "copies": ["app/a.py:10"], "exempt": [], "scanned": True}
    shared_helper_packs.emit_packs(shared._make_report({"cortex-util-copy": [row]}), tmp_path, registry=shared.SAMPLE_REGISTRY)
    pid = shared_helper_packs.pack_id("argus-mint", "cortex-util-copy", "app/a.py")
    report = tmp_path / shared_helper_packs.REPORT_NAME
    report.write_text(json.dumps(shared._make_report({"cortex-util-copy": [{**row, "copies": []}]})))
    os.utime(report, (NOW.timestamp() - 60,) * 2)
    reopen(tmp_path, pid)
    shared_helper_packs.sync_from_report(tmp_path)
    assert status(tmp_path, pid) == "open"
    os.utime(report, (datetime.now(UTC).timestamp() + 60,) * 2)
    shared_helper_packs.sync_from_report(tmp_path)
    assert status(tmp_path, pid) == "obsolete"


def test_a_class_guard_closes_its_child_again_only_on_something_newer(tmp_path: Path) -> None:
    z = cls.zip_mirror(tmp_path, cls.FIXED)

    def judge(days: int | None, path: str = "app/clips.py", by: str = person_close.REOPENED_BY) -> str:
        scans = [cls.scan(cls.NOW + timedelta(days=d), []) for d in (1, *([days] if days else []))]
        history = [{"status": "open", "at": (cls.NOW + timedelta(days=2)).isoformat(), by: "token"}]
        return class_packs.judge_child(cls.view(history=history, path=path), cls.PROOF, scans, z.mirror, z.rec, cls.ZIP_TEXT)[0]
    assert judge(None, by="agent") == "close" and judge(None) == "wait" and judge(3) == "close"
    with pytest.MonkeyPatch.context() as m:
        m.setattr(pack_gc, "nightly_covers", lambda *_a, **_k: False)
        m.setattr(z.mirror, "last_change", lambda _p: cls.NOW)
        assert judge(3) == "wait"
        m.setattr(z.mirror, "last_change", lambda _p: cls.NOW + timedelta(days=3))
        assert judge(None) == "close"


def test_a_class_pack_resolves_again_only_on_new_coverage(tmp_path: Path) -> None:
    pack = _mk_pack("pack-class-ssrf", kind=class_packs.KIND)
    pack.governance = {"class": "ssrf", "children": [], "guard_type": "check", "class_exemptions": {
        "r1": {"reason": "Internal only.", "at": (NOW - timedelta(days=1)).isoformat()}}}
    write_pack(pack, tmp_path)
    reopen(tmp_path, "pack-class-ssrf", close="resolved")

    def run() -> str:
        class_packs.run(tmp_path, mirrors_path=tmp_path / "none.yaml", runner=lambda *_a: {})
        return status(tmp_path, "pack-class-ssrf")
    assert run() == "open"
    d = AgentCodingPack.from_dict(load_pack(tmp_path, "pack-class-ssrf"))
    d.governance["class_exemptions"]["r2"] = {"reason": "Retired.", "at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()}
    write_pack(d, tmp_path, preserve_status=False)
    assert run() == "resolved"


def test_an_architecture_pack_reopened_as_no_duplicate_stays_open(tmp_path: Path) -> None:
    (old,) = agent_pack.emit_packs_from_findings([agent_pack.finding_from_violation(arch.call())], output_dir=tmp_path,
                                                 kind="architecture", run_id="old-1")
    assert arch.emit(tmp_path, [arch.call()], "run-1")["by_rule"] == {"duplicate": 1}
    pid = old.work_item_id
    update_pack_status(tmp_path, pid, "open", "Another call.", person="token", duplicate_of="")
    assert arch.emit(tmp_path, [arch.call()], "run-2")["closed"] == 0 and status(tmp_path, pid) == "open"
    arch.emit(tmp_path, [], "run-3", force=True)  # the ecosystem is read anew, and the call is gone
    assert status(tmp_path, pid) == "obsolete"


def test_only_a_persons_reopening_is_marked(out: Path) -> None:
    def mark() -> object:
        return load_pack(out, "med")["status_history"][-1].get(person_close.REOPENED_BY)
    update_pack_status(out, "med", "wontfix", "An agent's own reason.")
    update_pack_status(out, "med", "open")
    assert mark() is None
    update_pack_status(out, "med", "wontfix", "Not worth it.", person="token")
    assert mark() is None
    update_pack_status(out, "med", "open", person="token")
    assert mark() == "token"
    update_pack_status(out, "med", "claimed")
    update_pack_status(out, "med", "open", person="token")  # a release
    assert mark() is None and person_close.reopened_at(load_pack(out, "med")["status_history"])
    assert pack_file_path(out, "med").exists()


# ── what agents read, and who runs the CLI ───────────────────────────────────

def test_a_close_kept_in_an_answer_or_a_pack_is_wrapped_for_agents(out: Path, api: TestClient) -> None:
    pid = closing._emit(out, closing.TITLE, "run-PLANTED")
    closing.close(out, pid, "PLANTED reason")
    closing._emit(out, closing.AGAIN, "run-PLANTED-2")
    assert page.post(api, pid, "reopen").status_code == 200
    (got,) = api.get("/audit/feedback.json").json()["latest"]
    assert got["answer"]["closed_note"] == untrusted.block("PLANTED reason")
    assert got["answer"]["closed"]["evidence"]["scan"]["why"].startswith(f"{untrusted.FENCE}{untrusted.LABEL}")
    assert page.undo(api, pid).status_code == 200
    rows = api.get("/audit/packs", headers={"X-API-Token": agent_tokens.add(closing.AGENT, "work")}, params={"limit": 200}).json()
    (row,) = [r for r in rows["packs"] if r["id"] == pid]
    assert row[person_close.KEY]["evidence"]["scan"]["why"].startswith(f"{untrusted.FENCE}{untrusted.LABEL}")


def test_the_cli_works_for_a_user_with_no_account_entry(out: Path, monkeypatch) -> None:
    import getpass

    import cli

    def nobody() -> str:
        raise OSError("No username set in the environment")
    monkeypatch.setattr(getpass, "getuser", nobody)
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["ai-audit", "packs", "--id", "med", "--set-status", "wontfix", "--note", NOTE])
    cli.main()
    assert load_pack(out, "med")["governance"][person_close.KEY]["by"] == "cli:unknown"
