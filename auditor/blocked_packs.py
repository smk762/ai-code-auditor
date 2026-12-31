"""Packs blocked on something elsewhere: end a block once its reason may have, and don't let it expire before.

An agent that found the fix elsewhere could only say so (``blocked_on_repo`` feedback). The pack then left every
hand-off for good: on 2026-12-31, 141 open packs stood blocked, 8 of them naming what would unblock them, three of
those already merged, and no repo that owned a fix had been told. :mod:`auditor.pack_move` hands a pack to the repo that
owns its fix. For one that does wait for something, two things here:

* :func:`refresh` reads, once a night, which of the PRs and issues that blocked packs name have closed.
  :func:`auditor.pack_feedback.lapsed` ends a block by that, or by age when the report names none.
* :func:`expiry_from` keeps the 30-day expiry from closing a pack while it is blocked, and gives it the whole time
  again after. Feedback can keep a pack open that way. It never closes one.
"""
from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auditor import pack_feedback
from auditor.dev_blocked import Api, gh_api, when
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

MOVABLE = frozenset({"open", "unverified", "claimed", "in_progress"})  # a pack somebody may still work


def _latest(output_dir: str | Path, pack_ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
    """Each pack's latest verdict, where it is ``blocked_on_repo``, lapsed or not."""
    root = Path(output_dir) / pack_feedback.DIR_NAME
    if pack_ids is None:
        logs = [pack_feedback.verdicts(pack_feedback.read_log(p)) for p in (sorted(root.glob("*.jsonl")) if root.is_dir() else [])]
        found = {str(log[-1].get("pack_id") or ""): log[-1] for log in logs if log}
    else:
        found = {pid: log[-1] for pid in pack_ids
                 if (log := pack_feedback.verdicts(pack_feedback.for_pack(output_dir, pid)))}
    return {pid: e for pid, e in found.items() if e.get("category") == "blocked_on_repo"}


def expiry_from(output_dir: str | Path, *, now: datetime) -> dict[str, datetime]:
    """When each pack ever left blocked may start to expire: *now* while it is still blocked, else when that ended."""
    closed = pack_feedback.closed_refs(output_dir)
    return {pid: pack_feedback.lapsed(e, closed, now=now) or now for pid, e in _latest(output_dir).items()}


def refresh(output_dir: str | Path, *, api: Api = gh_api, now: datetime | None = None) -> dict[str, Any]:
    """Read the state of every PR and issue an open pack's block names, and keep those that closed and when. One that
    can't be read keeps what was last known."""
    from auditor import work

    now = now or datetime.now(timezone.utc)
    out = Path(output_dir)
    ids = [str(e["id"]) for e in work.work_entries(out) if str(e.get("status") or "open") in MOVABLE]
    before = pack_feedback.closed_refs(out)
    closed: dict[str, str] = {}
    unread: list[str] = []
    urls = {str(e.get("blocked_on") or "") for e in _latest(out, ids).values()} - {""}
    for url in sorted(urls):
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
            continue
        if row.get("state") == "closed":
            closed[url] = (when(row.get("closed_at")) or now).isoformat()
    atomic_write_text(out / pack_feedback.REFS_NAME, json.dumps({"at": now.isoformat(), "closed": closed}, indent=1))
    return {"named": len(urls), "closed": len(closed), "unread": unread}


def run_quietly(output_dir: str | Path, *, run: Callable[..., dict[str, Any]] = refresh) -> dict[str, Any]:
    """Pipeline step: never fail the caller over housekeeping."""
    try:
        return run(output_dir)
    except Exception as exc:  # pipeline step: never fail the caller over housekeeping
        logger.warning("blocked packs failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
