"""The API's action log (#269): one line per write request, refused ones included, append-only.

A pack's ``status_history`` says what changed, never who asked or which request did it, and a refused
request (401, 409, 422) left no trace at all. The API middleware appends one line per non-GET request to
``reports/api_actions.jsonl``: when, the route template, its path ids, the caller (how it authenticated:
``token``, ``auth_code``, ``jwt``, ``open`` when no auth is configured, ``none`` when it didn't), the client's
address class (loopback, private or public, never the address), the status code, the duration and a request
id. The request id is returned as ``X-Request-Id`` and stamped on the pack history entry and validation
attempt the request wrote, so a status change traces back to its request.

A request made with a per-agent token also carries ``token_sha``, the first 12 hex of the token's sha256 (#512), so
a token's last use and the machine it is labelled for can be told apart from others of the same agent. A change to
the agent token store carries ``changes``: what was done to which token (its sha256 prefix, agent, scope, label).
A change made outside a request (the host CLI, the pack loop minting its session token) is a line of its own,
method ``CLI`` and caller ``cli`` or ``pack-loop``.

Never written: the token or any header, the request body (a patch, an issued token), the query string. The file is only ever
opened for append.
"""
from __future__ import annotations

import contextvars
import ipaddress
import json
import logging
import os
import threading
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LOG_NAME = "api_actions.jsonl"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# The current request's id and a holder the auth dependency fills in with how the caller authenticated.
# The holder is a dict, not a value: FastAPI runs sync dependencies in a copied context, so only a mutation
# of an object the middleware created reaches back to it.
_request: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar("api_action", default=None)
_write_lock = threading.Lock()


def new_request() -> tuple[str, contextvars.Token]:
    rid = uuid.uuid4().hex[:16]
    return rid, _request.set({"id": rid, "caller": ""})


def end_request(token: contextvars.Token) -> None:
    _request.reset(token)


def current() -> dict[str, str] | None:
    return _request.get()


def request_id() -> str:
    """The id of the write request being served, or "" outside one (CLI, nightly jobs)."""
    cur = _request.get()
    return cur["id"] if cur else ""


def set_caller(caller: str, *, agent: str = "", scope: str = "", token_sha: str = "") -> None:
    """How the request authenticated; for a per-agent token (#270) also the agent, its scope and its sha256
    prefix (#512, never the token)."""
    cur = _request.get()
    if cur is not None:
        cur.update(caller=caller, agent=agent, scope=scope, token_sha=token_sha)


def record_change(change: dict[str, Any], *, by: str = "cli") -> None:
    """A change to the agent token store (#512): onto the current request's line, or outside a request a line of
    its own whose caller is *by*. *change* holds a sha256 prefix and metadata, never a token."""
    cur = _request.get()
    if cur is not None:
        cur.setdefault("changes", []).append(change)  # type: ignore[arg-type]
        return
    row = entry(method="CLI", route="ai-audit agent-token", path_params={}, caller=by, client_host=None, status=0,
                ms=0, rid=uuid.uuid4().hex[:16], changes=[change])
    append({**row, "client": "local"})


def agent() -> str:
    """The agent the server resolved from the request's token (#270), or "": never the request's own claim."""
    cur = _request.get()
    return (cur or {}).get("agent", "")


def scope() -> str:
    cur = _request.get()
    return (cur or {}).get("scope", "")


def address_class(host: str | None) -> str:
    if not host:
        return "unknown"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "unknown"  # the test client's "testclient", a unix socket
    if ip.is_loopback:
        return "loopback"
    return "private" if ip.is_private else "public"


def log_path(output_dir: str | Path | None = None) -> Path:
    """``AI_AUDIT_ACTION_LOG`` (a file) wins; tests point it at a tmp file so no run writes the real log."""
    if override := os.getenv("AI_AUDIT_ACTION_LOG", "").strip():
        return Path(override)
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports") / LOG_NAME


def append(entry: dict[str, Any], output_dir: str | Path | None = None) -> None:
    """Append one line. A failure is logged, never raised: the request has already been served."""
    path = log_path(output_dir)
    line = json.dumps(entry, sort_keys=True, default=str) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock, path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        logger.exception("action log: could not append to %s", path)


def entry(*, method: str, route: str, path_params: dict[str, Any], caller: str, client_host: str | None,
          status: int, ms: float, rid: str, at: datetime | None = None, token_sha: str = "",
          changes: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = {
        "at": (at or datetime.now(UTC)).isoformat(timespec="seconds"),
        "id": rid,
        "method": method,
        "route": route,
        "ids": {k: str(v)[:200] for k, v in sorted(path_params.items())},
        "caller": caller or "none",
        "client": address_class(client_host),
        "status": int(status),
        "ms": round(ms),
    }
    if token_sha:
        out["token_sha"] = token_sha
    if changes:
        out["changes"] = changes
    return out


READ_TAIL_BYTES = 8 << 20  # the page reads the newest 8 MiB, so its cost doesn't grow with the log


def read(output_dir: str | Path | None = None, *, tail_bytes: int = READ_TAIL_BYTES) -> list[dict[str, Any]]:
    path = log_path(output_dir)
    try:
        with path.open("rb") as fh:
            size = fh.seek(0, 2)
            start = max(0, size - tail_bytes - 1)  # one byte early, to see whether the window opens a line
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return []
    if start > 0:
        # the window's first line is whole only when the byte before it ends a line; otherwise the seek cut it
        lead, raw = raw[:1], raw[1:]
        if lead != b"\n":
            raw = raw.split(b"\n", 1)[1] if b"\n" in raw else b""
    lines = raw.decode("utf-8", errors="replace").splitlines()
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def summary(output_dir: str | Path | None = None, *, days: int = 14, now: datetime | None = None) -> dict[str, Any]:
    """Writes and refusals (4xx) per route per day over the last *days*, for /ui/trust."""
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    since = now - timedelta(days=days)
    total: dict[str, int] = defaultdict(int)
    refused: dict[tuple[str, str], int] = defaultdict(int)
    by_caller: dict[str, int] = defaultdict(int)
    n = 0
    for row in read(output_dir):
        try:
            at = datetime.fromisoformat(str(row.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None:  # a legacy or hand-written row without an offset: rows are written in UTC
            at = at.replace(tzinfo=UTC)
        if at < since:
            continue
        n += 1
        route = f"{row.get('method')} {row.get('route')}"
        total[route] += 1
        by_caller[str(row.get("caller"))] += 1
        try:
            status = int(row.get("status") or 0)
        except (TypeError, ValueError):  # a hand-written status such as "403 Forbidden" isn't counted as a refusal
            status = 0
        if 400 <= status < 500:
            refused[(at.date().isoformat(), route)] += 1
    return {
        "days": days, "requests": n, "by_route": dict(sorted(total.items())), "by_caller": dict(sorted(by_caller.items())),
        "refused": [{"day": d, "route": r, "count": c} for (d, r), c in sorted(refused.items(), reverse=True)],
    }
