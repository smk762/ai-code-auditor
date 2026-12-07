"""Per-agent API tokens (#270): who an agent is, decided by the server, with a scope and a way to cut it off.

Every agent used to share ``AI_AUDIT_API_TOKEN``, and the ``agent`` on a request is self-reported (#231), so
one agent couldn't be revoked without all of them and the server couldn't say who made a change. Now each
agent can hold its own token. The file (``AI_AUDIT_AGENT_TOKENS``, default
``~/.config/ai-code-auditor/agents/tokens.yaml``, outside git) keeps only each token's sha256::

    tokens:
      - sha256: <hex>
        agent: claude-code:claude-opus-5.5   # <tool>[:<model>], as trailers.agent_id makes it
        scope: work                          # read | work | admin
        created: 2026-12-03T00:00:00+00:00
        expires: 2027-03-03T00:00:00+00:00   # optional
        revoked: 2026-12-04T00:00:00+00:00   # set by `ai-audit agent-token revoke`; refused at once
        note: why it exists

Scopes: ``read`` writes nothing; ``work`` is the pack loop (claim and status, feedback, validate_patch, a
cycle proposal), never ``force`` or an ``override_reason``; ``admin`` is everything, decisions and overrides
included. The shared token keeps working as ``admin`` until the agents have moved, then is retired by
unsetting it. The file is re-read when it changes, so a revocation takes effect on the next request.

Agents use their own tokens, read from ``AI_AUDIT_AGENT_TOKEN``; the shared token is for people and the CLI.
The agent sessions this host launches (the pack loop) get theirs from :func:`session_token`: one ``work`` token
per agent id, minted with :func:`add` and kept in clear only in the session store (``AI_AUDIT_AGENT_SESSION_TOKENS``,
default ``~/.config/ai-code-auditor/agent-sessions/tokens.yaml``: 0600 in a 0700 directory, outside the
directory the API container mounts). A stored token that is revoked, expired, expiring within a day or no
longer ``work`` is replaced, and the old one revoked.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor.fsutil import atomic_write_text, host_path

SCOPES = ("read", "work", "admin")
DEFAULT_PATH = "~/.config/ai-code-auditor/agents/tokens.yaml"
TOKEN_PREFIX = "aat_"
ENV_VAR = "AI_AUDIT_AGENT_TOKEN"  # where an agent reads its own token; never the shared AI_AUDIT_API_TOKEN
SESSION_STORE_PATH = "~/.config/ai-code-auditor/agent-sessions/tokens.yaml"
SESSION_EXPIRES_DAYS = 30

# Where an agent finds its own work token when AI_AUDIT_AGENT_TOKEN is empty: the Argus suite file holds one per model
# (AUDIT_WORK_OPUS, _SONNET, _HAIKU). Only that one line is read: sourcing the whole file would put the shared
# AI_AUDIT_API_TOKEN and the provider keys in the agent's shell. Every surface that hands agents the loop says this.
SUITE_FILE = "/etc/argus/suite.env"
SUITE_TOKEN_VARS = ("AUDIT_WORK_OPUS", "AUDIT_WORK_SONNET", "AUDIT_WORK_HAIKU")
SUITE_TOKEN_STEP = (
    "If AI_AUDIT_AGENT_TOKEN is empty, load your model's work token from the Argus suite file " + SUITE_FILE
    + ", reading only that one line and never printing it: "
    "`export AI_AUDIT_AGENT_TOKEN=\"$(sed -n 's/^AUDIT_WORK_OPUS=//p' " + SUITE_FILE + ")\"` "
    "(AUDIT_WORK_SONNET or AUDIT_WORK_HAIKU on those models). Don't source the whole file: it also holds the shared "
    "token and provider keys. If the file has no token for your model, or you still get a 401, ask the user for one "
    "(`ai-audit agent-token add --agent <tool>:<model> --scope work`); don't search .env or settings files for it."
)

# What a ``work`` token may call. Every other write route needs ``admin``.
WORK_ROUTES = frozenset({
    ("POST", "/audit/packs/{pack_id}/status"),
    ("POST", "/audit/packs/{pack_id}/feedback"),
    ("POST", "/audit/validate_patch"),
    ("POST", "/audit/cycles/{cycle_id}/proposal"),
})


class TokenRefused(Exception):
    """A known agent token that may not act: revoked, expired, or outside its scope."""


@dataclass(frozen=True)
class Grant:
    agent: str
    scope: str


def path() -> Path:
    return Path(host_path(os.getenv("AI_AUDIT_AGENT_TOKENS", "").strip() or DEFAULT_PATH))


def digest(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


_cache_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "rows": []}


def _load() -> list[dict[str, Any]]:
    p = path()
    try:
        st = p.stat()
    except OSError:
        return []
    key = (str(p), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["rows"]
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        # An unreadable file must not open the API: no agent token is accepted until it is fixed.
        raise TokenRefused(f"agent token file unreadable: {exc.__class__.__name__}") from exc
    rows = [r for r in (data.get("tokens") or []) if isinstance(r, dict)]
    with _cache_lock:
        _cache.update(key=key, rows=rows)
    return rows


def configured() -> bool:
    """Whether any agent token exists, which turns auth on even with no shared token set."""
    try:
        return bool(_load())
    except TokenRefused:
        return True


def _when(v: Any) -> datetime | None:
    if not v:
        return None
    try:
        t = v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)  # unparseable: treat as already past
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def resolve(token: str, *, now: datetime | None = None) -> Grant | None:
    """The grant for *token*, None when it is no agent token. Raises TokenRefused when it is one that may not
    act at all (revoked or expired)."""
    if not token or not token.strip():
        return None
    h = digest(token)
    now = now or datetime.now(UTC)
    for row in _load():
        if not secrets.compare_digest(str(row.get("sha256") or ""), h):
            continue
        if _when(row.get("revoked")):
            raise TokenRefused(f"agent token for {row.get('agent')} was revoked")
        exp = _when(row.get("expires"))
        if exp and exp <= now:
            raise TokenRefused(f"agent token for {row.get('agent')} expired")
        scope = str(row.get("scope") or "")
        if scope not in SCOPES:
            raise TokenRefused(f"agent token for {row.get('agent')} has no valid scope")
        return Grant(agent=str(row.get("agent") or ""), scope=scope)
    return None


def allows(grant: Grant, method: str, route: str) -> bool:
    if grant.scope == "admin":
        return True
    if grant.scope == "work":
        return (method, route) in WORK_ROUTES
    return False


# ── the CLI's side: the only writer ─────────────────────────────────────────

def _save(rows: list[dict[str, Any]]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(p, yaml.safe_dump({"tokens": rows}, sort_keys=False), mode=0o600)


def _rows_for_edit() -> list[dict[str, Any]]:
    p = path()
    if not p.exists():
        return []
    return [dict(r) for r in (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("tokens") or []
            if isinstance(r, dict)]


def add(agent: str, scope: str, *, expires_days: int | None = None, note: str = "",
        now: datetime | None = None) -> str:
    """Make a token for *agent* and return it: the only time it is ever shown. The file keeps its hash."""
    from auditor.trailers import parse_agent

    aid = parse_agent(agent)
    if not aid:
        raise ValueError(f"not an agent id: {agent!r}; want <tool>[:<model>], e.g. claude-code:claude-opus-5.5")
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    now = now or datetime.now(UTC)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    row: dict[str, Any] = {"sha256": digest(token), "agent": aid, "scope": scope,
                           "created": now.isoformat(timespec="seconds")}
    if expires_days:
        row["expires"] = (now + timedelta(days=expires_days)).isoformat(timespec="seconds")
    if note:
        row["note"] = note
    _save([*_rows_for_edit(), row])
    return token


def revoke(*, agent: str = "", sha_prefix: str = "", now: datetime | None = None) -> int:
    """Revoke every live token of *agent*, or the one whose hash starts with *sha_prefix*. Returns how many."""
    if not agent and len(sha_prefix) < 8:
        raise ValueError("name an agent, or at least 8 characters of a token's sha256 (from `list`)")
    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    rows, n = _rows_for_edit(), 0
    for r in rows:
        if r.get("revoked"):
            continue
        if (agent and r.get("agent") == agent) or (sha_prefix and str(r.get("sha256", "")).startswith(sha_prefix)):
            r["revoked"] = stamp
            n += 1
    if n:
        _save(rows)
    return n


def listing() -> list[dict[str, Any]]:
    """Every token without anything that could be used: agent, scope, dates and a hash prefix. Creates the
    file's directory, so compose's bind mount of it isn't made by docker as root."""
    path().parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return [{"sha256": str(r.get("sha256", ""))[:12], **{k: r.get(k) for k in
             ("agent", "scope", "created", "expires", "revoked", "note") if r.get(k)}} for r in _rows_for_edit()]


# ── tokens for the agent sessions this host launches (the pack loop) ────────

def session_store_path() -> Path:
    return Path(host_path(os.getenv("AI_AUDIT_AGENT_SESSION_TOKENS", "").strip() or SESSION_STORE_PATH))


def _session_store() -> dict[str, str]:
    p = session_store_path()
    if not p.exists():
        return {}
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return {str(k): str(v) for k, v in (data.get("sessions") or {}).items() if v}


def session_token(agent: str, *, now: datetime | None = None) -> str:
    """A ``work`` token for the sessions this host launches as *agent*: the stored one while it stays live for a
    day more, else a fresh one (the old one revoked), kept 0600 in the session store. Raises ValueError for a
    bad agent id, OSError or yaml.YAMLError when a store can't be read or written."""
    from auditor.trailers import parse_agent

    aid = parse_agent(agent)
    if not aid:
        raise ValueError(f"not an agent id: {agent!r}")
    now = now or datetime.now(UTC)
    store = _session_store()
    old = store.get(aid, "")
    if old:
        try:
            grant = resolve(old, now=now + timedelta(days=1))
        except TokenRefused:
            grant = None
        if grant is not None and grant.agent == aid and grant.scope == "work":
            return old
        revoke(sha_prefix=digest(old), now=now)  # a no-op when it is already revoked or gone
    token = add(aid, "work", expires_days=SESSION_EXPIRES_DAYS, now=now,
                note="minted for the agent sessions this host launches (pack loop)")
    store[aid] = token
    p = session_store_path()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write_text(p, yaml.safe_dump({"sessions": store}, sort_keys=True), mode=0o600)
    return token
