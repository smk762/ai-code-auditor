"""Hand a pack to the scanned repo that owns its fix.

An agent that found the fix elsewhere (a pinned copy of another repo's docs, a shared library, another service's API)
could only leave ``blocked_on_repo`` feedback, which told nobody who could act on it. :func:`move` puts the finding on
the owning repo's list, as a pack there (or the pack there that already says it), and closes this one as its duplicate.
It is the caller's explicit act, like a ``wontfix``; feedback never does it. Pack GC closes the duplicate when the pack
there is resolved (``keeper_closed``). What still waits for something elsewhere is :mod:`auditor.blocked_packs`'s.
"""
from __future__ import annotations

import hashlib
import itertools
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from auditor import finding_match, model_scope, pack_feedback, repo_paths, rule_hold, untrusted
from auditor.blocked_packs import MOVABLE

if TYPE_CHECKING:
    from auditor.agent_pack import AgentCodingPack

# Packs about more than one place, or about the repo itself: none is a finding another repo can take over.
# A moved pack is a plain finding there, so one with its own judge or for a person only would lose both.
NOT_MOVED = frozenset({"world_model", "class_guard", "readiness", "architecture", "module_cycle", "private_import",
                       "extraction", "cortex_dedupe", "rule_fix", "verification"})
MIN_REASON = 20
MAX_REASON = 1000
_REASON_SHOWN = 500
# Whose titles name the rule that fired, the same on every hit: a suite rule's is its message, a sentence to is_rule_id
_RULE_TITLED = rule_hold.SCANNER_SOURCES | {"heuristic"}


class MoveRefused(ValueError):
    """The move can't be made as asked: the message says what to send instead."""


def move(output_dir: str | Path, pack_id: str, *, owner_repo: str, reason: str, path: str = "",
         public_base_url: str = "", mirrors: dict[str, Path] | None = None) -> dict[str, Any]:
    """Hand *pack_id* to *owner_repo*, the scanned repo whose code its fix changes, and close it as a duplicate of the
    pack there. *owner_repo* may carry the suite owner (``owner/name``, as feedback's does). *path* is the
    ``path[:line]`` in that repo, when known. ``LookupError`` when the pack doesn't exist,
    :class:`MoveRefused` when it can't be moved. A second call after a failure finishes the first one's work."""
    from auditor import work
    from auditor.agent_pack import (
        AgentCodingPack,
        _rekey,
        build_pack_from_finding,
        load_pack,
        pack_lock,
        update_pack_status,
        upsert_index_entries,
        write_pack,
    )
    from auditor.contracts import Finding
    from auditor.pack_gc import SCAN_KINDS, Mirror, path_excludes, path_matches

    reason = " ".join(reason.split())
    if not MIN_REASON <= len(reason) <= MAX_REASON:
        raise MoveRefused(f"reason must be {MIN_REASON}-{MAX_REASON} characters: why the fix lives in {owner_repo}")
    try:
        where = pack_feedback.clean_copied_from(path)
    except ValueError as exc:
        raise MoveRefused(str(exc).replace("copied_from", "path")) from exc
    known = repo_paths.mirror_paths() if mirrors is None else mirrors
    owner_repo = repo_name(owner_repo)
    if owner_repo not in known:
        raise MoveRefused(f"{owner_repo!r} is not a repo this auditor scans, so it has no pack list. Send blocked_on_repo "
                          "feedback instead, with blocked_on (the PR or issue it waits for) or owner_repo")
    rel, _, lines = where.partition(":")
    line = _line_number(lines)
    mirror = Mirror(known[owner_repo])
    if rel and (files := mirror.files()) is not None and rel not in files:
        raise MoveRefused(f"{rel} is not on {owner_repo}'s dev: name the file the fix changes, or leave path out")
    if rel:  # GC closes a pack on a file no scan reads, and this one with it
        glob = next((g for g in path_excludes().get(owner_repo, ()) if path_matches(rel, (g,))), "")
        if why := mirror.vendored_why(rel) or (f"left out of {owner_repo}'s scans ({glob})" if glob else ""):
            raise MoveRefused(f"{rel} is {why}: name the source file the fix changes (or the repo that holds it), "
                              "or leave path out")

    first = AgentCodingPack.from_dict(load_pack(output_dir, pack_id) or {})
    # asks GitHub, so before the lock every pack writer waits for; a pack's repo never changes
    more_readers = model_scope.wider(owner_repo, str(first.repo.get("name") or ""))
    with pack_lock(output_dir):  # held throughout: a claim can't land between the check and the close
        data = load_pack(output_dir, pack_id)
        if data is None:
            raise LookupError(f"Pack {pack_id!r} not found.")
        pack = AgentCodingPack.from_dict(data, fallback_id=pack_id)
        source_repo = str(pack.repo.get("name") or "")
        if pack.status not in MOVABLE:
            raise MoveRefused(f"pack {pack_id} is {pack.status}: only an open or claimed pack can move")
        if pack.kind in NOT_MOVED:
            raise MoveRefused(f"a {pack.kind} pack is about {source_repo or 'its repo'} itself and can't move")
        if owner_repo == source_repo:
            raise MoveRefused(f"pack {pack_id} is {owner_repo}'s already")
        if more_readers:
            answer = None if pack.provenance.get("source") in _RULE_TITLED else _closed_there(
                output_dir, work.work_entries(Path(output_dir)), owner_repo, pack.narrative.get("title"),
                str(known[owner_repo] / rel) if rel else "")
            raise MoveRefused(f"{owner_repo} is, or may be, open to more readers than {source_repo or 'the repo this is in'}, "
                              "and a move copies the finding there. "
                              + (_answered(*answer) if answer else "")
                              + f"{'Otherwise send' if answer else 'Send'} blocked_on_repo feedback instead, with "
                              "owner_repo, and leave the hand-over to a person")
        said, loc = pack.narrative, pack.location

        def standing(pid: str) -> str | None:
            found = load_pack(output_dir, pid)
            return None if found is None else str(found.get("status") or "open")

        # a finding reported again after the pack there was resolved is a new one: that pack is off every list
        ids = (_pack_name(pack_id, owner_repo, n) for n in itertools.count())
        finding_id = next(i for i in ids if standing(f"pack-{i}") != "resolved")
        new = build_pack_from_finding(
            Finding(
                id=finding_id,
                type=str(said.get("finding_type") or ""), severity=str(pack.priority.get("severity") or "MEDIUM"),
                repo=owner_repo, file_path=str(known[owner_repo] / rel) if rel else "", line=line,
                title=str(said.get("title") or ""),
                description=f"{said.get('description') or ''}\n\nFound in {source_repo} at "
                            f"{_relative(loc.get('file_path'), pack.repo.get('path')) or 'no file'} ({pack_id}). "
                            f"Moved here because: {reason}",
                evidence=str(loc.get("evidence") or ""), recommendation=str(said.get("recommendation") or ""),
                source=str(pack.provenance.get("source") or ""), found_by=pack.provenance.get("found_by"),
            ),
            repo_path=known[owner_repo],
            # no scan of the owner reports this wording again, so a scan kind would be closed as "not rescanned". Any other
            # keeps its kind, and with it whether it ever expires: a CVE or a person's own finding never does
            kind="diff_audit" if pack.kind in SCAN_KINDS else pack.kind,
            public_base_url=public_base_url)
        # The file's first lines are nobody's citation, and a checkout behind its dev shows other lines than dev's:
        # GC would close the pack when either changes
        if not lines or (rel and not _in_step(known[owner_repo] / rel, mirror.lines(rel))):
            new.location["code_snippet"] = ""
        new.provenance["moved_from"] = pack_id
        keeper = new.work_item_id
        gone = (None, "obsolete")  # nobody's work: a move opens it (again), or GC would close this pack straight after
        if standing(keeper) in gone:
            if twin := _same_finding(work.work_entries(Path(output_dir)), new):
                keeper = twin
                _rekey(new, twin)
            if standing(keeper) in gone:
                write_pack(new, output_dir)
        # Also when the pack was there already: a move that stopped before this line left it off every list
        upsert_index_entries(output_dir, [AgentCodingPack.from_dict(load_pack(output_dir, keeper) or {}, fallback_id=keeper)],
                             public_base_url=public_base_url)
        updated = update_pack_status(
            output_dir, pack_id, "wontfix", f"Duplicate of {keeper}: the fix lives in {owner_repo}. {reason}",
            expect=MOVABLE, public_base_url=public_base_url)
        there = load_pack(output_dir, keeper) or {}
    return {"id": pack_id, "status": (updated or {}).get("status"), "moved_to": keeper, "owner_repo": owner_repo,
            "moved_to_status": there.get("status"), "existing": (there.get("provenance") or {}).get("moved_from") != pack_id}


def _line_number(lines: str) -> int:
    """The line *lines* (``"12"`` or ``"12-30"``, the path's part after the colon) names, 0 for none."""
    if not lines:
        return 0
    try:
        number = int(lines.split("-", 1)[0])
    except ValueError:
        raise MoveRefused(f"path line {lines!r} must be a positive integer: name the line the fix is on, "
                          "or leave it out") from None
    if number < 1:
        raise MoveRefused(f"path line {lines!r} must be a positive integer: name the line the fix is on, "
                          "or leave it out")
    return number


def repo_name(owner_repo: str) -> str:
    """The scanned repo *owner_repo* names, with or without the suite owner (``owner/name``)."""
    from auditor.repo_visibility import OWNER

    login, _, name = owner_repo.partition("/")
    return name if name and login.lower() == OWNER.lower() else owner_repo


def _pack_name(pack_id: str, owner_repo: str, again: int) -> str:
    """The id (without ``pack-``) of *pack_id*'s pack in *owner_repo*: the same every time, so a retry finds it.
    *again* counts the earlier ones that were resolved."""
    digest = hashlib.sha256(f"{pack_id}|{owner_repo}{f'|{again}' if again else ''}".encode()).hexdigest()[:10]
    return f"{re.sub(r'[^a-z0-9]+', '-', owner_repo.lower()).strip('-')}-{digest}"


def _same_finding(entries: list[dict[str, Any]], new: AgentCodingPack) -> str:
    """The id of the owner's pack that already says *new*, or "": the same title in the same file (or both in none).
    Stricter than a scan's dedupe, which takes a third of the words for a rewording: here a wrong match closes a
    finding that is then on nobody's list. A scanner's rule id names a rule, not a finding, so its line must match
    too. Of several, one still being worked comes first."""
    repo, title, line = new.repo["name"], _title(new.narrative.get("title")), new.location["line"]
    file_path = repo_paths.rel_path(repo, str(new.location["file_path"]))
    same = [e for e in entries
            if e.get("repo") == repo and repo_paths.rel_path(repo, str(e.get("file_path") or "")) == file_path
            and _title(e.get("title")) == title and e.get("status") != "resolved" and not e.get("duplicate_of")
            and (not finding_match.is_rule_id(title) or (line and e.get("line") == line))]
    order = ("in_progress", "claimed", "unverified", "open", "wontfix", "obsolete")
    return str(min(same, key=lambda e: order.index(str(e.get("status") or "open")))["id"]) if same else ""


def _closed_there(output_dir: str | Path, entries: list[dict[str, Any]], owner_repo: str, title: Any,
                  file_path: str) -> tuple[str, dict[str, Any]] | None:
    """*owner_repo*'s ``wontfix`` pack with the same title (its id and the pack), if any: one in *file_path* first, then
    the last closed. Looser than :func:`_same_finding` (a caller may name no file), because it only points: nothing closes
    on it. A rule id names a rule, not a finding, so it points at nothing (as a scanner's pack does: the caller leaves
    those out, :data:`_RULE_TITLED`). One closed in bulk is passed over:
    nobody judged that code (``agent_pack.bulk_wontfix_others``)."""
    from auditor.agent_pack import BULK_WONTFIX_MAX, bulk_wontfix_others, load_pack, wontfix_closes

    wanted = _title(title)
    if not wanted or finding_match.is_rule_id(wanted):
        return None
    rel = repo_paths.rel_path(owner_repo, file_path) if file_path else ""
    same = [e for e in entries if e.get("repo") == owner_repo and e.get("status") == "wontfix"
            and not e.get("duplicate_of") and _title(e.get("title")) == wanted]
    same.sort(key=lambda e: (bool(rel) and repo_paths.rel_path(owner_repo, str(e.get("file_path") or "")) == rel,
                             str(e.get("status_updated_at") or "")), reverse=True)
    closes = wontfix_closes(output_dir) if same else {}
    for e in same:
        pack = load_pack(output_dir, str(e["id"])) or {}
        if bulk_wontfix_others(str(pack.get("status_note") or ""), str(pack.get("status_updated_at") or ""),
                               closes) < BULK_WONTFIX_MAX:
            return str(e["id"]), pack
    return None


def _answered(pack_id: str, pack: dict[str, Any]) -> str:
    """What points a refused move at *pack_id*, closed in the owner's repo, and the reason it gives. Whoever closed it
    wrote that, and an agent reads this, so it goes in an untrusted block."""
    reason = " ".join(str(pack.get("status_note") or "").split())
    if len(reason) > _REASON_SHOWN:
        reason = reason[:_REASON_SHOWN].rstrip() + "..."
    why = f", for this reason:\n{untrusted.block(reason)}\n" if reason else ", with no reason given. "
    return (f"{pack_id} there has the same title and was closed as wontfix{why}Read it, and "
            "check that its reason holds for this repo's copy too: if it does, close this pack as wontfix with a note "
            "naming it. ")


def _in_step(file: Path, on_dev: list[str] | None) -> bool:
    """Whether the checked-out *file*, which a pack's code is read from, is what dev has."""
    try:
        return file.read_text(encoding="utf-8", errors="replace").splitlines() == on_dev
    except OSError:
        return False


def _title(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


def _relative(file_path: Any, root: Any) -> str:
    """*file_path* without the checkout it was scanned in: a pack in another repo has no use for a host path."""
    path, base = str(file_path or ""), str(root or "").rstrip("/")
    if base and path.startswith(base + "/"):
        return path[len(base) + 1:]
    return Path(path).name if path.startswith("/") else path
