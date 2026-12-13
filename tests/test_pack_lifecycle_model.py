"""Model-based test of the pack lifecycle (#527): hypothesis runs random sequences of status writes (claims,
releases, closes, resolves by evidence or by a person's override, bad statuses) against a tiny model of what
each should do, and after every step checks the pack files and INDEX.json agree with the model.

Example tests cover the known paths one by one; this checks that no order of them breaks the rules:
- a claim succeeds only from a claimable status, so two agents never hold one pack
- ``resolved`` comes only from validate_patch or an override with a reason, which the note records
- a refused write changes nothing
- the patched index always equals a full rebuild, and its counts match the packs
- the status history is bounded, and its last entry is the current status
"""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
    run_state_machine_as_test,
)

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import agent_pack
from auditor.agent_pack import (
    CLAIMABLE_STATUSES,
    MIN_OVERRIDE_CHARS,
    OVERRIDE_PREFIX,
    PACK_STATUSES,
    DirectResolveRefused,
    PackStatusConflict,
    index_path,
    load_pack,
    rebuild_index,
    update_pack_status,
    write_pack,
)
from tests.test_agent_pack import _mk_pack

IDS = ("pack-a", "pack-b", "pack-c")
# The model's own copy of the rule, not the code's constant: a claim on a claimed or in-progress pack would let
# two agents fix the same thing.
HELD = frozenset({"claimed", "in_progress"})
NOT_RESOLVED = [s for s in PACK_STATUSES if s != "resolved"]
pack_ids = st.sampled_from(IDS)
notes = st.text(st.characters(codec="utf-8", exclude_categories=["Cs"]), max_size=30)


class PackLifecycle(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.out = Path(tempfile.mkdtemp(prefix="pack-model-"))
        self.model: dict[str, str] = {}
        self.writes: dict[str, int] = {}

    def teardown(self) -> None:
        shutil.rmtree(self.out, ignore_errors=True)

    @initialize()
    def seed(self) -> None:
        for pid in IDS:
            write_pack(_mk_pack(pid), self.out)
            self.model[pid], self.writes[pid] = "open", 0
        rebuild_index(self.out)

    def _wrote(self, pid: str, status: str) -> None:
        self.model[pid] = status
        self.writes[pid] += 1

    @rule(pid=pack_ids, note=notes)
    def claim(self, pid: str, note: str) -> None:
        if self.model[pid] not in HELD:
            update_pack_status(self.out, pid, "claimed", note, expect=CLAIMABLE_STATUSES)
            self._wrote(pid, "claimed")
        else:
            with pytest.raises(PackStatusConflict):
                update_pack_status(self.out, pid, "claimed", note, expect=CLAIMABLE_STATUSES)

    @rule(pid=pack_ids, status=st.sampled_from(NOT_RESOLVED), note=notes)
    def set_status(self, pid: str, status: str, note: str) -> None:
        update_pack_status(self.out, pid, status, note)
        self._wrote(pid, status)

    @rule(pid=pack_ids, status=st.sampled_from(NOT_RESOLVED),
          expect=st.sets(st.sampled_from(PACK_STATUSES), min_size=1))
    def compare_and_set(self, pid: str, status: str, expect: set[str]) -> None:
        if self.model[pid] in expect:
            update_pack_status(self.out, pid, status, expect=expect)
            self._wrote(pid, status)
        else:
            with pytest.raises(PackStatusConflict):
                update_pack_status(self.out, pid, status, expect=expect)

    @rule(pid=pack_ids)
    def resolve_by_evidence(self, pid: str) -> None:
        update_pack_status(self.out, pid, "resolved", "validate_patch: proven",
                           via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=pid))
        self._wrote(pid, "resolved")

    @rule(pid=pack_ids, reason=notes)
    def resolve_by_hand(self, pid: str, reason: str) -> None:
        if len(reason.strip()) >= MIN_OVERRIDE_CHARS:
            update_pack_status(self.out, pid, "resolved", override_reason=reason)
            self._wrote(pid, "resolved")
            assert load_pack(self.out, pid)["status_note"].startswith(OVERRIDE_PREFIX + reason.strip())
        else:
            with pytest.raises(DirectResolveRefused):
                update_pack_status(self.out, pid, "resolved", override_reason=reason)

    @rule(pid=pack_ids, status=st.text(max_size=12).filter(lambda s: s not in PACK_STATUSES))
    def unknown_status(self, pid: str, status: str) -> None:
        with pytest.raises(ValueError):
            update_pack_status(self.out, pid, status)

    @invariant()
    def packs_match_the_model(self) -> None:
        for pid in self.model:
            data = load_pack(self.out, pid)
            assert data["status"] == self.model[pid], pid
            history = data.get("status_history") or []
            assert len(history) == min(self.writes[pid], agent_pack._STATUS_HISTORY_MAX), pid
            if history:
                assert history[-1]["status"] == data["status"]
                assert history[-1]["note"] == data["status_note"]
            if data["status"] == "resolved":
                note = data["status_note"]
                assert note.startswith(OVERRIDE_PREFIX) or note == "validate_patch: proven", note

    @invariant()
    def index_matches_the_packs(self) -> None:
        if not self.model:
            return
        patched = json.loads(index_path(self.out).read_text(encoding="utf-8"))
        assert {e["id"]: e["status"] for e in patched["packs"]} == self.model
        full = rebuild_index(self.out)
        for k in ("count", "status_counts", "packs"):
            assert patched[k] == full[k], k


def test_no_sequence_of_status_writes_breaks_the_lifecycle() -> None:
    run_state_machine_as_test(PackLifecycle, settings=settings(max_examples=60, stateful_step_count=25,
                                                              deadline=None))
