"""A rescan keeps a pack's validate_patch evidence (#230)."""
from __future__ import annotations

from pathlib import Path

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import revalidate
from auditor.agent_pack import load_pack, update_pack_status, write_pack
from tests.test_agent_pack import _mk_pack

WAIVED = {"kind": "waiver", "reason": "evidence waived: a timing fix no test can pin down", "tool": "pytest",
          "waiver": "a timing fix no test can pin down"}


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
