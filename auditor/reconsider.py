"""Asking a person to look again at a pack they closed (:mod:`auditor.person_close`): only they reopen it.

An agent asks with ``reconsider`` feedback: a reason, and its evidence. The chancellor asks when a nightly step kept
evidence on the close: a scan reported the finding again, or code their reason cites has changed. Everything that waits
on one pack is one request (:func:`pending`), on the decision page and in the chancellor's ``pack_decisions`` feed. It is
never an answer, changes no status, and isn't a refusal or a verdict to any other reader of the feedback.

"Keep it closed" ends the request. What can raise another is only what is newer than that answer: evidence a nightly step
first found after it, never the same lines reported again, or an agent's request whose evidence is dated after it and was
not given before. The server can't check the date an agent gives: the person sees it beside the evidence.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import pack_feedback, person_close
from auditor.agent_pack import load_pack, pack_lock

CATEGORY = pack_feedback.RECONSIDER
CHANCELLOR = "chancellor"
KEPT = "keep_closed"
MAX_SHOWN = 10
# What the chancellor says for each kind of evidence a nightly step keeps (``agent_pack.note_evidence`` and the emit).
_SAYS = {"scan": "A later scan reported the finding again after you closed it.",
         "recheck": "Code that your reason cites has changed since."}


class NotAsked(ValueError):
    """The request was not taken: nothing for a person to reconsider, or nothing new since they said no."""


def _keeps(close: dict[str, Any], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The person's "keep it closed" answers since this close."""
    since = pack_feedback.when(close.get("at"))
    return [e for e in entries if (e.get("answer") or {}).get("answer") == KEPT
            and (at := pack_feedback.when(e.get("at"))) and (since is None or at > since)]


def kept_at(output_dir: str | Path, pack_id: str) -> datetime | None:
    """When a person last said to keep the pack closed, or None."""
    said = [e for e in pack_feedback.for_pack(output_dir, pack_id) if (e.get("answer") or {}).get("answer") == KEPT]
    return pack_feedback.when(said[-1].get("at")) if said else None


def evidence_keys(close: dict[str, Any]) -> list[str]:
    """What the nightly steps have found, as an answer records that it was seen."""
    return sorted(f"{kind}:{e.get('key')}" for kind, e in (close.get("evidence") or {}).items())


def pending(close: dict[str, Any] | None, entries: list[dict[str, Any]]) -> list[dict[str, str]]:
    """What asks the person to look again, oldest first ([]: nothing). *close* is the record as the index or the pack has
    it, *entries* the pack's feedback."""
    if not close:
        return []
    keeps = _keeps(close, entries)
    since = pack_feedback.when((keeps[-1] if keeps else close).get("at"))
    seen = {k for e in keeps for k in (e.get("answer") or {}).get("seen") or []}

    def newer(at: Any) -> bool:
        return (when := pack_feedback.when(at)) is not None and (since is None or when > since)

    asks = [{"at": str(e.get("at") or ""), "who": str(e.get("agent") or "an agent"), "message": str(e.get("message") or ""),
             "evidence": str(e.get("evidence") or ""), "evidence_at": str(e.get("evidence_at") or "")}
            for e in entries if e.get("category") == CATEGORY and newer(e.get("at"))]
    asks += [{"at": str(e.get("first_at") or ""), "who": CHANCELLOR, "message": _SAYS[kind],
              "evidence": str(e.get("why") or ""), "evidence_at": str(e.get("first_at") or "")}
             for kind, e in (close.get("evidence") or {}).items()
             if kind in _SAYS and newer(e.get("first_at")) and f"{kind}:{e.get('key')}" not in seen]
    return sorted(asks, key=lambda a: a["at"])


def _same(text: str) -> str:
    return " ".join(text.split()).casefold()


def ask(output_dir: str | Path, pack_id: str, *, message: str, agent: str, evidence: str = "",
        evidence_at: str = "") -> dict[str, Any]:
    """Record an agent's request. :class:`NotAsked` when no person closed the pack, or when nothing is newer than their
    answer to an earlier one. The pack stays as it is."""
    with pack_lock(output_dir):  # an answer can't land between the check and the line
        close = person_close.record(load_pack(output_dir, pack_id) or {})
        if close is None:
            raise NotAsked("reconsider asks a person to look again at a pack they closed, and no person's close is on record "
                           "for this one. Work it by the usual steps: an agent's or GC's close can be reopened")
        entries = pack_feedback.for_pack(output_dir, pack_id)
        at = pack_feedback.when(evidence_at)
        if evidence_at.strip() and at is None:
            raise NotAsked("evidence_at must be an ISO date or time: when the evidence came about")
        if at and at > datetime.now(UTC) + timedelta(minutes=5):
            raise NotAsked("evidence_at is in the future")
        if keeps := _keeps(close, entries):
            no = pack_feedback.when(keeps[-1].get("at"))
            if not evidence.strip() or at is None or (no and at <= no):
                raise NotAsked(f"a person was asked already and kept it closed on {str(keeps[-1].get('at'))[:16]}. Only evidence "
                               "newer than that raises it again: send evidence and evidence_at, when it came about")
            if _same(evidence) in {_same(str(e.get("evidence") or "")) for e in entries if e.get("category") == CATEGORY}:
                raise NotAsked("that evidence was given before, and the person kept the pack closed")
        return pack_feedback.record(output_dir, pack_id, category=CATEGORY, message=message, agent=agent,
                                    evidence=evidence, evidence_at=at.isoformat() if at else "")
