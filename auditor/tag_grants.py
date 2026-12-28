"""Tag grants (#608 task 1): a person's standing permission for the server to tag one repo, at one level, with an
expiry.

Three levels, lowest first (:data:`LEVELS`), each above ``merge``; a grant at a level includes the ones below it:

- ``nightly``: the server may tag ``dev``'s tip ``nightly-YYYY-MM-DD`` (UTC);
- ``rc``: the server may tag an aged nightly-tagged commit ``vX.Y.Z-rc.N``;
- ``release``: the server may tag ``vX.Y.Z`` on ``main``'s merge commit, after a person merged the dev → main PR.

The unit is the repo, not an agent: a tag covers everyone's merged work. A grant names one repo (never ``*``), its
level, why (``merge_grants.MIN_REASON`` characters or more), who gave it, and until when (required, at most
``merge_grants.MAX_DAYS`` days after it was given): the same rules as a merge grant (``merge_grants.checked``).

What a grant does, and only that: while it is live, ``POST /audit/autonomy/tag`` (``auditor/server_tag.py``) may
create a tag at that level in that repo when every other condition of the level holds at the moment of the tag. A
grant never tags anything by itself, and the server never adds one: the API routes refuse every agent token,
``admin`` included, and the CLI needs an admin JWT when auth is on.

``reports/tag_grants.jsonl`` is the record: one line per ``grant`` or ``revoke``, only ever appended. The live grants
are the fold of it, less the expired ones; a line that isn't a whole grant grants nothing, and
one that can't be read turns every grant off (``auditor/authority_log.py``). This file is
merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import merge_grants
from auditor.merge_grants import GrantError

LOG_NAME = "tag_grants.jsonl"
LEVELS: tuple[str, ...] = ("nightly", "rc", "release")  # lowest first: a grant includes every level before its own
__all__ = ["LEVELS", "LOG_NAME", "GrantError", "add", "covering", "is_level", "live", "revoke"]


def is_level(v: object) -> bool:
    return v in LEVELS


def _repo(repo: str) -> str:
    got = merge_grants._repos([repo])
    if len(got) != 1:
        raise GrantError("a tag grant names one repo")
    return got[0]


def add(*, repo: str, level: str, reason: str, by: str, expires: datetime | str,
        output_dir: str | Path | None = None, now: datetime | None = None, recorded_by: str = "") -> dict[str, Any]:
    """Record a grant. *by* names the person who gave it; *recorded_by* is how the request authenticated (the API's
    caller) or ``cli``. Raises GrantError for anything not as the module docstring says."""
    now = now or datetime.now(UTC)
    if not is_level(level):
        raise GrantError(f"level {level!r} is not one of {LEVELS}")
    who, exp = merge_grants.checked(reason, by, expires, now)
    row = {"action": "grant", "id": "tg-" + uuid.uuid4().hex[:10], "at": now.isoformat(timespec="seconds"),
           "repo": _repo(repo), "level": level, "reason": reason.strip(), "by": who,
           "recorded_by": recorded_by or "cli", "expires": exp.isoformat(timespec="seconds")}
    merge_grants.check_readable(output_dir, LOG_NAME)
    merge_grants._append(output_dir, row, LOG_NAME)
    return row


def revoke(grant_id: str, *, reason: str, by: str, output_dir: str | Path | None = None,
           now: datetime | None = None, recorded_by: str = "") -> dict[str, Any]:
    """End a live tag grant now."""
    if len((reason or "").strip()) < merge_grants.MIN_REASON:
        raise GrantError(f"revoking needs a reason of at least {merge_grants.MIN_REASON} characters")
    if not (by or "").strip():
        raise GrantError("a revocation names the person who made it (by)")
    now = now or datetime.now(UTC)
    merge_grants.check_readable(output_dir, LOG_NAME)
    if not merge_grants.revocable(merge_grants._read(output_dir, LOG_NAME), grant_id, now):
        raise GrantError(f"no live tag grant {grant_id!r}")
    row = {"action": "revoke", "id": "tgr-" + uuid.uuid4().hex[:10], "grant": grant_id,
           "at": now.isoformat(timespec="seconds"), "reason": reason.strip(), "by": by.strip(),
           "recorded_by": recorded_by or "cli"}
    merge_grants._append(output_dir, row, LOG_NAME)
    return row


def _whole(row: Mapping[str, Any], now: datetime) -> bool:
    """Whether *row* reads as a whole tag grant at *now*: readable dates inside the window
    (:func:`merge_grants.whole_grant`) and one real repo at a known level. A row that isn't whole grants nothing, and
    must not take an id from a row that is."""
    if not merge_grants.in_window(row, now):
        return False
    repo = row.get("repo")
    return isinstance(repo, str) and bool(repo) and repo != merge_grants.ANY and is_level(row.get("level"))


def live(output_dir: str | Path | None = None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Tag grants not revoked and live by their dates (:func:`merge_grants.in_window`: not expired, at most
    ``MAX_DAYS`` long, and not dated ahead of this host's clock), oldest first. A line without an id, one repo or a
    known level grants nothing, and neither stands nor cancels an earlier grant with its id."""
    now = now or datetime.now(UTC)
    grants: dict[str, dict[str, Any]] = {}
    for row in merge_grants._read(output_dir, LOG_NAME):
        if row.get("action") == "grant" and row.get("id"):
            if _whole(row, now):  # only a whole grant takes the id; a malformed row leaves the earlier one be
                grants[str(row["id"])] = row
        elif row.get("action") == "revoke":
            grants.pop(str(row.get("grant")), None)
    out = list(grants.values())
    # Insertion order is the first time an id was seen, not its `at`: a re-recorded id keeps its old slot, and a
    # log written out of order was never checked. Oldest first is by the grant's own date.
    def _at(g: dict[str, Any]) -> datetime:
        when = merge_grants._when(g.get("at"))
        assert when is not None  # in_window already dropped a grant with no readable at
        return when

    out.sort(key=_at)
    return out


def covering(repo: str, level: str, *, output_dir: str | Path | None = None,
             now: datetime | None = None) -> dict[str, Any] | None:
    """The live grant for *repo* at *level* or above (the highest level first, then the oldest), or None. An empty
    repo or an unknown level is covered by nothing."""
    if not repo or not is_level(level):
        return None
    hits = [g for g in live(output_dir, now=now) if g["repo"] == repo and LEVELS.index(g["level"]) >= LEVELS.index(level)]
    return max(hits, key=lambda g: LEVELS.index(g["level"]), default=None)
