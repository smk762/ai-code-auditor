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

Only a person answers: the routes (``routes/decisions.py``) take no agent token, admin scope included, the CLI is in
``cli.PERSON_ONLY``, and ``record`` takes ``decided`` from nobody without a name. An agent that laid out the options in
a chat points the user at the pack's own address (``work.decision_page``) instead of recording the answer for them.

Everything is checked again under the pack lock, against the ``version`` the person was shown: a pack an agent claimed,
somebody answered or a new report reached since then is refused (:class:`NotWaiting`) and nothing is written. An answer
can be taken back while nothing has acted on it (:func:`undo`).

An answer promises only what it can do. ``fix`` gives a pack its tries again when agents had used them up
(``pack_loop.select``), and where something else still keeps agents off it the page says what (:func:`kept_off`). A pack
that waits on another repo takes no answer, since none would end that. A refused pack held for a model comparison's fixed
sample is listed apart (``held``) and takes none either: closing it or handing it out would cost the comparison a result.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

from argus_cortex.hashing import sha256_hex

from auditor import agent_pack, clear_packs, comparisons, pack_feedback, person_packs, work

Answer = Literal["fix", "not_a_defect", "leave"]
ANSWERS: tuple[str, ...] = get_args(Answer)
_CATEGORY = {"fix": pack_feedback.DECIDED, "not_a_defect": "false_positive", "leave": pack_feedback.DECIDED}
RECENT_DAYS = 14   # how far back the answers a person may want to correct are listed
MAX_RECENT = 20
MAX_RELATED = 8
LONG_WAIT_DAYS = 14  # what "too long" means to the harness record this page is judged by
_SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")


class Unreadable(RuntimeError):
    """What waits can't be told: the pack index, a pack's feedback or the comparison samples could not be read."""


class NotWaiting(RuntimeError):
    """The pack no longer waits for this answer: answered, claimed, closed, or changed since the person read it."""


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
    when = pack_feedback._when(at)
    return max(0, (now - when).days) if when else 0


def _severity(e: dict[str, Any]) -> str:
    return str(e.get("severity") or "").upper()


def _rank(severity: str) -> int:
    return _SEVERITIES.index(severity) if severity in _SEVERITIES else len(_SEVERITIES)


def _facts(e: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(e["id"]), "repo": str(e["repo"]), "title": str(e.get("title") or e["id"]), "severity": _severity(e)}


def _waits(e: dict[str, Any], stops: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    since = str(stops[0].get("at") or "")
    return {**_facts(e), "path": work.repo_path(e), "since": since, "days": _age_days(since, now),
            "reported": sorted({str(s.get("category")) for s in stops}),
            "asked": str(stops[-1].get("message") or ""), "reports": len(stops), "last": str(stops[-1].get("at") or "")}


def waiting(output_dir: str | Path, repo: str = "", *, now: datetime | None = None) -> list[dict[str, Any]]:
    """The packs that wait for a person, in the order to answer them. ``since`` is the first refusal that still stands.
    Raises :class:`Unreadable`."""
    return _queue(Path(output_dir), repo, now or datetime.now(UTC))[0]


def _queue(out: Path, repo: str, now: datetime) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """:func:`waiting`, and the refused packs a comparison's sample holds back from it."""
    entries = [e for e in _entries(out) if not repo or e["repo"] == repo]
    stops, held = _stops(out, entries)
    rows = [_waits(e, stops[str(e["id"])], now) for e in entries if str(e.get("id") or "") in stops]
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
            "rows": [{k: r[k] for k in ("id", "repo", "title", "severity", "since", "days", "reported")} for r in rows],
            "by_severity": {s: n for s in _SEVERITIES if (n := sum(r["severity"] == s for r in rows))},
            "long_wait_days": LONG_WAIT_DAYS, "long_wait": sum(r["days"] > LONG_WAIT_DAYS for r in rows),
            "repos": [{"repo": r, "waiting": n} for r, n in sorted(per_repo.items())],
            "held": [h for h in held if not repo or h["repo"] == repo],
            "answered": recent(output_dir, repo, now=now)}


def _answer_of(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The person's answer a pack's last entry is, or None."""
    return entries[-1] if entries and isinstance(entries[-1].get("answer"), dict) else None


def _can_undo(said: dict[str, Any], status: str) -> bool:
    """Whether the pack is still as the answer left it: closed by it, or not taken by anyone."""
    return status == "wontfix" if said["answer"].get("answer") != "fix" else status in work.HANDED_OVER


def _said(said: dict[str, Any], status: str) -> dict[str, Any]:
    return {"answer": said["answer"].get("answer"), "note": str(said.get("message") or ""), "by": str(said.get("by") or ""),
            "at": str(said.get("at") or ""), "can_undo": _can_undo(said, status)}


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
        if last and (at := pack_feedback._when(last.get("at"))) and at.timestamp() >= oldest:
            found.append(last)
    packs = {str(e.get("id")): e for e in work.work_entries(out)} if found else {}
    rows = [{**_facts(e), **_said(a, str(e.get("status") or "open"))} for a in found
            if (e := packs.get(str(a.get("pack_id")))) and (not repo or e["repo"] == repo)]
    return sorted(rows, key=lambda r: r["at"], reverse=True)[:MAX_RECENT]


def version_of(e: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    """What a person was shown of a pack, as a short hash: its state and everything said about it."""
    said = [(str(f.get("at")), str(f.get("category")), str(f.get("message"))) for f in entries]
    return sha256_hex(json.dumps([str(e.get("status") or "open"), str(e.get("status_updated_at") or ""), said]).encode())[:16]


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
    brief = ""
    if data:  # the panel's heading is the title already, so the brief's own "# ..." line goes
        brief = re.sub(r"\A# [^\n]*\n", "", agent_pack.AgentCodingPack.from_dict(data, fallback_id=pack_id).to_brief_md(
            link_base=link_base))
    reports = [f for f in pack_feedback.verdicts(entries)
               if f is not said and f.get("agent") != pack_feedback.PREFLIGHT_AGENT]
    waits = _waits(e, stops, now) if stops else {"since": "", "days": 0}
    return {**_facts(e), "path": work.repo_path(e), "line": int(e.get("line") or 0), "status": status,
            "person_only": person_packs.person_only(e), "waiting": bool(stops), "since": waits["since"],
            "why_not": "" if stops else _why_not(out, e, entries, held.get(pack_id, "")),
            "kept_off": kept_off(out, pack_id) if stops or (said and said["answer"].get("answer") == "fix") else "",
            "days": waits["days"], "version": version_of(e, entries),
            "answered": _said(said, status) if said else None,
            "reports": [{"at": str(f.get("at") or ""), "who": str(f.get("agent") or ""), "by": str(f.get("by") or ""),
                         "category": str(f.get("category") or "other"),
                         "message": str(f.get("message") or ""),
                         "message_html": ui.render_markdown(str(f.get("message") or ""), id_prefix=f"said-{n}-")}
                        for n, f in enumerate(reports)],
            "related": _related(out, e, every),
            "brief_html": ui.render_markdown(brief, id_prefix="brief-")}


def _why_not(out: Path, e: dict[str, Any], entries: list[dict[str, Any]], held: str) -> str:
    """Why a pack takes no answer now."""
    status = str(e.get("status") or "open")
    if said := _answer_of(entries):
        return (f"already answered on {str(said.get('at') or '')[:16].replace('T', ' ')} UTC "
                f"({str(said['answer'].get('answer')).replace('_', ' ')}). Take that answer back to give another")
    if status not in work.HANDED_OVER:
        return f"it is {status.replace('_', ' ')} now, so it waits for no decision"
    if held:
        return f"the comparison {held} holds it until its model has had one try, and an answer now would cost that result"
    if pack_feedback.pack_refusals(out, str(e["id"])):
        return "it waits on another repo, which no answer changes: it comes back by itself when that ends"
    return "no refusal stands on it any more, so it waits for no decision"


def answer(output_dir: str | Path, pack_id: str, *, answer: str, note: str, by: str, version: str,
           public_base_url: str = "") -> dict[str, Any]:
    """Record *by*'s *answer* to the pack they saw as *version*. Returns what was stored, with the pack's new status.

    Raises ``LookupError`` (no such pack), :class:`NotWaiting`, :class:`Unreadable`, and ``ValueError`` for a bad answer
    or a close the pack store refuses; each leaves the pack as it was."""
    if answer not in ANSWERS:
        raise ValueError(f"answer must be one of {', '.join(ANSWERS)}")
    note = note.strip()
    if not pack_feedback.MIN_MESSAGE <= len(note) <= pack_feedback.MAX_MESSAGE:
        raise ValueError(f"the note must be {pack_feedback.MIN_MESSAGE}-{pack_feedback.MAX_MESSAGE} characters: "
                         + ("which way to fix it" if answer == "fix" else "why not to fix it"))
    note.encode("utf-8")  # a lone surrogate is no text: refuse it here, before the pack is closed
    out = Path(output_dir)
    with agent_pack.pack_lock(out):
        e, _ = _find(out, pack_id)
        entries = pack_feedback.for_pack(out, pack_id)
        stops, held = _stops(out, [e])
        if pack_id not in stops:
            raise NotWaiting(f"Nothing was saved: {_why_not(out, e, entries, held.get(pack_id, ''))}.")
        if version != version_of(e, entries):
            raise NotWaiting("Nothing was saved: this pack changed since you opened it (a new report, or its state). "
                             "Read it again, then answer.")
        was = str(e.get("status") or "open")
        if answer != "fix":
            agent_pack.update_pack_status(out, pack_id, "wontfix", note, expect=work.HANDED_OVER,
                                          public_base_url=public_base_url)
        entry = pack_feedback.record(out, pack_id, category=_CATEGORY[answer], message=note, by=by,
                                     answer={"answer": answer, "was": was})
    return {"id": pack_id, "answer": answer, "note": entry["message"], "by": entry["by"], "at": entry["at"],
            "status": was if answer == "fix" else "wontfix", "kept_off": kept_off(out, pack_id) if answer == "fix" else ""}


def undo(output_dir: str | Path, pack_id: str, *, by: str, public_base_url: str = "") -> dict[str, Any]:
    """Take the pack's answer back: it waits again, with the reports and the waiting time it had. Refused
    (:class:`NotWaiting`) once an agent took the pack or anything was said after the answer."""
    out = Path(output_dir)
    with agent_pack.pack_lock(out):
        e, _ = _find(out, pack_id)
        said, status = _answer_of(pack_feedback.for_pack(out, pack_id)), str(e.get("status") or "open")
        if said is None:
            raise NotWaiting("Nothing was taken back: a person's answer is not the last thing said about this pack.")
        if not _can_undo(said, status):
            raise NotWaiting(f"Nothing was taken back: the pack is {status.replace('_', ' ')} now, so the answer has "
                             "been acted on.")
        if status == "wontfix":
            was = said["answer"].get("was")
            status = was if was in work.HANDED_OVER else "open"
            agent_pack.update_pack_status(out, pack_id, status, expect=("wontfix",), public_base_url=public_base_url)
        pack_feedback.take_back(out, pack_id, by=by)
    return {"id": pack_id, "status": status}

