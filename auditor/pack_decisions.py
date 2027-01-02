"""The decisions packs wait on (``/ui/decisions``): one at a time, answered by a person, recorded as theirs.

A pack agents refused is offered to no agent until a person decides (``clear_packs.to_decide`` says which). The queue is
those packs, the most severe first and, within a severity, the one that has waited longest. Three answers, each kept
as the pack's next feedback entry with who gave it (``pack_feedback.record(by=...)``):

* ``fix``: do it, and the note says which way. A ``decided`` entry: the pack goes back to the agents, the note in its
  brief;
* ``not_a_defect``: the finding is wrong here. The pack closes as ``wontfix`` and the entry is ``false_positive``, so a
  scanner rule that is often wrong shows as one (``pack_feedback.patterns``);
* ``leave``: the finding is right and not worth fixing. The pack closes as ``wontfix`` and the entry is ``decided``.

Closing goes through ``agent_pack.update_pack_status`` and its rules: a note used on too many packs, or naming a keeper
that isn't there, is refused. "Decide later" is not an answer and is not stored: the pack keeps waiting.

A pack a person closed comes back here when it is asked about (:mod:`auditor.reconsider`), with their answer, the new
reason and its evidence. Two answers, both ``decided`` entries: ``reopen``, and the note goes in the brief, or
``keep_closed``, which ends the request. Reopening a dismissed or withdrawn proposal's pack approves the proposal again
(:mod:`auditor.proposal_approval`). Only a person's answer reopens it: no agent, job or nightly step can
(``agent_pack.PersonClosed``).

Only a person answers: the routes (``routes/decisions.py``) take no agent token, admin scope included, the CLI is in
``cli.PERSON_ONLY``, and ``record`` takes ``decided`` from nobody without a name. An agent that laid out the options in
a chat points the user at the pack's own address (``work.decision_page``) instead of recording the answer for them.

Everything is checked again under the pack lock, against the ``version`` the person was shown: a pack an agent claimed,
somebody answered or a new report reached since then is refused (:class:`NotWaiting`) and nothing is written. An answer
and the close it makes are saved together or not at all (:func:`_both_or_neither`). It can be taken back while nothing
has acted on it: no status change and no validation attempt after it, whatever state the pack is in by now
(:func:`undo`).

The ways to go that the recommendation and the agents' question offer come with the pack (:mod:`auditor.decision_options`),
each with the answer and note that choose it, so a person can give one with a click.

An answer promises only what it can do. ``fix`` gives a pack its tries again when agents had used them up
(``pack_loop.select``), and where something else still keeps agents off it the page says what (:func:`kept_off`). A pack
that waits on another repo takes no answer, since none would end that. A refused pack held for a model comparison's fixed
sample is listed apart (``held``) and takes none either: closing it or handing it out would cost the comparison a result.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args

from argus_cortex.hashing import sha256_hex

from auditor import (
    agent_pack,
    clear_packs,
    comparisons,
    decision_options,
    pack_feedback,
    person_close,
    person_packs,
    proposal_approval,
    reconsider,
    task_routing,
    work,
)

Answer = Literal["fix", "not_a_defect", "leave", "reopen", "keep_closed"]
Kind = Literal["refused", "reconsider"]
REFUSED: Kind = "refused"  # agents refused it: fix it or not?
RECONSIDER: Kind = "reconsider"  # a person closed it and is asked to look again
ANSWERS: dict[Kind, tuple[str, ...]] = {REFUSED: ("fix", "not_a_defect", "leave"), RECONSIDER: ("reopen", "keep_closed")}
_WORKED_ON = ("fix", "reopen")  # the answers that send the pack to the agents; the others leave it closed
_CATEGORY = {"not_a_defect": "false_positive"}  # every other answer is a ``decided`` entry
_ASKS = {"fix": "which way to fix it", "reopen": "what to do differently now", "keep_closed": "why it stays closed"}
RECENT_DAYS = 14   # how far back the answers a person may want to correct are listed
MAX_RECENT = 20
MAX_RELATED = 8
LONG_WAIT_DAYS = 14  # what "too long" means to the harness record this page is judged by
_PLACEHOLDER = re.compile(r"<[^<>]*>")  # a note copied from a command's pattern and never filled in
_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


logger = logging.getLogger(__name__)


class Unreadable(RuntimeError):
    """What waits can't be told: the pack index, a pack's feedback or the comparison samples could not be read."""


class NotWaiting(RuntimeError):
    """The pack no longer waits for this answer: answered, claimed, closed, or changed since the person read it."""


class HalfSaved(OSError):
    """The answer could not be written and the pack could not be put back either: it says what state that left."""


def _entries(out: Path) -> list[dict[str, Any]]:
    """The work packs, or :class:`Unreadable`: ``work`` reads a broken index as an empty one, and an empty queue must
    mean nothing waits."""
    path = agent_pack.index_path(out)
    if path.exists():
        try:
            if not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
                raise ValueError("not an object")
        except (OSError, ValueError) as exc:
            raise Unreadable(f"{path.name} could not be read ({type(exc).__name__})") from exc
    return work.work_entries(out)


def _stops(out: Path, entries: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Which of *entries* wait for a person, with the refusals of each, and which would but for the comparison whose
    fixed sample holds them, with its name."""
    try:
        sampled = clear_packs.awaiting_sample(out)
        held = clear_packs.to_decide(out, entries=[e for e in entries if str(e.get("id")) in sampled], sampled=())
        return clear_packs.to_decide(out, entries=entries, sampled=sampled), {pid: sampled[pid] for pid in held}
    except comparisons.ComparisonsError as exc:  # which packs a sample holds is unknown
        raise Unreadable(f"config/comparisons.yaml can't be read: {exc}") from exc
    except OSError as exc:
        raise Unreadable(f"the packs' feedback could not be read ({type(exc).__name__})") from exc


def _age_days(at: str, now: datetime) -> int:
    when = pack_feedback.when(at)
    return max(0, (now - when).days) if when else 0


def _severity(e: dict[str, Any]) -> str:
    return str(e.get("severity") or "").upper()


def _rank(severity: str) -> int:
    return _SEVERITIES.index(severity) if severity in _SEVERITIES else len(_SEVERITIES)


def _facts(e: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(e["id"]), "repo": str(e["repo"]), "title": str(e.get("title") or e["id"]), "severity": _severity(e)}


def _waits(e: dict[str, Any], stops: list[dict[str, Any]], entries: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    since = str(stops[0].get("at") or "")
    return {**_facts(e), "kind": REFUSED, "path": work.repo_path(e), "since": since, "days": _age_days(since, now),
            "reported": sorted({str(s.get("category")) for s in stops}),
            "asked": str(stops[-1].get("message") or ""), "reports": len(stops), "last": str(stops[-1].get("at") or ""),
            "version": version_of(e, entries)}


def _asked(out: Path, e: dict[str, Any], entries: list[dict[str, Any]], now: datetime) -> dict[str, Any] | None:
    """A pack a person closed as a row that waits, when something asks them to look again: one row however many asked."""
    asks = reconsider.pending(e.get(person_close.KEY), entries)
    if not asks:
        return None
    note = str((agent_pack.load_pack(out, str(e["id"])) or {}).get("status_note") or "")
    return {**_facts(e), "kind": RECONSIDER, "path": work.repo_path(e), "since": asks[0]["at"],
            "days": _age_days(asks[0]["at"], now), "reported": [pack_feedback.RECONSIDER],
            "asked": " ".join(filter(None, (asks[-1]["message"], asks[-1]["evidence"]))), "reports": len(asks),
            "last": asks[-1]["at"], "version": version_of(e, entries), "closed": str(e[person_close.KEY].get("at") or "")[:10],
            "closed_note": note,
            "who": _who(asks)}


def _who(asks: list[dict[str, str]]) -> str:
    """Who asks, by kind: an agent's own name stays on the page, beside what it says."""
    names = sorted({reconsider.CHANCELLOR if a["who"] == reconsider.CHANCELLOR else "an agent" for a in asks})
    return " and ".join("the chancellor" if n == reconsider.CHANCELLOR else n for n in names)


def waiting(output_dir: str | Path, repo: str = "", *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The packs that wait for a person, in the order to answer them. ``since`` is the first refusal that still stands,
    or the first request to look again at one they closed.
    Raises :class:`Unreadable`."""
    return _queue(Path(output_dir), repo, now or datetime.now(UTC))[0]


def _queue(out: Path, repo: str, now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """:func:`waiting`, and the refused packs a comparison's sample holds back from it."""
    entries = [e for e in _entries(out) if not repo or e["repo"] == repo]
    stops, held = _stops(out, entries)
    try:
        rows = [_waits(e, stops[str(e["id"])], pack_feedback.for_pack(out, str(e["id"])), now)
                for e in entries if str(e.get("id") or "") in stops]
        rows += [row for e in entries if e.get(person_close.KEY)
                 and (row := _asked(out, e, pack_feedback.for_pack(out, str(e["id"])), now))]
    except OSError as exc:
        raise Unreadable(f"the packs' feedback could not be read ({type(exc).__name__})") from exc
    return (sorted(rows, key=lambda r: (_rank(r["severity"]), r["since"], r["id"])),
            [{**_facts(e), "comparison": held[str(e["id"])]} for e in entries if str(e.get("id") or "") in held])


def queue(output_dir: str | Path, repo: str = "", *, now: datetime | None = None) -> dict[str, Any]:
    """The page's queue: what waits in *repo* (everywhere when empty), the count per repo and the last answers."""
    now = now or datetime.now(UTC)
    every, held = _queue(Path(output_dir), "", now)
    rows = [r for r in every if not repo or r["repo"] == repo]
    per_repo: dict[str, int] = {}
    for r in every:
        per_repo[r["repo"]] = per_repo.get(r["repo"], 0) + 1
    return {"repo": repo, "total": len(rows),
            "rows": [{k: r[k] for k in ("id", "kind", "repo", "title", "severity", "since", "days", "reported")} for r in rows],
            "by_severity": {s: n for s in _SEVERITIES if (n := sum(r["severity"] == s for r in rows))},
            "long_wait_days": LONG_WAIT_DAYS, "long_wait": sum(r["days"] > LONG_WAIT_DAYS for r in rows),
            "repos": [{"repo": r, "waiting": n} for r, n in sorted(per_repo.items())],
            "held": [h for h in held if not repo or h["repo"] == repo],
            "answered": recent(output_dir, repo, now=now)}


def _answer_of(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The person's answer a pack's last entry is, or None."""
    return entries[-1] if entries and isinstance(entries[-1].get("answer"), dict) else None


def _can_undo(said: dict[str, Any], status: str, pack: dict[str, Any] | None) -> bool:
    """Whether the pack is still as the answer left it: closed by it, or not taken by anyone, with no status change and no
    validation attempt since. The state alone can't tell: an agent may have claimed it, failed and released it, or
    reopened it and closed it for a reason of its own. A scan reporting a closed pack again changes no status."""
    given = said["answer"]
    left = (given.get("was"),) if given.get("answer") == "keep_closed" else ("wontfix",)
    if status not in (work.HANDED_OVER if given.get("answer") in _WORKED_ON else left):
        return False
    at = pack_feedback.when(said.get("at"))
    if pack is None or at is None:
        return False
    def since(rows: Any, start: datetime) -> bool:
        return any((when := pack_feedback.when(r.get("at"))) and when > start for r in rows or [] if isinstance(r, dict))
    changes = [h for h in pack.get("status_history") or [] if isinstance(h, dict) and h.get("status")]
    tries = (pack.get("verification") or {}).get("attempts")
    # an attempt's time is in whole seconds, so one in the answer's own second counts as after it
    return not since(changes, at) and not since(tries, at.replace(microsecond=0) - timedelta(microseconds=1))


def _said(said: dict[str, Any], status: str, pack: dict[str, Any] | None) -> dict[str, Any]:
    return {"answer": said["answer"].get("answer"), "note": str(said.get("message") or ""), "by": str(said.get("by") or ""),
            "at": str(said.get("at") or ""), "can_undo": _can_undo(said, status, pack)}


def recent(output_dir: str | Path, repo: str = "", *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The last :data:`MAX_RECENT` answers of the last :data:`RECENT_DAYS` days, newest first, each with whether it can
    still be taken back. Only the files written since then are read."""
    out, now = Path(output_dir), now or datetime.now(UTC)
    oldest = now.timestamp() - RECENT_DAYS * 86400
    found = []
    root = out / pack_feedback.DIR_NAME
    for path in root.glob("*.jsonl") if root.is_dir() else []:
        try:
            if path.stat().st_mtime < oldest:
                continue
            last = _answer_of(pack_feedback.read_log(path))
        except OSError:
            continue
        if last and (at := pack_feedback.when(last.get("at"))) and at.timestamp() >= oldest:
            found.append(last)
    packs = {str(e.get("id")): e for e in work.work_entries(out)} if found else {}
    here = [(a, e) for a in sorted(found, key=lambda a: str(a.get("at")), reverse=True)
            if (e := packs.get(str(a.get("pack_id")))) and (not repo or e["repo"] == repo)]
    return [{**_facts(e), **_said(a, str(e.get("status") or "open"), agent_pack.load_pack(out, str(e["id"])))}
            for a, e in here[:MAX_RECENT]]


def version_of(e: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    """What a person was shown of a pack, as a short hash: its state, everything said about it, and what turned up since a
    person closed it."""
    said = [(str(f.get("at")), str(f.get("category")), str(f.get("message"))) for f in entries]
    found = reconsider.evidence_keys(e.get(person_close.KEY) or {})
    return sha256_hex(json.dumps([str(e.get("status") or "open"), str(e.get("status_updated_at") or ""), said,
                                  *([found] if found else [])]).encode())[:16]


def _find(out: Path, pack_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The pack's index entry, and every work pack. ``LookupError`` when it isn't one."""
    every = _entries(out)
    e = next((e for e in every if str(e.get("id")) == pack_id), None)
    if e is None:
        raise LookupError(f"Pack {pack_id!r} not found.")
    return e, every


def _related(out: Path, e: dict[str, Any], every: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Other open packs in the same file, or with the same title in the same repo (a scanner rule's packs)."""
    path = e.get("file_path")
    near = [o for o in every if o["repo"] == e["repo"] and o.get("id") and o["id"] != e["id"]
            and str(o.get("status") or "open") in work.HANDED_OVER
            and ((path and o.get("file_path") == path) or o.get("title") == e.get("title"))]
    near.sort(key=lambda o: (o.get("file_path") != path, _rank(_severity(o)), str(o["id"])))
    return [{**_facts(o), "same_file": bool(path) and o.get("file_path") == path,
             "refused": pack_feedback.refused(out, str(o["id"])) is not None} for o in near[:MAX_RELATED]]


def kept_off(output_dir: str | Path, pack_id: str) -> str:
    """Why no agent would be offered the pack even with a ``fix`` answer, in the selection's own words
    (``pack_loop.select``, as ``packs_next`` asks it); "" when one would."""
    from auditor import pack_loop
    from auditor.repo_paths import mirror_paths

    _, skipped = pack_loop.select(output_dir, ids=[pack_id], checkout_map=mirror_paths(), interactive=True)
    why = next((s["why"] for s in skipped if s["id"] == pack_id), "")
    return "" if why.startswith(pack_loop.REFUSED_WHY) else why


def item(output_dir: str | Path, pack_id: str, *, link_base: str = "", now: datetime | None = None) -> dict[str, Any]:
    """One pack as the page shows it: the finding, everything agents said about it, and the answer it has, if any.
    ``waiting`` is false for a pack that needs no answer. Raises ``LookupError`` and :class:`Unreadable`."""
    from auditor import ui

    out, now = Path(output_dir), now or datetime.now(UTC)
    e, every = _find(out, pack_id)
    waits_on, held = _stops(out, [e])
    stops = waits_on.get(pack_id, [])
    entries = pack_feedback.for_pack(out, pack_id)
    status, said = str(e.get("status") or "open"), _answer_of(entries)
    data = agent_pack.load_pack(out, pack_id)
    brief = recommendation = ""
    if data:  # the panel's heading is the title already, so the brief's own "# ..." line goes
        pack = agent_pack.AgentCodingPack.from_dict(data, fallback_id=pack_id)
        brief = re.sub(r"\A# [^\n]*\n", "", pack.to_brief_md(link_base=link_base))
        recommendation = pack.recommendation()
    reports = [f for f in pack_feedback.verdicts(entries)
               if f is not said and f.get("agent") != pack_feedback.PREFLIGHT_AGENT]
    close = e.get(person_close.KEY)
    asks = reconsider.pending(close, entries)
    waits = (_waits(e, stops, entries, now) if stops else _asked(out, e, entries, now)) or {"kind": REFUSED, "since": "", "days": 0}
    return {**_facts(e), "kind": waits["kind"], "path": work.repo_path(e), "line": int(e.get("line") or 0), "status": status,
            "person_only": person_packs.person_only(e), "waiting": bool(stops or asks), "since": waits["since"],
            "closed": _closed(close, data, entries) if close else None,
            "requests": [{"at": a["at"], "who": a["who"], "evidence": a["evidence"], "evidence_at": a["evidence_at"],
                          "message_html": ui.render_markdown(a["message"], id_prefix=f"asked-{n}-")}
                         for n, a in enumerate(asks[-reconsider.MAX_SHOWN:])],
            "requests_total": len(asks),
            "why_not": "" if stops or asks else _why_not(out, e, entries, held.get(pack_id, "")),
            "kept_off": kept_off(out, pack_id) if stops or (said and said["answer"].get("answer") in _WORKED_ON) else "",
            "days": waits["days"], "version": version_of(e, entries),
            "answered": _said(said, status, data) if said else None,
            "options": decision_options.offered(recommendation, [
                str(f.get("message") or "") for f in stops if f.get("category") == "needs_human"]) if stops else [],
            "reports": [{"at": str(f.get("at") or ""), "who": str(f.get("agent") or ""), "by": str(f.get("by") or ""),
                         "category": str(f.get("category") or "other"),
                         "message": str(f.get("message") or ""),
                         "message_html": ui.render_markdown(str(f.get("message") or ""), id_prefix=f"said-{n}-")}
                        for n, f in enumerate(reports)],
            "related": _related(out, e, every),
            "brief_html": ui.render_markdown(brief, id_prefix="brief-")}


def _closed(close: dict[str, Any], data: dict[str, Any] | None, entries: list[dict[str, Any]]) -> dict[str, str]:
    """The close a person is asked about: theirs, with their reason and the answer they gave when it was one."""
    at = pack_feedback.when(close.get("at"))
    said = next((str(f["answer"].get("answer")) for f in entries if isinstance(f.get("answer"), dict)
                 and f["answer"].get("answer") in ("not_a_defect", "leave")
                 and at and (when := pack_feedback.when(f.get("at"))) and when >= at), "")
    return {"by": str(close.get("by") or ""), "at": str(close.get("at") or ""), "answer": said,
            "note": str((data or {}).get("status_note") or "")}


def _why_not(out: Path, e: dict[str, Any], entries: list[dict[str, Any]], held: str) -> str:
    """Why a pack takes no answer now."""
    status = str(e.get("status") or "open")
    if said := _answer_of(entries):
        return (f"already answered on {str(said.get('at') or '')[:16].replace('T', ' ')} UTC "
                f"({str(said['answer'].get('answer')).replace('_', ' ')}). Take that answer back to give another")
    if close := e.get(person_close.KEY):
        return (f"a person ({close.get('by')}) closed it, and nothing has asked to look at it again. To reopen it yourself, "
                "set its status on the pack's page")
    if status not in work.HANDED_OVER:
        return f"it is {status.replace('_', ' ')} now, so it waits for no decision"
    if held:
        return f"the comparison {held} holds it until its model has had one try, and an answer now would cost that result"
    if pack_feedback.pack_refusals(out, str(e["id"])):
        return "it waits on another repo, which no answer changes: it comes back by itself when that ends"
    return "no refusal stands on it any more, so it waits for no decision"


def _both_or_neither(out: Path, pack_id: str, status: str, note: str, say: Callable[[], dict[str, Any]], *, by: str,
                     expect: Any, public_base_url: str, duplicate_of: str | None = None,
                     person_closed: dict[str, Any] | None = None) -> dict[str, Any]:
    """Set the pack's status, as *by*'s own, and write the log line *say* writes, under the caller's pack lock. When the
    line can't be written the pack goes back to what it was and the error is raised; :class:`HalfSaved` when it can't, or when it changed
    again meanwhile and that change stays."""
    if not by.strip() or pack_feedback.names_an_agent(by):
        raise ValueError("only a person answers or takes an answer back")
    before = agent_pack.load_pack(out, pack_id)
    try:  # a failed write here takes its own part back
        changed = agent_pack.update_pack_status(out, pack_id, status, note, expect=expect, public_base_url=public_base_url,
                                                duplicate_of=duplicate_of, person=by, person_closed=person_closed)
    except agent_pack.PartWritten as exc:
        logger.error("%s", exc)
        raise HalfSaved(str(exc)) from exc
    if before is None or changed is None:
        raise LookupError(f"Pack {pack_id!r} not found.")
    try:
        return say()
    except BaseException as failed:
        try:
            back = agent_pack.put_back_status(out, pack_id, before=before, changed=changed, public_base_url=public_base_url)
            why = "" if back else "it changed again meanwhile"
        except (OSError, ValueError) as exc:  # most likely the same full or read-only disk
            why = f"{type(exc).__name__}: {exc}"
        if not why:
            raise
        logger.error("pack %s is %s with no answer on record, and could not be put back: %s", pack_id, status, why)
        raise HalfSaved(f"{pack_id} was set to {status}, what you answered could not be recorded "
                        f"({type(failed).__name__}) and the pack could not be put back: {why}") from failed


def answer(output_dir: str | Path, pack_id: str, *, answer: str, note: str, by: str, version: str,
           public_base_url: str = "") -> dict[str, Any]:
    """Record *by*'s *answer* to the pack they saw as *version*. Returns what was stored, with the pack's new status.

    Raises ``LookupError`` (no such pack), :class:`NotWaiting`, :class:`Unreadable`, and ``ValueError`` for a bad answer
    or a close the pack store refuses; each leaves the pack as it was."""
    if answer not in get_args(Answer):
        raise ValueError(f"answer must be one of {', '.join(get_args(Answer))}")
    note = note.strip()
    if not pack_feedback.MIN_MESSAGE <= len(note) <= pack_feedback.MAX_MESSAGE:
        raise ValueError(f"the note must be {pack_feedback.MIN_MESSAGE}-{pack_feedback.MAX_MESSAGE} characters: "
                         + _ASKS.get(answer, "why not to fix it"))
    if _PLACEHOLDER.fullmatch(note):
        raise ValueError(f"the note is still the placeholder {note}: write {_ASKS.get(answer, 'why not to fix it')}")
    note.encode("utf-8")  # a lone surrogate is no text: refuse it here, before the pack is closed
    out = Path(output_dir)
    with proposal_approval.held(out, pack_id) as approval:
        e, _ = _find(out, pack_id)
        entries = pack_feedback.for_pack(out, pack_id)
        stops, held = _stops(out, [e])
        asks = reconsider.pending(e.get(person_close.KEY), entries)
        if pack_id not in stops and not asks:
            raise NotWaiting(f"Nothing was saved: {_why_not(out, e, entries, held.get(pack_id, ''))}.")
        if version != version_of(e, entries):
            raise NotWaiting("Nothing was saved: this pack changed since you opened it (a new report, or its state). "
                             "Read it again, then answer.")
        kind = RECONSIDER if asks else REFUSED
        if answer not in ANSWERS[kind]:
            raise ValueError(f"this pack was {'closed by a person' if asks else 'refused by agents'}: the answer is one of "
                             f"{', '.join(ANSWERS[kind])}")
        was = str(e.get("status") or "open")
        said: dict[str, Any] = {"answer": answer, "was": was}
        if answer != "fix" and agent_pack.duplicate_keeper(note):  # the close links the pack to it: undo needs the old link
            said["was_duplicate_of"] = str(e.get("duplicate_of") or "")

        def say() -> dict[str, Any]:
            return pack_feedback.record(out, pack_id, category=_CATEGORY.get(answer, pack_feedback.DECIDED), message=note,
                                        by=by, answer=said)
        status = {"fix": was, "reopen": "open"}.get(answer, "wontfix")
        if answer == "keep_closed":
            said["seen"] = reconsider.evidence_keys(e[person_close.KEY])
        if answer == "reopen":  # what undo puts back
            closed = agent_pack.load_pack(out, pack_id) or {}
            said |= {"closed": person_close.record(closed), "closed_note": str(closed.get("status_note") or ""),
                     "was_duplicate_of": str(e.get("duplicate_of") or "")}
            approval.grant(by)  # or the next sync would close a dismissed proposal's pack again
        if answer in ("fix", "keep_closed"):
            entry = say()  # the pack's state is right already
        else:
            entry = _both_or_neither(out, pack_id, status, note, say, by=by, public_base_url=public_base_url,
                                     expect=(was,) if answer == "reopen" else work.HANDED_OVER,
                                     duplicate_of="" if answer == "reopen" else None)
    return {"id": pack_id, "answer": answer, "note": entry["message"], "by": entry["by"], "at": entry["at"],
            "status": status,
            "kept_off": _kept_off_if_known(out, pack_id) if answer in _WORKED_ON else ""}


def _kept_off_if_known(out: Path, pack_id: str) -> str:
    """:func:`kept_off` once the answer is stored: failing to work it out must not read as the answer failing."""
    try:
        return kept_off(out, pack_id)
    except (OSError, ValueError, task_routing.RoutingStateError) as exc:
        logger.warning("the answer on %s is saved, but whether agents are offered it is unknown: %s", pack_id, exc)
        return ""


def undo(output_dir: str | Path, pack_id: str, *, by: str, public_base_url: str = "") -> dict[str, Any]:
    """Take the pack's answer back: it waits again, with the reports and the waiting time it had. Refused
    (:class:`NotWaiting`) once the pack's status changed, a fix was tried or anything was said after the answer."""
    out = Path(output_dir)
    with proposal_approval.held(out, pack_id) as approval:
        e, _ = _find(out, pack_id)
        said, status = _answer_of(pack_feedback.for_pack(out, pack_id)), str(e.get("status") or "open")
        if said is None:
            raise NotWaiting("Nothing was taken back: a person's answer is not the last thing said about this pack.")
        if not _can_undo(said, status, agent_pack.load_pack(out, pack_id)):
            raise NotWaiting("Nothing was taken back: the answer has been acted on. The pack was claimed, tried or changed "
                             f"after it, and is {status.replace('_', ' ')} now.")

        def say() -> dict[str, Any]:
            return pack_feedback.take_back(out, pack_id, by=by)
        given = said["answer"]
        if given.get("answer") == "reopen" and isinstance(given.get("closed"), dict):
            status = str(given.get("was") or "wontfix")
            approval.take_back()
            _both_or_neither(out, pack_id, status, str(given.get("closed_note") or ""), say, by=by,
                             expect=work.HANDED_OVER, public_base_url=public_base_url,
                             duplicate_of=given.get("was_duplicate_of"), person_closed=given["closed"])
        elif status == "wontfix" and given.get("answer") != "keep_closed":
            was = given.get("was")
            status = was if was in work.HANDED_OVER else "open"
            _both_or_neither(out, pack_id, status, "", say, by=by, expect=("wontfix",), public_base_url=public_base_url,
                             duplicate_of=given.get("was_duplicate_of"))
        else:
            say()
    return {"id": pack_id, "status": status}

