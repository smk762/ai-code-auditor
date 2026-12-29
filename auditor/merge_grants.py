"""Merge grants (#546 task 5): a person's standing permission for the server to merge, recorded with an expiry.

Before this, "merge on green for this epic" was something a person said in a chat and nothing kept. A grant
writes it down: which agent (or ``*`` for any), in which repos, up to which risk tier (optional; none means any
tier), why (``MIN_REASON`` characters or more), who gave it, and until when (required, at most ``MAX_DAYS`` days
after it was given).

What a grant does, and only that: while it is live, ``POST /audit/autonomy/merge`` (``auditor/server_merge.py``)
may merge a PR in its scope when the agent's own rank (``autonomy.decide_pr``) is ``pr``, as if the agent held
``merge`` for that one PR. It is applied by asking ``decide_pr`` again with the grant as an override for that exact
agent, tier and repo, so every other rule of decide still holds: a grant never beats a sensitive change, the merge
policy paths, a suspension (``report``), a pinned rank in the config, a PR whose diff no validate_patch run by that
agent's token matches, or a draft. Green CI on the head, the repo's merge signal and the base branch are checked by
the merge route after decide, grant or not.

``reports/merge_grants.jsonl`` is the record: one line per ``grant`` or ``revoke``, only ever appended. The live
grants are the fold of it, less the expired ones; while a line of it can't be read, there are none
(``auditor/authority_log.py``). Only a person adds or revokes one: the API routes refuse every
agent token, ``admin`` included (an agent must not grant itself), and the CLI needs an admin JWT when auth is on.
This file is merge policy (``autonomy.POLICY_PATHS``).
"""
from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import authority_log, risk

logger = logging.getLogger(__name__)

LOG_NAME = "merge_grants.jsonl"
ANY = "*"
MIN_REASON = 20
MAX_DAYS = 30
_AT_SKEW = timedelta(minutes=5)  # how far a grant's `at` may sit ahead of this host's clock
MAX_REPOS = 50
_ABOUT = {"grant": "id", "revoke": "grant"}  # each action and the field naming its grant (authority_log.read)


class GrantError(ValueError):
    """A grant or revocation that can't be recorded as asked."""


def _out(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _read(output_dir: str | Path | None, log_name: str = LOG_NAME) -> list[dict[str, Any]]:
    """The log's rows, or none of them when it doesn't read whole: the line that can't be read may be a revocation,
    so no grant stands."""
    log = authority_log.read(_out(output_dir) / log_name, _ABOUT)
    if log.damage:
        logger.warning("%s: no grant in it counts until then", log.damage)
        return []
    return log.rows


def _append(output_dir: str | Path | None, row: dict[str, Any], log_name: str = LOG_NAME) -> None:
    authority_log.append(_out(output_dir) / log_name, row)


def check_readable(output_dir: str | Path | None, log_name: str = LOG_NAME) -> None:
    """GrantError when the log doesn't read whole: a grant added to it would not count, and every grant in it is off
    already, so there is nothing to revoke. Tag grants ask the same of theirs."""
    if damage := authority_log.read(_out(output_dir) / log_name, _ABOUT).damage:
        raise GrantError(f"{damage}, then try again. Until then no grant in it counts")


def _when(v: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _agent(agent: str) -> str:
    from auditor.trailers import parse_agent

    a = str(agent or "").strip()
    if a == ANY:
        return ANY
    canon = parse_agent(a)
    if not canon:
        raise GrantError(f"agent {a!r} is not an agent id (<tool>[:<model>]) or {ANY}")
    return canon


def _repos(repos: Iterable[str]) -> list[str]:
    out = list(dict.fromkeys(str(r).strip() for r in repos if str(r).strip()))
    if not out:
        raise GrantError("a grant names at least one repo")
    if ANY in out:
        raise GrantError("a grant names its repos: * (every repo) is not allowed")
    if len(out) > MAX_REPOS:
        raise GrantError(f"a grant names at most {MAX_REPOS} repos")
    bad = [r for r in out if "/" in r or " " in r or len(r) > 100]
    if bad:
        raise GrantError(f"not a repo name: {bad[0]!r} (the suite's repo name, not owner/name)")
    return out


def checked(reason: str, by: str, expires: datetime | str, now: datetime) -> tuple[str, datetime]:
    """``(by, expiry)`` for a grant given now, or GrantError: a reason of ``MIN_REASON`` characters or more, a named
    person, and an expiry in the future and at most ``MAX_DAYS`` days away. Tag grants (``auditor/tag_grants.py``)
    hold to the same."""
    if len((reason or "").strip()) < MIN_REASON:
        raise GrantError(f"a grant needs a reason of at least {MIN_REASON} characters")
    who = (by or "").strip()
    if not who or len(who) > 80:
        raise GrantError("a grant names the person who gave it (by, up to 80 characters)")
    exp = expires if isinstance(expires, datetime) else _when(expires)
    if exp is None:
        raise GrantError("a grant needs an expiry (an ISO date and time)")
    exp = exp if exp.tzinfo else exp.replace(tzinfo=UTC)
    if exp <= now:
        raise GrantError("the expiry is already past")
    if exp - now > timedelta(days=MAX_DAYS):
        raise GrantError(f"a grant lasts at most {MAX_DAYS} days")
    return who, exp


def add(*, agent: str, repos: Iterable[str], reason: str, by: str, expires: datetime | str,
        tier_ceiling: str = "", output_dir: str | Path | None = None, now: datetime | None = None,
        recorded_by: str = "") -> dict[str, Any]:
    """Record a grant. *by* names the person who gave it; *recorded_by* is how the request authenticated (the API's
    caller) or ``cli``. Raises GrantError for anything not as the module docstring says."""
    now = now or datetime.now(UTC)
    who, exp = checked(reason, by, expires, now)
    tier = (tier_ceiling or "").strip().upper()
    if tier and not risk.is_tier(tier):
        raise GrantError(f"tier ceiling {tier_ceiling!r} is not one of {risk.TIERS}")
    row = {"action": "grant", "id": "mg-" + uuid.uuid4().hex[:10], "at": now.isoformat(timespec="seconds"),
           "agent": _agent(agent), "repos": _repos(repos), "tier_ceiling": tier or None,
           "reason": reason.strip(), "by": who, "recorded_by": recorded_by or "cli",
           "expires": exp.isoformat(timespec="seconds")}
    check_readable(output_dir)
    _append(output_dir, row)
    return row


def revoke(grant_id: str, *, reason: str, by: str, output_dir: str | Path | None = None,
           now: datetime | None = None, recorded_by: str = "") -> dict[str, Any]:
    """End a live grant now."""
    if len((reason or "").strip()) < MIN_REASON:
        raise GrantError(f"revoking needs a reason of at least {MIN_REASON} characters")
    if not (by or "").strip():
        raise GrantError("a revocation names the person who made it (by)")
    now = now or datetime.now(UTC)
    check_readable(output_dir)
    if not revocable(_read(output_dir), grant_id, now):
        raise GrantError(f"no live grant {grant_id!r}")
    row = {"action": "revoke", "id": "mgr-" + uuid.uuid4().hex[:10], "grant": grant_id,
           "at": now.isoformat(timespec="seconds"), "reason": reason.strip(), "by": by.strip(),
           "recorded_by": recorded_by or "cli"}
    _append(output_dir, row)
    return row


def revocable(rows: Iterable[Mapping[str, Any]], grant_id: str, now: datetime) -> bool:
    """Whether *grant_id* is a grant in *rows* not yet revoked and not expired. Wider than :func:`live` on purpose:
    a grant dated ahead of this host's clock isn't live yet but will be, so a person must be able to end it now."""
    found = False
    for row in rows:
        if row.get("action") == "grant" and str(row.get("id")) == grant_id:
            found = True
            exp = _when(row.get("expires"))
            found = exp is None or exp > now  # an unreadable expiry grants nothing, but revoking it is harmless
        elif row.get("action") == "revoke" and str(row.get("grant")) == grant_id:
            found = False
    return found


def in_window(g: Mapping[str, Any], now: datetime) -> bool:
    """Whether grant *g* is live at *now* by its dates: a readable ``at`` and ``expires``, not expired, at most
    :data:`MAX_DAYS` long, and the cap holding against the clock too: an ``at`` stamped in the future (or after the
    expiry) made ``expires - at`` small or negative, and a grant years long passed. The one copy merge and tag
    grants both read. Only a person's grant command writes either log."""
    exp, at = _when(g.get("expires")), _when(g.get("at"))
    if exp is None or at is None or exp <= now or exp - at > timedelta(days=MAX_DAYS):
        return False
    return not (at > now + _AT_SKEW or at > exp or exp - now > timedelta(days=MAX_DAYS))


def well_formed_grant(row: Mapping[str, Any]) -> bool:
    """Whether *row* has a grant's readable dates and valid scope, without checking whether it is live now."""
    if _when(row.get("expires")) is None or _when(row.get("at")) is None:
        return False
    repos = row.get("repos")
    if not isinstance(repos, list) or not repos or ANY in repos:
        return False
    tier = row.get("tier_ceiling")
    return tier is None or risk.is_tier(tier)


def whole_grant(row: Mapping[str, Any], now: datetime) -> bool:
    """Whether *row* reads as a whole grant at *now*: valid scope and dates inside the window. A malformed row grants
    nothing, while a well-formed row that has expired is still a later definition of its id."""
    return well_formed_grant(row) and in_window(row, now)


def live(output_dir: str | Path | None = None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Grants not revoked and not expired, oldest first. A malformed line grants nothing; a well-formed expired
    re-grant is a later definition and cancels the earlier grant with its id."""
    now = now or datetime.now(UTC)
    grants: dict[str, dict[str, Any]] = {}
    for row in _read(output_dir):
        if row.get("action") == "grant" and row.get("id"):
            grant_id = str(row["id"])
            if whole_grant(row, now):
                grants[grant_id] = row
            elif well_formed_grant(row) and (_when(row.get("expires")) or datetime.max.replace(tzinfo=UTC)) <= now:
                grants.pop(grant_id, None)
        elif row.get("action") == "revoke":
            grants.pop(str(row.get("grant")), None)
    # whole_grant already dropped a grant that isn't in the window, has no repos or names an unknown tier, so what is
    # left needs no second filter here.
    out = list(grants.values())
    # Insertion order is the first time an id was seen, not its `at`: a re-recorded id keeps its old slot, and a
    # log written out of order was never checked. Oldest first is by the grant's own date.
    def _at(g: dict[str, Any]) -> datetime:
        # whole_grant already dropped a grant with no readable at; the fallback keeps a stripped assert from crashing
        return _when(g.get("at")) or datetime.min.replace(tzinfo=UTC)

    out.sort(key=_at)
    return out


def covering(agent: str, repo: str, tier: str, *, output_dir: str | Path | None = None,
             now: datetime | None = None) -> dict[str, Any] | None:
    """The first live grant whose scope holds *agent* (canonical id), *repo* and *tier*, or None. An empty agent
    or repo, or an unknown tier, is covered by nothing."""
    from auditor.trailers import parse_agent

    who = parse_agent(agent)
    if not who or not repo or not risk.is_tier(tier):
        return None
    for g in live(output_dir, now=now):
        if g.get("agent") not in (ANY, who) or repo not in g["repos"]:
            continue
        ceiling = g.get("tier_ceiling")
        if ceiling and risk.TIERS.index(tier) > risk.TIERS.index(ceiling):
            continue
        return g
    return None
