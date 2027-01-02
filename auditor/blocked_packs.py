"""Packs blocked on something elsewhere: end a block once its reason may have, and don't let it expire before.

An agent that found the fix elsewhere could only say so (``blocked_on_repo`` feedback). The pack then left every
hand-off for good: on 2026-12-31, 141 open packs stood blocked, 8 of them naming what would unblock them, three of
those already merged, and no repo that owned a fix had been told. :mod:`auditor.pack_move` hands a pack to the repo that
owns its fix. For one that does wait for something, two things here:

* :func:`refresh` reads, once a night, which of the PRs and issues that blocked packs name have closed.
  :func:`auditor.pack_feedback.lapsed` ends a block by that, or by age when the report names none or GitHub has no
  such PR or issue.
* :func:`expiry_from` keeps the 30-day expiry from closing a pack while it is blocked, and gives it the whole time
  again after. A pack waiting for a person's decision is kept open the same way, and so is one only a person may work
  (:func:`auditor.person_packs.person_only`), for as long as it is open: no agent can take it before its time is up.
  Feedback never closes one.
"""
from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from auditor import pack_feedback, person_packs
from auditor.dev_blocked import Api, gh_api, when
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

MOVABLE = frozenset({"open", "unverified", "claimed", "in_progress"})  # a pack somebody may still work


def _blocks(entries: list[dict[str, Any]]) -> list[tuple[dict[str, Any], datetime | None]]:
    """The ``blocked_on_repo`` reports among a pack's *entries*, each with when a later verdict replaced it."""
    said = pack_feedback.verdicts(entries)
    return [(e, when(said[i + 1].get("at")) if i + 1 < len(said) else None)
            for i, e in enumerate(said) if e.get("category") == "blocked_on_repo"]


def expiry_from(output_dir: str | Path, *, now: datetime) -> dict[str, datetime]:
    """When each pack ever left blocked may start to expire: *now* while it is still blocked, else when its last block
    ended or a later verdict replaced it. A report whose time can't be read holds nothing back. A pack agents refused
    is the same: *now* while it waits for a person, then from their ``decided`` answer. One only a person may work is
    always *now*: age never closes it, only what shows its finding is gone."""
    from auditor import work

    closed = pack_feedback.closed_refs(output_dir)
    root = Path(output_dir) / pack_feedback.DIR_NAME
    found: dict[str, datetime] = {}
    for path in sorted(root.glob("*.jsonl")) if root.is_dir() else []:
        entries = pack_feedback.read_log(path)
        for e, replaced in _blocks(entries):
            if when(e.get("at")) is None:
                continue
            pid, end = str(e.get("pack_id") or ""), pack_feedback.lapsed(e, closed, now=now) or now
            end = min(end, replaced) if replaced else end
            found[pid] = max(end, found.get(pid, end))
        pid = str(entries[-1].get("pack_id") or "") if entries else ""
        answered = [at for e in entries if e.get("category") == pack_feedback.DECIDED and (at := when(e.get("at")))]
        # a block was counted above, by its own end or the report that replaced it
        waits = any(e.get("category") != "blocked_on_repo" for e in pack_feedback.pack_refusals(output_dir, pid, now=now))
        if start := now if waits else max(answered, default=None):
            found[pid] = max(start, found.get(pid, start))
    found.update({str(e["id"]): now for e in work.work_entries(Path(output_dir)) if person_packs.person_only(e)})
    return found


def _named(output_dir: Path, pack_ids: Iterable[str]) -> dict[str, datetime | None]:
    """Every PR and issue a block of these packs names, and when it was last named. Replaced reports count too:
    :func:`pack_feedback.standing` still reads them."""
    named: dict[str, datetime | None] = {}
    for pid in pack_ids:
        for e, _ in _blocks(pack_feedback.for_pack(output_dir, pid)):
            if url := str(e.get("blocked_on") or ""):
                at, last = when(e.get("at")), named.get(url)
                named[url] = max(at, last) if at and last else at or last
    return named


def _missing(exc: Exception) -> bool:
    """Whether ``gh`` said GitHub has no such PR or issue (or none this login may see), not that the read failed."""
    return isinstance(exc, subprocess.CalledProcessError) and any(code in str(exc.stderr or "") for code in ("HTTP 404", "HTTP 410"))


def refresh(output_dir: str | Path, *, api: Api = gh_api, now: datetime | None = None) -> dict[str, Any]:
    """Read the state of every PR and issue an open pack's block names, and keep those that closed and when. One that
    can't be read keeps what was last known; one GitHub doesn't have ends its block by age, as if it named none."""
    from auditor import work

    now = now or datetime.now(timezone.utc)
    out = Path(output_dir)
    ids = [str(e["id"]) for e in work.work_entries(out) if str(e.get("status") or "open") in MOVABLE]
    before = pack_feedback.closed_refs(out)
    closed: dict[str, str] = {}
    unread: list[str] = []
    named = _named(out, ids)
    for url, named_at in sorted(named.items(), key=lambda kv: kv[0]):
        try:
            ref = pack_feedback.clean_blocked_on(url)
            owner, repo, kind, number = ref.removeprefix("https://github.com/").split("/")
            # a PR as a PR: a login may read a private repo's PRs and not its issues
            row = api(f"repos/{owner}/{repo}/{'pulls' if kind == 'pull' else 'issues'}/{number}", "{state, closed_at}")[0]
        except (subprocess.SubprocessError, OSError, ValueError, IndexError) as exc:
            logger.warning("blocked packs: couldn't read %s: %s", url, exc)
            unread.append(url)
            if url in before:
                closed[url] = before[url].isoformat()
            elif _missing(exc) and named_at and (end := named_at + timedelta(days=pack_feedback.RECHECK_DAYS)) <= now:
                closed[url] = end.isoformat()
            continue
        if row.get("state") == "closed":
            closed[url] = (when(row.get("closed_at")) or now).isoformat()
    atomic_write_text(out / pack_feedback.REFS_NAME, json.dumps({"at": now.isoformat(), "closed": closed}, indent=1))
    return {"named": len(named), "closed": len(closed), "unread": unread}


def run_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline step: never fail the caller over housekeeping."""
    try:
        return refresh(output_dir)
    except Exception as exc:  # pipeline step: never fail the caller over housekeeping
        logger.warning("blocked packs failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
