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

**Origin**. ``caller`` says how a request authenticated, not what sent it: the nightly revalidation, the
pack loop, the CLI and an agent on the shared token all read ``token``. Three more fields say where a request
came from. Each is a label the client chose, so nothing that gates, resolves or attributes work may read them
(``test_action_log::test_no_gate_reads_the_origin``): merge trust still takes the agent from the token alone.

- ``origin``: the ``X-Audit-Origin`` header, set by this repo's own clients (``ORIGINS``) and by the MCP server.
- ``session``: the ``X-Audit-Session`` header, one opaque id per agent session or job run.
- ``ua``: the product name at the start of ``User-Agent`` (``curl``, ``python-httpx``), never the whole header.

A value that isn't a short label (``LABEL_RE``) is dropped whole, never truncated or cleaned, so no other header
text can ride in on one.

**Detail.** A handler adds what it learned about its own request with :func:`note`: for ``validate_patch`` the
repo, the packs, the patch's size, file count and sha256 prefix, the base commit, the outcome and evidence, the
test counts and the time each phase took (:func:`phase`). Values are numbers, booleans, short labels and short
lists of them (``_fact``); anything else is dropped. A sha256 prefix says two requests carried the same patch
without saying what was in it.

**Refusals.** Every 4xx line carries ``detail.refusal``, a short reason label (``pack_held``, ``validate_busy``,
``invalid_request``) so refusals can be counted by why, not only by status. A handler sets it with :func:`refuse`
where it refuses; a request body the route's model rejects reads ``invalid_request`` with ``detail.invalid``, the
failing fields and error types (``body.patch:missing``; a dict field's keys read ``@key``); any other 4xx reads
``unlabelled``, so a refusal site still without a reason shows up in the counts instead of hiding. Never the
refusal's text: it can quote the request.

Never written: the token, any header but the three labels above, the request body (a patch, an issued token), the
query string. The file is only ever opened for append.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

LOG_NAME = "api_actions.jsonl"
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

ORIGIN_HEADER = "X-Audit-Origin"
SESSION_HEADER = "X-Audit-Session"
# What this repo's own clients send as their origin. Another client may send any label: it is a claim either way.
ORIGINS = ("cli", "pack-loop", "revalidate", "awaiting-evidence", "mcp", "merge-bot", "landing-queue")
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,79}\Z")
_UA_RE = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,39}")
DETAIL_KEYS_MAX = 40
DETAIL_LIST_MAX = 25

# The current request's id and a holder the auth dependency fills in with how the caller authenticated.
# The holder is a dict, not a value: FastAPI runs sync dependencies in a copied context, so only a mutation
# of an object the middleware created reaches back to it.
_request: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("api_action", default=None)
_write_lock = threading.Lock()


def new_request() -> tuple[str, contextvars.Token]:
    rid = uuid.uuid4().hex[:16]
    return rid, _request.set({"id": rid, "caller": ""})


def end_request(token: contextvars.Token) -> None:
    _request.reset(token)


def current() -> dict[str, Any] | None:
    return _request.get()


def request_id() -> str:
    """The id of the write request being served, or "" outside one (CLI, nightly jobs)."""
    cur = _request.get()
    return cur["id"] if cur else ""


def label(value: object) -> str:
    """*value* when it is a short label (``LABEL_RE``), else "": a header that is anything else is dropped whole."""
    text = value if isinstance(value, str) else ""
    return text if LABEL_RE.match(text) else ""


def user_agent(value: object) -> str:
    """The product name a ``User-Agent`` starts with (``curl/8.5.0`` → ``curl``), or ""."""
    m = _UA_RE.match(value) if isinstance(value, str) else None
    return m.group(0) if m else ""


def origin_headers(origin: str, session: str = "") -> dict[str, str]:
    """The headers one of this repo's clients sends so its requests can be told apart in the log."""
    out = {ORIGIN_HEADER: origin}
    if session := label(session):
        out[SESSION_HEADER] = session
    return out


def patch_sha(patch: str) -> str:
    """12 hex of a patch's sha256: the same patch sent twice reads the same, and nothing of it is kept."""
    return hashlib.sha256(patch.encode("utf-8", errors="surrogatepass")).hexdigest()[:12]


def _fact(value: object) -> object:
    """*value* as the log keeps it, or None to drop it: a number, a boolean, a short label, or a short list of
    labels. Free text (an error message, a path with spaces, a note) is never kept: it could quote the request."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return round(value, 1) if isinstance(value, float) else value
    if isinstance(value, str):
        return label(value) or None
    if isinstance(value, list | tuple | set | frozenset):
        items = [v for v in (label(x) for x in sorted(value, key=str)) if v]
        return items[:DETAIL_LIST_MAX] or None
    return None


def note(**facts: object) -> None:
    """Add facts about the request being served to its line's ``detail``. Outside a request, or with a value the
    log doesn't keep (``_fact``), nothing happens: a handler never has to check, and this never raises."""
    cur = _request.get()
    if cur is None:
        return
    detail: dict[str, object] = cur.setdefault("detail", {})
    for key, value in facts.items():
        kept = _fact(value)
        if kept is not None and label(key) and (key in detail or len(detail) < DETAIL_KEYS_MAX):
            detail[key] = kept


UNLABELLED = "unlabelled"


def refuse(reason: str) -> None:
    """Name why the request being served is refused (a short label). The first reason set stands: the most
    specific site sets it, and an outer handler's or the fallback's never overwrites it."""
    cur = _request.get()
    if cur is not None and label(reason) and "refusal" not in cur.get("detail", {}):
        note(refusal=reason)


LOC_SOURCES = frozenset({"body", "query", "path", "header", "cookie"})


def invalid_fields(errors: object, fields: frozenset[str] | set[str] = frozenset()) -> list[str]:
    """``<loc>:<type>`` for each of a validation error's entries (``body.patch:missing``): field names and error
    types only, never the input or the message. A ``loc`` part is kept only when it is a request source, a list
    index or one of ``fields`` (the route's declared field names); any other part is a key the caller chose
    (a dict field's keys) and reads ``@key``."""
    out = []
    for e in errors if isinstance(errors, list | tuple) else ():
        if isinstance(e, dict):
            parts = [str(p) if isinstance(p, int) or p in LOC_SOURCES or p in fields else "@key"
                     for p in e.get("loc", ())]
            if lab := label(f"{'.'.join(parts)}:{e.get('type', '')}"):
                out.append(lab)
    return out


def close_refusal(cur: dict[str, Any], status: int) -> None:
    """Called once per line: a 4xx that no handler named reads ``unlabelled``."""
    if 400 <= status < 500 and "refusal" not in cur.get("detail", {}):
        cur.setdefault("detail", {})["refusal"] = UNLABELLED


@contextlib.contextmanager
def phase(name: str) -> Iterator[None]:
    """Time a step of the request into ``detail["ms_<name>"]``, added up when the step runs more than once and
    recorded when it raises too, so a slow request says where its time went."""
    started = time.perf_counter()
    try:
        yield
    finally:
        cur = _request.get()
        if cur is not None and label(name):
            detail: dict[str, object] = cur.setdefault("detail", {})
            key = f"ms_{name}"
            if key in detail or len(detail) < DETAIL_KEYS_MAX:
                before = detail.get(key)
                # kept to the microsecond: rounding the running total to whole ms drops every sub-ms step
                detail[key] = round((before if isinstance(before, int | float) else 0)
                                    + (time.perf_counter() - started) * 1000, 3)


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
        cur.setdefault("changes", []).append(change)
        return
    row = entry(method="CLI", route="ai-audit agent-token", path_params={}, caller=by, client_host=None, status=0,
                ms=0, rid=uuid.uuid4().hex[:16], changes=[change])
    append({**row, "client": "local"})


def caller() -> str:
    """How this request authenticated (``token``, ``auth_code``, ``jwt``, ``agent:<id>``, ``job:host:jobs``, ``open``),
    or ""."""
    cur = _request.get()
    return str((cur or {}).get("caller") or "")


def agent() -> str:
    """The agent the server resolved from the request's token (#270), or "": never the request's own claim."""
    cur = _request.get()
    return (cur or {}).get("agent", "")


def token_sha() -> str:
    """The sha256 prefix of the agent token this request came with, or "" (no agent's token)."""
    cur = _request.get()
    return (cur or {}).get("token_sha", "")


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
    try:
        line = json.dumps(entry, sort_keys=True, default=str) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with _write_lock, path.open("a", encoding="utf-8") as fh:
            fh.write(line)
    except (OSError, TypeError, ValueError):  # the last two: an entry json can't write
        logger.exception("action log: could not append to %s", path)


def entry(*, method: str, route: str, path_params: dict[str, Any], caller: str, client_host: str | None,
          status: int, ms: float, rid: str, at: datetime | None = None, token_sha: str = "",
          changes: list[dict[str, Any]] | None = None, origin: object = "", session: object = "",
          ua: object = "", detail: dict[str, Any] | None = None) -> dict[str, Any]:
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
    for key, value in (("origin", label(origin)), ("session", label(session)), ("ua", user_agent(ua))):
        if value:
            out[key] = value
    # Feedback notes its category before the pack check and record's ValueError. The line is written here,
    # after the status is known, so a refused feedback request keeps the outcome and not that raw category.
    if detail and not (route == "/audit/packs/{pack_id}/feedback" and 400 <= int(status) < 500 and "category" in detail):
        out["detail"] = dict(sorted(detail.items()))
    elif detail:
        kept = {k: v for k, v in detail.items() if k != "category"}
        if kept:
            out["detail"] = dict(sorted(kept.items()))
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
    by_origin: dict[str, int] = defaultdict(int)
    n = 0
    for row in read(output_dir):
        try:
            at = datetime.fromisoformat(str(row.get("at")))
        except ValueError:
            continue
        if at.tzinfo is None:  # a legacy or hand-written row without an offset: rows are written in UTC
            at = at.replace(tzinfo=UTC)
        at = at.astimezone(UTC)
        if at < since:
            continue
        n += 1
        route = f"{row.get('method')} {row.get('route')}"
        total[route] += 1
        by_caller[str(row.get("caller"))] += 1
        by_origin[str(row.get("origin") or "unlabelled")] += 1
        try:
            status = int(row.get("status") or 0)
        except (TypeError, ValueError):  # a hand-written status such as "403 Forbidden" isn't counted as a refusal
            status = 0
        if 400 <= status < 500:
            refused[(at.date().isoformat(), route)] += 1
    return {
        "days": days, "requests": n, "by_route": dict(sorted(total.items())), "by_caller": dict(sorted(by_caller.items())),
        "by_origin": dict(sorted(by_origin.items())),
        "refused": [{"day": d, "route": r, "count": c} for (d, r), c in sorted(refused.items(), reverse=True)],
    }
