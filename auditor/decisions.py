"""A person's approvals, kept as ``{"decisions": {id: decision}}`` in a file outside git, and the packs
they open and close. Shared by extraction candidates and module cycles."""
from __future__ import annotations

import fcntl
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text

# Statuses an approval change may move a pack out of; anything else is someone's work in flight.
_IDLE = frozenset({"open", "obsolete", "wontfix"})
APPROVAL = "approval"  # in a closed pack's governance: the approval it was opened on, for who reopens it (``proposal_approval``)


class DecisionConflict(Exception):
    """The pack is claimed or in progress, so its decision can't change under it."""


@contextmanager
def locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load_decisions(path: str | Path, key: str = "decisions") -> dict[str, dict[str, Any]]:
    """``{id: entry}`` under *key*; a missing file is none. A malformed one raises ValueError."""
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    data = json.loads(text) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{p}: top-level JSON must be an object")  # bad data, not a bad call
    found = data.get(key)
    if found is None:
        return {}
    if not isinstance(found, dict):
        raise ValueError(f"{p}: {key!r} must be an object keyed by id")  # bad data, not a bad call
    return {str(k): v for k, v in found.items() if isinstance(v, dict)}


def save_decisions(path: Path, decisions: dict[str, dict[str, Any]], key: str = "decisions") -> None:
    atomic_write_text(path, json.dumps({key: decisions}, indent=2, sort_keys=True) + "\n")


def close_idle(output_dir: str | Path, pid: str, status: str, note: str, *, person: str = "",
               ended: dict[str, Any] | None = None) -> str | None:
    """Close an idle pack; raise DecisionConflict if someone holds it. Returns the status it had. *person* is who decided it,
    when a person did: the close is recorded as theirs (:mod:`auditor.person_close`), also on a pack closed already.
    *ended* is the decision this ends: an approval is kept on the pack.

    The load, check and write are one step under ``pack_lock`` (re-entrant, so callers that already
    hold it are fine): a claim landing between them would otherwise be overwritten."""
    from auditor.agent_pack import AgentCodingPack, load_pack, pack_lock, write_pack

    with pack_lock(output_dir):
        data = load_pack(output_dir, pid)
        if data is None:
            return None
        pack = AgentCodingPack.from_dict(data, fallback_id=pid)
        current = pack.status or "open"
        if current not in _IDLE:
            raise DecisionConflict(f"{pid} is {current}: an agent is working on it. Finish or release it first.")
        theirs = pack.person_closed()  # for anyone else it stays as they left it
        moves = (current != status or not theirs) if person else (current != status and not theirs)
        if moves:
            pack.apply_status(status, note, person=person)
        if keep := (ended or {}).get("status") == "approved":
            pack.governance[APPROVAL] = ended
        if moves or keep:
            write_pack(pack, output_dir, preserve_status=False, person=person)
    return current
