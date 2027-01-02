"""Post documents to agent-composer's rag-ingest, speaking its current protocol.

rag-ingest (``POST /ingest``) expects:
- body ``{"docs": [...], "source": str, "tags": [str]}``. Each doc keeps only ``id``/``doc_id``,
  ``title``, ``url``, ``path`` and ``source`` besides its text, so anything else worth filtering on
  goes into ``tags`` (``kind:wiki``, ``repo:argus-cortex``).
- headers ``X-Timestamp``, ``X-Nonce`` (single use, replay-protected) and ``X-Signature`` =
  HMAC-SHA256 keyed by sha256(INGEST_SHARED_SECRET) over ``ts.nonce.sha256hex(body)``.

Each request names its ``collection`` (``AI_AUDIT_RAG_COLLECTION``, default ``audit_docs``).
rag-ingest accepts its own ``QDRANT_COLLECTION`` (now ``audit_docs`` by default) or one listed in
``INGEST_ALLOWED_COLLECTIONS``, and refuses anything else with 400. ``project_docs`` is deprecated.

Reading goes through rag-chat's ``POST /search`` (``search`` below). That way the embedding
model that wrote the vectors is also the one that embeds the query, and only rag-chat has to
know it.

Before this module, the pack and night-conductor ingests sent ``{"collection", "documents"}``
without a nonce, and every ingest failed with HTTP 422.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auditor import http_credential

logger = logging.getLogger(__name__)

BATCH_SIZE = 50
SOURCE = "ai-code-auditor"


def ingest_url() -> str:
    return os.getenv("AI_AUDIT_RAG_INGEST_URL") or os.getenv("RAG_INGEST_URL") or "http://127.0.0.1:9050/ingest"


def sign(secret: str, ts: str, nonce: str, body: bytes) -> str:
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    msg = ts.encode("ascii") + b"." + nonce.encode("ascii") + b"." + hashlib.sha256(body).hexdigest().encode("ascii")
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def profile_block(url: str | None = None) -> str:
    """Why a send or delete must not happen in the active audit profile, or "" (also "" without a profile).

    A profile sends only to its own collection at its own ingest URL (``profile.yaml`` ``rag``), never the suite's
    (``auditor/profile.py``); activation set both variables, and each is checked against the profile's own value
    (``AI_AUDIT_RAG_INGEST_URL`` against the profile's ``ingest_url_env``), so a suite value set since is refused.
    An explicit *url* must be that one."""
    from auditor.profile import active

    p = active()
    if p is None:
        return ""
    if not p.rag_enabled:
        return f"audit profile {p.name!r} has no RAG target of its own (profile.yaml rag): nothing is sent"
    want = (os.getenv(p.rag_ingest_url_env) or "").strip() if p.rag_ingest_url_env else ""
    if not want:
        return f"audit profile {p.name!r}: {p.rag_ingest_url_env} (its RAG ingest URL) is unset"
    own = (os.getenv("AI_AUDIT_RAG_INGEST_URL") or "").strip()
    if own.rstrip("/") != want.rstrip("/"):
        return f"audit profile {p.name!r}: the RAG ingest URL is not the profile's own ({p.rag_ingest_url_env})"
    if os.getenv("AI_AUDIT_RAG_COLLECTION") != p.rag_collection:
        return f"audit profile {p.name!r}: the RAG collection is not the profile's own"
    if url and url.rstrip("/") not in {own.rstrip("/"), delete_url().rstrip("/")}:
        return f"audit profile {p.name!r}: {url} is not the profile's RAG ingest URL"
    return ""


def post_documents(docs: list[dict[str, Any]], *, tags: list[str] | None = None, source: str = SOURCE,
                   batch_size: int = BATCH_SIZE, session: Any = None, url: str | None = None,
                   on_sent: Callable[[list[dict[str, Any]]], None] | None = None) -> dict[str, Any]:
    """Send docs in batches. Returns {ingested, count, ...}; never raises on HTTP trouble.

    ``on_sent(batch)`` runs after each batch rag-ingest accepted, so a caller can record those
    docs even when a later batch fails (they are in the collection either way)."""
    if not docs:
        return {"ingested": False, "skipped": True, "count": 0}
    blocked = profile_block(url)
    if blocked:
        return {"ingested": False, "skipped": True, "count": 0, "error": blocked}
    secret = os.getenv("INGEST_SHARED_SECRET", "")
    if not secret:
        return {"ingested": False, "skipped": True, "count": 0,
                "error": "INGEST_SHARED_SECRET is not set; rag-ingest rejects unsigned requests"}
    if session is None:
        import requests as session  # module with the same .post as a Session

    collection = os.getenv("AI_AUDIT_RAG_COLLECTION", "audit_docs")
    result: dict[str, Any] = {"ingested": True, "skipped": False, "count": 0}
    for start in range(0, len(docs), batch_size):
        batch = docs[start:start + batch_size]
        body = json.dumps({"docs": batch, "source": source, "tags": list(tags or []),
                           "collection": collection}).encode("utf-8")
        ts, nonce = str(int(time.time())), uuid.uuid4().hex
        headers = {"Content-Type": "application/json", "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": sign(secret, ts, nonce, body)}
        try:
            resp = session.post(url or ingest_url(), data=body, headers=headers, timeout=120)
        except Exception as exc:  # network trouble is reported, not raised
            logger.warning("RAG ingest failed: %s", exc, exc_info=True)
            return {**result, "ingested": False, "error": str(exc)[:300]}
        if not 200 <= resp.status_code < 300:
            logger.warning("RAG ingest HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
            return {**result, "ingested": False, "status_code": resp.status_code,
                    "error": (resp.text or "")[:300]}
        result["count"] += len(batch)
        result["status_code"] = resp.status_code
        if on_sent is not None:
            on_sent(batch)
    return result


def chat_url() -> str:
    """rag-chat's base URL: ``RAG_CHAT_URL``, else the rag-ingest host on port 9150, else localhost."""
    explicit = os.getenv("RAG_CHAT_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    from urllib.parse import urlsplit

    ingest = os.getenv("AI_AUDIT_RAG_INGEST_URL") or os.getenv("RAG_INGEST_URL") or ""
    host = urlsplit(ingest).hostname if ingest else None
    if host and ":" in host:  # .hostname drops an IPv6 literal's brackets; a URL needs them
        host = f"[{host}]"
    return f"http://{host or '127.0.0.1'}:9150"


class SearchFailed(RuntimeError):
    """rag-chat gave no answer. The message, for the log and the CLI, can name its address and quote its reply;
    ``public`` is what an API reply says."""

    def __init__(self, message: str, *, public: str) -> None:
        super().__init__(message)
        self.public = public


def search(query: str, *, repo: str | None = None, kind: str | None = None, tags: list[str] | None = None,
           top_k: int = 5, session: Any = None, url: str | None = None, timeout: float = 60) -> dict[str, Any]:
    """Search the audit collection through rag-chat's ``POST /search``.

    Returns rag-chat's ``{collection, tags, hits: [{score, title, url, doc_id, tags, text, ...}]}``.
    Raises ``ValueError`` for an empty query and :class:`SearchFailed` (with rag-chat's detail) when
    rag-chat can't be reached or answers with an error.
    """
    query = (query or "").strip()
    if not query:
        raise ValueError("empty query")
    from auditor.profile import refuse

    refuse("RAG search (rag-chat searches the suite's collection)")
    if session is None:
        import requests as session  # module with the same .post as a Session

    key = os.getenv("RAG_CHAT_API_KEY", "").strip()
    body: dict[str, Any] = {"query": query, "top_k": max(1, min(int(top_k), 20)), "tags": list(tags or [])}
    if repo:
        body["repo"] = repo
    if kind:
        body["kind"] = kind
    target = url or f"{chat_url()}/search"
    try:
        headers = http_credential.with_bearer(target, key, {"Content-Type": "application/json"},
                                              what="RAG_CHAT_API_KEY")
    except http_credential.CredentialRefused as exc:
        raise SearchFailed(f"rag-chat not asked: {exc}", public="rag-chat was not asked: its URL is not one the API key "
                           "may be sent to; see the audit-api log") from exc
    try:
        resp = session.post(target, data=json.dumps(body), headers=headers, timeout=timeout)
    except Exception as exc:
        raise SearchFailed(f"rag-chat unreachable at {target}: {exc}",
                           public="rag-chat is unreachable; see the audit-api log") from exc
    if resp.status_code == 404:
        raise SearchFailed(f"{target} returned 404: this rag-chat predates POST /search (agent-composer#25)",
                           public="rag-chat returned 404: it predates POST /search (agent-composer#25)")
    if resp.status_code == 401:
        raise SearchFailed("rag-chat requires an API key: set RAG_CHAT_API_KEY",
                           public="rag-chat requires an API key: set RAG_CHAT_API_KEY")
    if not 200 <= resp.status_code < 300:
        try:
            detail = resp.json().get("detail")
        except (ValueError, AttributeError):  # not JSON, or not an object
            detail = (resp.text or "")[:300]
        raise SearchFailed(f"rag-chat search HTTP {resp.status_code}: {detail}",
                           public=f"rag-chat answered the search with HTTP {resp.status_code}; see the audit-api log")
    try:
        return resp.json()
    except ValueError as exc:  # a proxy or misrouted RAG_CHAT_URL answering 2xx with HTML
        raise SearchFailed(
            f"rag-chat search returned non-JSON from {target}: {(resp.text or '')[:300]}",
            public="rag-chat search returned non-JSON: check RAG_CHAT_URL",
        ) from exc


# A hit's fields that quote the scanned repo: wiki prose and pack text cite its code and its findings (#311).
UNTRUSTED_HIT_FIELDS = ("title", "text", "path")


def _hit_field_text(value: Any) -> str:
    """A hit field's value as text to wrap: a str as is, anything else as JSON."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def untrusted_hits(res: dict[str, Any]) -> dict[str, Any]:
    """*res* (a :func:`search` answer) as an agent may read it: each hit's repo-quoting fields in an untrusted-data
    block it can't close, and the answer saying once what the blocks are. Every surface that shows hits to an agent
    (``GET /audit/search``, so MCP ``search``; ``ai-audit search --json``) goes through this."""
    from auditor import untrusted

    hits = []
    for h in res.get("hits") or []:
        if isinstance(h, dict):
            # every repo-quoting field is wrapped whatever its type: a list, dict or number is
            # serialized to text first, never passed through raw (pack-ai-code-auditor-a9ffaea3b0)
            hits.append({**h, **{k: untrusted.block(_hit_field_text(h[k])) for k in UNTRUSTED_HIT_FIELDS
                                 if h.get(k) is not None and h[k] != ""}})
        elif isinstance(h, str) and h:
            hits.append({"text": untrusted.block(h)})
        # other non-dicts are dropped: they cannot be wrapped field-by-field, and passing them
        # through would show repo-quoted text to an agent outside an untrusted-data block
    return {**res, "note": untrusted.NOTE, "hits": hits}


# ── Retiring docs ────────────────────────────────────────────────────────────
#
# rag-ingest replaces a doc's chunks when the same id is re-sent, and ``POST /delete``
# removes ids a sender no longer has. To know which ids are gone, each sender records what
# it last sent per scope ("wiki:<repo>", "packs") in ``<output_dir>/rag_ingested.json``.
# A failed delete leaves the ids recorded, so the next run retries them.

DELETE_BATCH = 500
LEDGER_FILE = "rag_ingested.json"


def delete_url() -> str:
    url = ingest_url().rstrip("/")
    return (url[: -len("/ingest")] if url.endswith("/ingest") else url) + "/delete"


def delete_documents(doc_ids: list[str], *, source: str = SOURCE, session: Any = None,
                     url: str | None = None) -> dict[str, Any]:
    """Remove docs by id (only points this ``source`` wrote). Returns {deleted, count, ...}; never raises."""
    ids = list(dict.fromkeys(i for i in doc_ids if i))
    if not ids:
        return {"deleted": True, "count": 0, "points": 0}
    blocked = profile_block(url)
    if blocked:
        return {"deleted": False, "count": 0, "error": blocked}
    secret = os.getenv("INGEST_SHARED_SECRET", "")
    if not secret:
        return {"deleted": False, "count": 0, "error": "INGEST_SHARED_SECRET is not set"}
    if session is None:
        import requests as session  # module with the same .post as a Session

    result: dict[str, Any] = {"deleted": True, "count": 0, "points": 0}
    for start in range(0, len(ids), DELETE_BATCH):
        batch = ids[start:start + DELETE_BATCH]
        body = json.dumps({"doc_ids": batch, "source": source,
                           "collection": os.getenv("AI_AUDIT_RAG_COLLECTION", "audit_docs")}).encode("utf-8")
        ts, nonce = str(int(time.time())), uuid.uuid4().hex
        headers = {"Content-Type": "application/json", "X-Timestamp": ts, "X-Nonce": nonce,
                   "X-Signature": sign(secret, ts, nonce, body)}
        try:
            resp = session.post(url or delete_url(), data=body, headers=headers, timeout=120)
        except Exception as exc:  # a transport failure is the result's error, not raised
            logger.warning("RAG delete failed: %s", exc, exc_info=True)
            return {**result, "deleted": False, "error": str(exc)[:300]}
        if not 200 <= resp.status_code < 300:
            hint = " (rag-ingest predates POST /delete, agent-composer#26)" if resp.status_code == 404 else ""
            logger.warning("RAG delete HTTP %s: %s", resp.status_code, (resp.text or "")[:300])
            return {**result, "deleted": False, "status_code": resp.status_code,
                    "error": (resp.text or "")[:300] + hint}
        result["count"] += len(batch)
        try:
            result["points"] += int(resp.json().get("deleted") or 0)
        except Exception:  # noqa: BLE001, S110 — the delete succeeded (2xx); only its point count is unknown
            pass
    return result


def _ledger_path(output_dir: str | os.PathLike | None) -> Path:
    if output_dir is None and os.getenv("AI_AUDIT_RAG_LEDGER"):
        return Path(os.environ["AI_AUDIT_RAG_LEDGER"])
    if output_dir is None:
        from auditor.config import load_ecosystem_config

        output_dir = load_ecosystem_config().output_dir
    return Path(output_dir) / LEDGER_FILE


def _read_ledger(path: Path) -> dict[str, Any]:
    """The ledger's contents. A read error raises (so a transient failure never leads to an
    overwrite that wipes every other scope); a corrupt or non-object file is moved aside to
    ``<name>.corrupt-<ts>`` before starting over, so its ids can still be recovered by hand."""
    if not path.is_file():
        return {}
    raw = path.read_bytes()  # an I/O error still raises; undecodable bytes are corruption
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:  # includes UnicodeDecodeError
        data = None
    if isinstance(data, dict):
        return data
    aside = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
    os.replace(path, aside)
    logger.warning("RAG ledger %s was not a JSON object; moved it to %s and started a new one", path, aside)
    return {}


def update_ledger(output_dir: str | os.PathLike | None, scope: str, *, add: set[str] | frozenset = frozenset(),
                  remove: set[str] | frozenset = frozenset()) -> set[str]:
    """Atomically add/remove ids for ``scope``; returns the ids recorded before the change."""
    import fcntl

    path = _ledger_path(output_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = _read_ledger(path)
        before = set(data.get(scope) or [])
        after = (before - set(remove)) | set(add)
        if after != before:
            data[scope] = sorted(after)
            tmp = path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(data, indent=1, sort_keys=True))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
    return before


def record_sent(output_dir: str | os.PathLike | None, scope: str, batch: list[dict[str, Any]]) -> None:
    """Add the ids of a batch rag-ingest accepted to the scope's record."""
    update_ledger(output_dir, scope, add={d["id"] for d in batch if d.get("id")})


def recorded_ids(output_dir: str | os.PathLike | None, scope: str) -> set[str]:
    return update_ledger(output_dir, scope)


def retire(output_dir: str | os.PathLike | None, scope: str, doc_ids: set[str], **kw: Any) -> dict[str, Any]:
    """Delete ``doc_ids`` from the collection and, on success, from the scope's record."""
    if not doc_ids:
        return {"deleted": True, "count": 0, "points": 0}
    r = delete_documents(sorted(doc_ids), **kw)
    if r.get("deleted"):
        update_ledger(output_dir, scope, remove=doc_ids)
    return r


def sync_documents(output_dir: str | os.PathLike | None, scope: str, docs: list[dict[str, Any]], *,
                   tags: list[str], considered: Any = None, **kw: Any) -> dict[str, Any]:
    """Send ``docs`` for ``scope``, then retire the scope's earlier ids that this send replaced.

    ``considered(id) -> bool`` limits retirement to the part of the scope being refreshed
    (e.g. the pages a wiki refresh rebuilt); by default the whole scope is. Nothing is retired
    unless the whole send succeeded, but every batch that landed is recorded as it lands, so a
    later failure can't leave docs in the collection that the record doesn't know about."""
    before = recorded_ids(output_dir, scope)
    r = post_documents(docs, tags=tags, on_sent=lambda batch: record_sent(output_dir, scope, batch), **kw)
    if not r.get("ingested"):
        return r
    new = {d["id"] for d in docs if d.get("id")}
    gone = {i for i in before - new if considered is None or considered(i)}
    d = retire(output_dir, scope, gone)
    r["retired"] = d.get("count", 0)
    if not d.get("deleted"):
        r["retire_error"] = d.get("error")
    return r
