"""A pack a person closed, and what has turned up since: the record every pack writer reads (``agent_pack``).

``governance.closed_by_person`` is set when a person closes a pack, whichever closed status they use (:data:`CLOSED`): an
answer on the decision page, the status route or CLI with a person's own credential, or a proposal they dismissed or whose
approval they withdrew (``decisions.close_idle``). It says who and when; the why is the pack's ``status_note``. While it
stands only a person changes the pack's status: ``AgentCodingPack.apply_status`` and ``write_pack`` refuse every other
caller, so a route, a nightly step or a scan that was never told about the rule is refused too. The record goes when a
person reopens the pack.

One automatic move is let through, on a pack a person marked ``resolved`` only: a check that reads dev itself and finds
the defect there (``agent_pack.reopen_found_back``). "Resolved" says it is fixed, and the check says it isn't.

A reopening by a person is marked in the pack's ``status_history`` (:func:`reopened_at`): pack GC and the nightly syncs
close such a pack again only on something found after it (:func:`reopened_after`).

A close with no record (an agent's, a job's, GC's, or any made before this existed) has no such protection. The shared
token closed packs for agents too until it was rotated, so an old one can't be told from a person's.

``evidence`` on the record holds what the nightly steps found after the close, one entry per kind: ``scan``, a scan that
reported the finding again, and ``recheck``, GC finding that code the reason cites has changed. Neither moves the pack.
:mod:`auditor.reconsider` asks the person about them, once per ``key``. What was found before is kept (``keys``, and for a
scan the ``code`` it showed, as line hashes), so only something not seen since the close is new: see :func:`add_report`.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from argus_cortex.hashing import sha256_hex

from auditor.finding_match import CORE_RADIUS, numbered_lines, squeeze, telling

KEY = "closed_by_person"
CLOSED = ("wontfix", "obsolete", "resolved")
REOPENED_BY = "reopened_by"  # on a status history entry: the person who took a closed pack back to work with it
MAX_WHY = 300


def record(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """The person's close that stands on a pack (its stored dict), or None."""
    return of(data.get("status"), data.get("governance"))


def of(status: Any, governance: Any) -> dict[str, Any] | None:
    found = governance.get(KEY) if isinstance(governance, Mapping) else None
    return found if status in CLOSED and isinstance(found, dict) and found.get("by") else None


def new(by: str, at: str) -> dict[str, Any]:
    return {"by": by, "at": at}


def same(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """Whether two records are one close, whatever evidence each has."""
    return a is not None and b is not None and (a.get("by"), a.get("at")) == (b.get("by"), b.get("at"))


def add_evidence(close: dict[str, Any], kind: str, key: str, why: str, code: dict[str, Any] | None = None) -> None:
    """Note what turned up, in place. Anything found since the close already is not new evidence, however often and in
    whatever order it is found again: the entry keeps its key and the time it was first found."""
    now, had = datetime.now(UTC).isoformat(), (close.get("evidence") or {}).get(kind) or {}
    keys, seen = list(had.get("keys") or []), list(had.get("code") or [])
    known = key in keys
    if code:
        near = [n for w in seen if (n := _near(w, code))]
        known = known or any(same for same, _ in near)
        # what was cited in the same place before stays part of what is compared, as far as this snippet shows it
        lo, hi = (pick(at[i] for at in (code["at"], *(at for _, at in near))) for i, pick in enumerate((min, max)))
        code = {**code, "at": [lo, hi]}
        seen += [code] if code not in seen else []
    entry = {**had, "at": now, "why": why[:MAX_WHY]} if known and had else {
        "key": key, "first_at": now, "at": now, "why": why[:MAX_WHY]}
    close["evidence"] = {**(close.get("evidence") or {}), kind: {
        **entry, "keys": keys if key in keys or known else [*keys, key], **({"code": seen} if seen else {})}}


def add_report(close: dict[str, Any], location: Mapping[str, Any], why: str) -> None:
    """Note that a scan reported the finding again at *location*. New evidence only when the code there is: the cited lines
    (the reported one ±CORE_RADIUS) are compared by their text, with the lines any earlier report cited in the same snippet,
    so a report that names another line of the same code, or code that moved down the file, asks nothing. A line changed,
    added or removed among them does, and so does a report so far off that no earlier snippet shows its lines."""
    code = _cited(location)
    key = sha256_hex(f"{code['lines']} {code['at']}".encode())[:12]
    add_evidence(close, "scan", key, why, code if code["lines"] else None)


def _cited(location: Mapping[str, Any]) -> dict[str, Any]:
    """A location's snippet as line hashes, and which of them (``at``: from, to) are the cited ones: all of them when no
    line is named or the snippet isn't numbered. Brackets alone say nothing, so the lines around them are taken in."""
    snippet, line = str(location.get("code_snippet") or ""), str(location.get("line") or "")
    numbered = numbered_lines(snippet)
    texts = [t for _, t in numbered] or [t for raw in snippet.splitlines() if (t := squeeze(raw))]
    at = [0, len(texts)]
    for radius in range(CORE_RADIUS, len(numbered)) if line.isdecimal() and int(line) else ():
        near = [i for i, (n, _) in enumerate(numbered) if abs(n - int(line)) <= radius]
        if near and telling(texts[near[0]:near[-1] + 1]):
            at = [near[0], near[-1] + 1]
            break
    return {"lines": " ".join(sha256_hex(t.encode("utf-8", "replace"))[:8] for t in texts), "at": at}


def _near(seen: dict[str, Any], code: dict[str, Any]) -> tuple[bool, list[int]] | None:
    """Where an earlier report's snippet holds the lines *code* cites: whether the lines it cited itself are as they were,
    as far as both snippets show them, and where those are in *code*'s. None when it doesn't hold them."""
    old, new, (a, b), (c, d) = seen["lines"].split(), code["lines"].split(), seen["at"], code["at"]
    places = []
    for off in range(-c, len(old) - d + 1):
        if old[c + off:d + off] == new[c:d]:
            lo, hi = max(min(a - off, c), 0, -off), min(max(b - off, d), len(new), len(old) - off)
            places.append((old[lo + off:hi + off] == new[lo:hi], [lo, hi]))
    return max(places, key=lambda p: p[0], default=None)


def index_entry(status: Any, governance: Any) -> dict[str, Any]:
    """What INDEX.json keeps of the close, so nothing opens every pack to find the few with new evidence."""
    close = of(status, governance)
    if not close:
        return {}
    found = {kind: {k: v for k, v in e.items() if k not in ("keys", "code")} for kind, e in (close.get("evidence") or {}).items()}
    return {KEY: {"by": close["by"], "at": close.get("at"), **({"evidence": found} if found else {})}}


def reopened_at(history: Any) -> datetime | None:
    """When a person last reopened a closed pack, from its status history."""
    for h in reversed(history if isinstance(history, list) else []):
        if isinstance(h, dict) and h.get(REOPENED_BY) and (at := _when(h.get("at"))):
            return at
    return None


def reopened_after(history: Any, evidence_at: Any) -> bool:
    """Whether a person reopened the pack at or after *evidence_at* (a time or its text). They knew what was found by then, so
    no nightly step closes the pack on it again. Evidence whose time can't be read counts as older."""
    at, found = reopened_at(history), _when(evidence_at)
    return at is not None and (found is None or found <= at)


def _when(raw: Any) -> datetime | None:
    try:
        at = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def how_to_ask(pack_id: str) -> str:
    return (f"POST /audit/packs/{pack_id}/feedback (MCP pack_feedback) with category \"reconsider\", a message saying why and "
            "evidence (a commit, a PR or issue, path:line). The pack stays closed until they answer")
