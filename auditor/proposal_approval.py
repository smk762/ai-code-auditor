"""A proposal's approval, kept in step with its pack when a person reopens the pack.

An extraction, cycle or private-import pack exists only while its proposal is approved: the nightly sync closes an open
one that isn't (``extraction.sync_packs``, ``structure_packs.sync_packs``). Dismissing or withdrawing the proposal closes
the pack, so a person who reopens it, by an answer on the decision page or by setting its status, approves the proposal
again: the approval it had, kept on the pack when it ended (``decisions.close_idle``), with the same target, copies and
note. Nothing is approved that nobody approved before: without an earlier approval the reopening is refused
(:class:`NotApproved`) and the person is sent to the proposal. A private import needs none, its pack holds all there is
to approve.

The decision and the pack change together (:func:`held`): both locks are held, in the order the proposals' own routes take
them, and when the pack did not change the decision goes back to what it was.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from auditor import agent_pack, extraction, person_close, structure_packs
from auditor.decisions import APPROVAL, load_decisions, locked, save_decisions
from auditor.contracts import utc_now_iso

logger = logging.getLogger(__name__)

REOPENED = "reopened"  # on a decision a reopening approved again: who, when and what it was before


class NotApproved(ValueError):
    """The pack's proposal was never approved, so an open pack of it would be closed by the next sync."""


def _proposal(pack: dict[str, Any]) -> tuple[Callable[[], str], str] | None:
    """Where the decision behind *pack* is kept, and its id. None for a pack no decision opens."""
    gov = pack.get("governance") or {}
    where, cid = {
        "extraction": (extraction.decisions_path, gov.get("extraction_candidate_id")),
        structure_packs.KIND: (structure_packs.decisions_path, (gov.get("cycle_decision") or {}).get("id")),
        structure_packs.PRIVATE_IMPORT_KIND: (structure_packs.private_import_decisions_path,
                                              (gov.get("private_import_decision") or {}).get("id")),
    }.get(str(pack.get("kind")), (None, None))
    return (where, str(cid)) if where and cid else None


def _earlier(pack: dict[str, Any]) -> dict[str, Any] | None:
    """The approval *pack* was opened on."""
    gov = pack.get("governance") or {}
    if isinstance(kept := gov.get(APPROVAL), dict):
        return dict(kept)
    about = gov.get("structure") or {}
    if pack.get("kind") != structure_packs.PRIVATE_IMPORT_KIND or not all(about.get(k) for k in ("path", "defined_in", "name")):
        return None
    line = (pack.get("location") or {}).get("line")
    return {"status": "approved", "repo": str((pack.get("repo") or {}).get("name") or ""),
            "key": f"private-import:{about['path']}->{about['defined_in']}::{about['name']}",
            **{k: about[k] for k in ("path", "defined_in", "name")}, "lines": [line] if line else [],
            "note": str((gov.get("private_import_decision") or {}).get("note") or ""), "decided_at": utc_now_iso(),
            "source": "structure_private_import_decision"}


class Approval:
    """The decision behind one pack, while :func:`held` holds it."""

    def __init__(self, output_dir: str | Path, pack_id: str, path: Path | None, cid: str) -> None:
        self.output_dir, self.pack_id, self.path, self.cid = output_dir, pack_id, path, cid
        self.before: dict[str, Any] | None = None
        self.changed = False
        self.status = self._status()

    def _status(self) -> str:
        return str((agent_pack.load_pack(self.output_dir, self.pack_id) or {}).get("status") or "open")

    def _set(self, path: Path, entry: dict[str, Any] | None) -> None:
        decisions = load_decisions(path)
        decisions.pop(self.cid, None)
        save_decisions(path, {**decisions, **({self.cid: entry} if entry else {})})

    def grant(self, by: str) -> None:
        """*by* reopens the pack: its proposal is approved again, unless it is now. :class:`NotApproved` changes nothing."""
        if self.path is None:
            return
        now = load_decisions(self.path).get(self.cid)
        if now and now.get("status") == "approved":
            return
        earlier = _earlier(agent_pack.load_pack(self.output_dir, self.pack_id) or {})
        if earlier is None:
            raise NotApproved("nothing was changed: this pack's proposal isn't approved and no earlier approval is on record, "
                              "so the next nightly run would close the pack again. Approve the proposal on /ui/architecture "
                              "instead: that reopens the pack")
        self.before, self.changed = now, True
        self._set(self.path, {**earlier, REOPENED: {"by": by, "at": utc_now_iso(), "was": now}})

    def take_back(self) -> None:
        """The reopening is taken back: the decision is what it was before. One made since stays."""
        now = load_decisions(self.path).get(self.cid) if self.path else None
        if self.path and now and isinstance(back := now.get(REOPENED), dict):
            self.before, self.changed = now, True
            self._set(self.path, back.get("was"))

    def put_back(self) -> None:
        """What follows failed. The decision goes back too, unless the pack changed and stayed so: then it fits the pack."""
        if self.changed and self.path and self._status() == self.status:
            self._set(self.path, self.before)


@contextmanager
def held(output_dir: str | Path, pack_id: str) -> Iterator[Approval]:
    """The decision behind *pack_id* and the pack store, both locked. Leaving by an exception undoes what was granted or
    taken back. Take it before ``pack_lock``, as the proposals' routes do."""
    found = _proposal(agent_pack.load_pack(output_dir, pack_id) or {})
    path = Path(found[0]()) if found else None
    with locked(path) if path else nullcontext(), agent_pack.pack_lock(output_dir):
        approval = Approval(output_dir, pack_id, path, found[1] if found else "")
        try:
            yield approval
        except BaseException as failed:
            try:
                approval.put_back()
            except (OSError, ValueError) as exc:
                logger.error("the decision behind %s could not be put back: %s", pack_id, exc)
                raise agent_pack.PartWritten(f"{pack_id} was not changed, but its proposal's decision was and could not be "
                                             f"put back: {type(exc).__name__}: {exc}") from failed
            raise


def set_status(output_dir: str | Path, pack_id: str, status: str, note: str = "", *, person: str = "",
               **kw: Any) -> dict[str, Any] | None:
    """``agent_pack.update_pack_status`` for the status route and the CLI: a person who reopens a closed pack approves its
    proposal with it."""
    if not person or status in person_close.CLOSED:
        return agent_pack.update_pack_status(output_dir, pack_id, status, note, person=person, **kw)
    with held(output_dir, pack_id) as approval:
        if approval.status in person_close.CLOSED:
            approval.grant(person)
        return agent_pack.update_pack_status(output_dir, pack_id, status, note, person=person, **kw)
