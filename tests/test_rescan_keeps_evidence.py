"""A rescan keeps a pack's validate_patch evidence (#230), and the backfill restores only what the
status note says, never moving a pack."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import revalidate
from auditor.agent_pack import load_pack, update_pack_status, write_pack
from tests.test_agent_pack import _mk_pack

ROOT = Path(__file__).resolve().parent.parent


def _script():
    spec = importlib.util.spec_from_file_location("backfill_pack_evidence", ROOT / "scripts" / "backfill_pack_evidence.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


WAIVED = {"kind": "waiver", "reason": "evidence waived: a timing fix no test can pin down", "tool": "pytest",
          "waiver": "a timing fix no test can pin down"}
UNVERIFIED_NOTE = "validate_patch passed, unverified (repo=argus-cortex, tool=lint_only): only lint ran"


def _validated(out: Path, pid: str, status: str, note: str, evidence: dict | None = None) -> None:
    write_pack(_mk_pack(pid), out)
    update_pack_status(out, pid, "claimed", "agent A")
    update_pack_status(out, pid, status, note, verification_updates={"evidence": evidence} if evidence else None,
                       via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=pid))


def test_a_rescan_keeps_the_evidence_exactly(tmp_path: Path) -> None:
    _validated(tmp_path, "pack-a", "resolved", "validate_patch passed (repo=argus-cortex, tool=pytest, evidence=waiver)",
               WAIVED)
    before = load_pack(tmp_path, "pack-a")["verification"]["evidence"]
    write_pack(_mk_pack("pack-a"), tmp_path)  # the repo audit re-emits the finding
    after = load_pack(tmp_path, "pack-a")
    assert after["verification"]["evidence"] == before and after["status"] == "resolved"
    # ...so a fix resolved on a waiver is still offered for revalidation
    assert [c.pack_id for c in revalidate.candidates(tmp_path)] == ["pack-a"]


def test_backfill_reads_the_kind_or_the_reason_from_the_note() -> None:
    m = _script()
    ev, _ = m.evidence_from_history(
        [{"status": "claimed"}, {"status": "resolved", "at": "t1",
                                 "note": "validate_patch passed (repo=r, tool=pytest, evidence=repro)"}], "resolved")
    assert (ev["kind"], ev["tool"], ev["at"]) == ("repro", "pytest", "t1") and ev["backfilled"]
    ev, _ = m.evidence_from_history([{"status": "unverified", "note": UNVERIFIED_NOTE}], "unverified")
    assert (ev["kind"], ev["tool"], ev["reason"]) == ("none", "lint_only", "only lint ran")
    ev, _ = m.evidence_from_history(
        [{"status": "in_progress", "note": UNVERIFIED_NOTE + "; extraction stays in progress until no copy is left on dev"}],
        "in_progress")
    assert ev["reason"] == "only lint ran"


def test_backfill_guesses_nothing() -> None:
    m = _script()
    pre_bar = [{"status": "resolved", "note": "validate_patch passed (repo=r, tool=pytest)"}]
    assert m.evidence_from_history(pre_bar, "resolved")[0] is None
    moved = [{"status": "unverified", "note": UNVERIFIED_NOTE}, {"status": "claimed", "note": "agent B"}]
    assert m.evidence_from_history(moved, "claimed") == (None, "moved on since that decision")
    assert m.evidence_from_history([{"status": "resolved", "note": "fixed by hand"}], "resolved")[0] is None


def test_backfill_is_a_dry_run_until_applied_and_never_moves_a_pack(tmp_path: Path) -> None:
    m = _script()
    _validated(tmp_path, "pack-lost", "unverified", UNVERIFIED_NOTE)  # evidence already wiped
    _validated(tmp_path, "pack-kept", "unverified", UNVERIFIED_NOTE, {"kind": "none", "reason": "real"})
    before = load_pack(tmp_path, "pack-lost")
    todo, _ = m.plan(tmp_path)
    assert list(todo) == ["pack-lost"]
    assert "evidence" not in load_pack(tmp_path, "pack-lost")["verification"]  # planning wrote nothing
    assert m.apply(tmp_path, todo) == 1
    after = load_pack(tmp_path, "pack-lost")
    assert after["verification"]["evidence"]["reason"] == "only lint ran"
    for key in ("status", "status_note", "status_updated_at", "status_history"):
        assert after[key] == before[key], key
    assert load_pack(tmp_path, "pack-kept")["verification"]["evidence"]["reason"] == "real"
    assert m.apply(tmp_path, todo) == 0  # it now has evidence: a second run changes nothing
