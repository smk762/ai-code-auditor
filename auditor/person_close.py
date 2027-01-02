"""A pack a person closed, and what has turned up since: the record every pack writer reads (``agent_pack``).

``governance.closed_by_person`` is set when a person closes a pack as ``wontfix``: an answer on the decision page, or the
status route or CLI with a person's own credential. It says who and when; the why is the pack's ``status_note``. While it
stands only a person changes the pack's status: ``AgentCodingPack.apply_status`` and ``write_pack`` refuse every other
caller, so a route, a nightly step or a scan that was never told about the rule is refused too. The record goes when a person reopens the pack.

A close with no record (an agent's, a job's, GC's, or any made before this existed) has no such protection. The shared
token closed packs for agents too until it was rotated, so an old one can't be told from a person's.

``evidence`` on the record holds what the nightly steps found after the close, one entry per kind: ``scan``, a scan that
reported the finding again, and ``recheck``, GC finding that code the reason cites has changed. Neither moves the pack.
:mod:`auditor.reconsider` asks the person about them, once per ``key``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from argus_cortex.hashing import sha256_hex

KEY = "closed_by_person"
MAX_WHY = 300


def record(data: Mapping[str, Any]) -> dict[str, Any] | None:
    """The person's close that stands on a pack (its stored dict), or None."""
    return of(data.get("status"), data.get("governance"))


def of(status: Any, governance: Any) -> dict[str, Any] | None:
    found = governance.get(KEY) if isinstance(governance, Mapping) else None
    return found if status == "wontfix" and isinstance(found, dict) and found.get("by") else None


def new(by: str, at: str) -> dict[str, Any]:
    return {"by": by, "at": at}


def same(a: Mapping[str, Any] | None, b: Mapping[str, Any] | None) -> bool:
    """Whether two records are one close, whatever evidence each has."""
    return bool(a and b) and [a.get(k) for k in ("by", "at")] == [b.get(k) for k in ("by", "at")]  # type: ignore[union-attr]


def add_evidence(close: dict[str, Any], kind: str, key: str, why: str) -> None:
    """Note what turned up, in place. The same thing found again keeps the time it was first found: a nightly scan that
    repeats itself is not new evidence each night."""
    now, had = datetime.now(UTC).isoformat(), (close.get("evidence") or {}).get(kind) or {}
    first = had.get("first_at") if had.get("key") == key else None
    close["evidence"] = {**(close.get("evidence") or {}),
                         kind: {"key": key, "first_at": first or now, "at": now, "why": why[:MAX_WHY]}}


def code_key(location: Mapping[str, Any]) -> str:
    """The cited code as a short hash: the same lines reported again are the same evidence."""
    from auditor.pack_gc import cited_core

    snippet = str(location.get("code_snippet") or "")
    try:
        core = cited_core(snippet, int(location.get("line") or 0))
    except (TypeError, ValueError):
        core = []
    return sha256_hex("\n".join(core or snippet.split()).encode("utf-8", "replace"))[:12]


def index_entry(status: Any, governance: Any) -> dict[str, Any]:
    """What INDEX.json keeps of the close, so nothing opens every pack to find the few with new evidence."""
    close = of(status, governance)
    return {KEY: {k: close[k] for k in ("by", "at", "evidence") if close.get(k)}} if close else {}


def how_to_ask(pack_id: str) -> str:
    return (f"POST /audit/packs/{pack_id}/feedback (MCP pack_feedback) with category \"reconsider\", a message saying why and "
            "evidence (a commit, a PR or issue, path:line). The pack stays closed until they answer")
