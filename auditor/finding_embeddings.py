"""Finding-pack embeddings in the audit DB with pgvector (#333, #335).

A finding pack's meaning, stored next to the facts it is filtered by, so one SQL query can ask
"resolved packs in repo X, detected before T, within cosine distance d of this one":

    finding_embeddings(pack_id, profile, repo, file_path, kind, finding_class, title, status, severity,
                       detected_at, resolved_at, embedder, text_sha, embedding vector(768), updated_at)

On TimescaleDB it is a hypertable on ``detected_at`` (30-day chunks), so the time filter prunes chunks
before any distance is computed. On plain Postgres with pgvector it is an ordinary table. Exact scan;
an HNSW index is worth it only at far more rows than the thousands of packs here.

* **Evidence, not a verdict.** :func:`similar` returns candidates with their distance. Nothing here
  changes a pack status, ``recurrence_rate``, dedupe or an autonomy level: that waits on the precision
  gate (#336), and #337 wires the candidates in.
* **Postgres only.** On SQLite, or on a Postgres without the ``vector`` extension, the table doesn't
  exist and every entry point reports ``available: False``. There is no second similarity path.
* **What is embedded** (:func:`finding_text`): the title, the finding type and class, and the
  description with paths and line numbers stripped. A brief carries paths and line numbers, which
  would pull matches back toward the same file: the case the current matcher already covers.
* **The embedder** is local Ollama (``nomic-embed-text``, 768 dims) under an argus-iris GPU lease
  (:data:`auditor.gpu_lease.KIND_EMBED`); never a cloud call. It fails open: a refused lease or a
  down node leaves the packs unembedded, and the next backfill picks them up. It never blocks a scan.
* **Embedder identity per row** (``provider/model/dim``, then ``/<prefix>`` when the embedder has a task prefix). A query compares only rows written by the
  same embedder, and a ``local-hash`` row (the default in tests and CI, centred hash bytes, no meaning) is
  never used for matching.
* **Profiles.** Rows carry the profile's name and are never read across profiles (a profile also has
  its own DB, :func:`auditor.profile.check_db_bound`).

Entry points: ``ai-audit embeddings init|status|backfill|similar``, ``GET /audit/packs/{id}/similar``
and the pack page's "Similar past findings" card.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

logger = logging.getLogger(__name__)

TABLE = "finding_embeddings"
DIM = 768  # the column's dimension: an embedder with another one is refused, not truncated
CHUNK_INTERVAL = "30 days"
DEFAULT_MAX_DISTANCE = 0.35  # cosine distance display default for similar-pack suggestions (never a verdict)
DEFAULT_K = 10
SUMMARY_CHARS = 600
BATCH = 32
ENABLE_ENV = "AI_AUDIT_FINDING_EMBEDDINGS"


# --- what is embedded -------------------------------------------------------------------------------------------

_PATH = re.compile(r"(?:[\w.@~-]+/)+[\w.@-]+")
_FILE = re.compile(r"\b[\w-]+\.(?:py|pyi|ts|tsx|js|jsx|mjs|go|rs|sh|ya?ml|json|toml|md|sql|html|css)\b")
_LINES = re.compile(r"\b(?:lines?|L)\s*\d+(?:\s*[-–]\s*\d+)?\b|:\d+(?::\d+)?\b", re.IGNORECASE)
_SPACE = re.compile(r"\s+")


def normalise(raw: str) -> str:
    """Prose without paths, file names or line numbers: the things that change when code moves."""
    s = _LINES.sub(" ", _PATH.sub(" ", _FILE.sub(" ", str(raw or ""))))
    s = s.replace("``", " ").replace("` `", " ")
    return _SPACE.sub(" ", s).strip()


def _clip(s: str, cap: int) -> str:
    if len(s) <= cap:
        return s
    cut = s[:cap]
    return cut[: cut.rfind(" ")] if " " in cut else cut


def finding_text(pack: dict[str, Any]) -> str:
    """The text embedded for a pack dict (YAML-backed, ``load_pack``): title, type and class, short summary."""
    narrative = pack.get("narrative") or {}
    cls = ((pack.get("governance") or {}).get("finding_class") or {}).get("id") or ""
    head = " · ".join(x for x in (str(narrative.get("finding_type") or ""), str(cls)) if x)
    parts = [normalise(narrative.get("title") or ""), head, _clip(normalise(narrative.get("description") or ""),
                                                                    SUMMARY_CHARS)]
    return "\n".join(p for p in parts if p)


def text_sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


def is_finding_entry(entry: dict[str, Any]) -> bool:
    """A finding pack: one whose title describes an issue, as the recurrence matcher defines it."""
    from auditor.agent_pack import _NO_TITLE_MATCH_KINDS

    return entry.get("layer") != "world_model" and str(entry.get("kind") or "") not in _NO_TITLE_MATCH_KINDS


# --- the embedder -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Embedder:
    provider: str  # "ollama" | "local-hash"
    model: str
    dim: int
    endpoint: str = ""
    prefix: str = ""  # nomic-embed-text's task prefix; "clustering: " for symmetric finding-to-finding similarity

    @property
    def identity(self) -> str:
        """``provider/model/dim``, plus the task prefix when there is one: the prefix changes the vector space
        (asymmetric vs symmetric similarity), so rows written under another prefix are never compared."""
        base = f"{self.provider}/{self.model}/{self.dim}"
        return f"{base}/{self.prefix.strip()}" if self.prefix.strip() else base

    @property
    def matchable(self) -> bool:
        """Whether rows written by this embedder may be compared at all: hash bytes carry no meaning."""
        return self.provider != "local-hash"


def load_embedder(path: str | Path | None = None) -> Embedder:
    """The finding embedder: ``findings:`` in ``config/embedder.yaml``, overridden by ``AI_AUDIT_FINDING_EMBEDDER*``.

    The default is ``local-hash`` (tests, CI); the local ``.env`` selects ``ollama`` and its endpoint."""
    from auditor.profile import config_path

    target = Path(path) if path else config_path("embedder.yaml")
    raw = (yaml.safe_load(target.read_text(encoding="utf-8")) or {}) if target.exists() else {}
    section = raw.get("findings") or {}
    provider = str(os.getenv("AI_AUDIT_FINDING_EMBEDDER", section.get("provider", "local-hash"))).lower()
    sel = (raw.get("providers") or {}).get(provider) or {}
    if provider == "local-hash":
        return Embedder("local-hash", "local-hash", DIM)
    if provider != "ollama":
        raise ValueError(f"finding embedder {provider!r} is not supported: use ollama (local) or local-hash")
    return Embedder(
        provider="ollama",
        model=str(os.getenv("AI_AUDIT_FINDING_EMBEDDER_MODEL", sel.get("model", "nomic-embed-text"))),
        dim=int(os.getenv("AI_AUDIT_FINDING_EMBEDDER_DIM", str(sel.get("dim", DIM)))),
        endpoint=str(os.getenv("AI_AUDIT_FINDING_EMBEDDER_ENDPOINT", sel.get("endpoint", ""))),
        prefix=str(sel.get("prefix", section.get("prefix", "clustering: "))),
    )


def _hash_vector(s: str, dim: int) -> list[float]:
    """Unit vector from the text. Bytes are centred on 0 and there is one per dimension.

    An all-positive sha256 digest repeated every 32 dims sits in the positive orthant, so unrelated
    texts have cosine similarity ~0.75 and any threshold treats them as near-duplicates. ``shake_256``
    fills ``dim`` without repetition; ``b / 127.5 - 1`` centres each component so unrelated texts are
    near-orthogonal.
    """
    raw = hashlib.shake_256(s.encode("utf-8")).digest(dim)
    vec = [b / 127.5 - 1.0 for b in raw]
    norm = sum(v * v for v in vec) ** 0.5 or 1.0
    return [v / norm for v in vec]


class EmbedderUnavailable(RuntimeError):
    """No embedding this time (lease refused, node down, bad reply): skip, the next backfill retries."""


@contextmanager
def embedding_session(emb: Embedder, *, caller: str) -> Iterator[Callable[[Sequence[str]], list[list[float]]]]:
    """Yield ``embed(texts) -> vectors``, holding one GPU lease for the whole session when the provider is Ollama.

    Raises :class:`EmbedderUnavailable` on entry or from ``embed`` when no vector can be had: fail open."""
    if emb.dim != DIM:
        raise ValueError(f"embedder {emb.identity} has {emb.dim} dims; {TABLE}.embedding is vector({DIM})")
    if emb.provider == "local-hash":
        yield lambda texts: [_hash_vector(t, emb.dim) for t in texts]
        return
    if not emb.endpoint:
        raise EmbedderUnavailable("no endpoint for the ollama finding embedder (AI_AUDIT_FINDING_EMBEDDER_ENDPOINT)")

    from auditor import gpu_lease

    lease = None
    try:
        lease = gpu_lease.ollama_lease(emb.model, kind=gpu_lease.KIND_EMBED, caller=caller, endpoint=emb.endpoint)
        grant = lease.__enter__()
    except gpu_lease.GpuLeaseUnavailable as exc:
        raise EmbedderUnavailable(exc.detail) from exc
    except Exception as exc:  # a transport error taking the lease still fails open, never the run
        logger.warning("no %s lease for %s: %s", gpu_lease.KIND_EMBED, emb.identity, exc, exc_info=True)
        try:
            if lease is not None:
                lease.__exit__(type(exc), exc, exc.__traceback__)  # never hold a half-entered lease
        except Exception as leave_exc:  # the acquisition failure is the one worth reporting
            logger.warning("releasing a half-entered %s lease raised: %s", gpu_lease.KIND_EMBED, leave_exc,
                           exc_info=True)
        raise EmbedderUnavailable(f"no {gpu_lease.KIND_EMBED} lease for {emb.identity}: "
                                  f"{type(exc).__name__}: {exc}") from exc

    def embed(texts: Sequence[str]) -> list[list[float]]:
        try:
            resp = requests.post(grant.endpoint, json={"model": emb.model, "input": [emb.prefix + t for t in texts]},
                                 timeout=120)
            resp.raise_for_status()
            vecs = resp.json().get("embeddings") or []
        except (requests.RequestException, ValueError) as exc:
            raise EmbedderUnavailable(f"{emb.identity} at {grant.endpoint}: {exc}") from exc
        if len(vecs) != len(texts) or any(len(v) != emb.dim for v in vecs):
            raise EmbedderUnavailable(f"{emb.identity} returned {len(vecs)} vectors of "
                                      f"{sorted({len(v) for v in vecs})} dims for {len(texts)} texts")
        return vecs

    exc_info: tuple = (None, None, None)
    try:
        yield embed
    except BaseException as exc:
        exc_info = (type(exc), exc, exc.__traceback__)
        raise
    finally:
        lease.__exit__(*exc_info)


# --- schema -----------------------------------------------------------------------------------------------------

def _engine() -> Engine:
    from auditor.db import engine

    return engine


def _profile() -> str:
    from auditor.profile import name

    return name()


def extension_available(conn: Connection, ext: str) -> bool:
    return bool(conn.execute(text("SELECT 1 FROM pg_available_extensions WHERE name = :n"), {"n": ext}).scalar())


def _timescale_loadable(conn: Connection) -> bool:
    if not extension_available(conn, "timescaledb"):
        return False
    # a role without pg_read_all_settings may not read this setting: a savepoint keeps the refusal from
    # aborting the caller's transaction, and an unreadable setting means "not loadable", not an error
    try:
        with conn.begin_nested():
            preload = str(conn.execute(text("SHOW shared_preload_libraries")).scalar() or "")
    except DBAPIError as exc:
        logger.info("finding embeddings: cannot read shared_preload_libraries, skipping timescaledb: %s", exc)
        return False
    return "timescaledb" in preload


def _create_extension(conn: Connection, ext: str) -> bool:
    """``CREATE EXTENSION IF NOT EXISTS ext``; False when this role may not (pgvector and timescaledb aren't trusted
    extensions). A savepoint keeps the refusal from aborting the caller's transaction (the Alembic migration's)."""
    try:
        with conn.begin_nested():
            conn.execute(text(f"CREATE EXTENSION IF NOT EXISTS {ext}"))
    except DBAPIError as exc:
        logger.info("finding embeddings: cannot create the %s extension: %s", ext, exc)
        return False
    return True


def ensure_schema(conn: Connection) -> dict[str, Any]:
    """Create the extension, table and indexes if they can be; idempotent. Shared by the Alembic migration and
    ``ai-audit embeddings init`` (for a Postgres that gains pgvector after the migration ran without it).

    Returns what it found and did; never raises because the extension is missing.

    The table/index/hypertable DDL runs inside one savepoint, so a later step failing (``create_hypertable`` on a
    table with incompatible data, say) rolls the whole setup back instead of leaving a half-configured schema
    behind."""
    if conn.dialect.name != "postgresql":
        return {"available": False, "reason": f"{conn.dialect.name}: finding embeddings need Postgres"}
    if not extension_available(conn, "vector"):
        return {"available": False, "reason": "the vector extension is not installed on this Postgres "
                                              "(use a pgvector image, e.g. timescale/timescaledb-ha)"}
    if not _create_extension(conn, "vector"):
        return {"available": False, "reason": "the vector extension is available but this role may not create it "
                                              "(pgvector isn't a trusted extension: a superuser runs "
                                              "CREATE EXTENSION vector once)"}
    timescale = _timescale_loadable(conn) and _create_extension(conn, "timescaledb")
    with conn.begin_nested():  # all or nothing: a failed step must not leave a partial schema behind
        conn.execute(text(f"""
            CREATE TABLE IF NOT EXISTS {TABLE} (
                pack_id        varchar(160) NOT NULL,
                profile        varchar(64)  NOT NULL DEFAULT '',
                repo           varchar(255) NOT NULL,
                file_path      text         NOT NULL DEFAULT '',
                kind           varchar(64)  NOT NULL DEFAULT '',
                finding_class  varchar(128) NOT NULL DEFAULT '',
                title          text         NOT NULL DEFAULT '',
                status         varchar(32)  NOT NULL,
                severity       varchar(16)  NOT NULL DEFAULT '',
                detected_at    timestamptz  NOT NULL,
                resolved_at    timestamptz,
                embedder       varchar(200) NOT NULL,
                text_sha       char(16)     NOT NULL,
                embedding      vector({DIM}) NOT NULL,
                updated_at     timestamptz  NOT NULL DEFAULT now(),
                PRIMARY KEY (pack_id, detected_at)
            )"""))
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_scope "
                          f"ON {TABLE} (profile, repo, status, detected_at DESC)"))
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{TABLE}_pack ON {TABLE} (pack_id)"))
        hypertable = False
        if timescale:
            conn.execute(text(f"SELECT create_hypertable('{TABLE}', 'detected_at', "
                              f"chunk_time_interval => INTERVAL '{CHUNK_INTERVAL}', "
                              "if_not_exists => TRUE, migrate_data => TRUE)"))
            hypertable = True
    return {"available": True, "timescale": hypertable}


def available(conn: Connection) -> bool:
    if conn.dialect.name != "postgresql":
        return False
    return bool(conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": TABLE}).scalar())


def status(engine: Engine | None = None) -> dict[str, Any]:
    """Whether the table exists, and its rows by embedder and status (this profile's)."""
    eng = engine or _engine()
    with eng.connect() as conn:
        if not available(conn):
            return {"available": False, "dialect": conn.dialect.name}
        rows = conn.execute(text(f"SELECT embedder, status, count(*) FROM {TABLE} WHERE profile = :p "
                                 "GROUP BY 1, 2 ORDER BY 1, 2"), {"p": _profile()}).all()
        hyper = False
        if extension_available(conn, "timescaledb"):
            hyper = bool(conn.execute(text(
                "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")).scalar()) and bool(conn.execute(text(
                    "SELECT 1 FROM timescaledb_information.hypertables WHERE hypertable_name = :t"),
                    {"t": TABLE}).scalar())
    by: dict[str, dict[str, int]] = {}
    for emb, st, n in rows:
        by.setdefault(emb, {})[st] = int(n)
    return {"available": True, "hypertable": hyper, "rows": by, "total": sum(sum(v.values()) for v in by.values())}


# --- backfill ---------------------------------------------------------------------------------------------------

def _ts(raw: Any) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _meta(entry: dict[str, Any]) -> dict[str, Any] | None:
    """The filterable facts of an index entry, or None when it has no detection time to file it under."""
    detected = _ts(entry.get("detected_at"))
    if detected is None:
        return None
    status_ = str(entry.get("status") or "open")
    return {
        "pack_id": str(entry["id"]),
        "repo": str(entry.get("repo") or ""),
        "file_path": str(entry.get("file_path") or ""),
        "kind": str(entry.get("kind") or ""),
        "finding_class": str(entry.get("finding_class") or ""),
        "title": str(entry.get("title") or ""),
        "status": status_,
        "severity": str(entry.get("severity") or ""),
        "detected_at": detected,
        "resolved_at": _ts(entry.get("status_updated_at")) if status_ == "resolved" else None,
    }


def _vec_literal(v: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"


_UPSERT = text(f"""
    INSERT INTO {TABLE} (pack_id, profile, repo, file_path, kind, finding_class, title, status, severity,
                         detected_at, resolved_at, embedder, text_sha, embedding, updated_at)
    VALUES (:pack_id, :profile, :repo, :file_path, :kind, :finding_class, :title, :status, :severity,
            :detected_at, :resolved_at, :embedder, :text_sha, CAST(:embedding AS vector), now())
    ON CONFLICT (pack_id, detected_at) DO UPDATE SET
        profile = EXCLUDED.profile, repo = EXCLUDED.repo, file_path = EXCLUDED.file_path, kind = EXCLUDED.kind,
        finding_class = EXCLUDED.finding_class, title = EXCLUDED.title, status = EXCLUDED.status,
        severity = EXCLUDED.severity, resolved_at = EXCLUDED.resolved_at, embedder = EXCLUDED.embedder,
        text_sha = EXCLUDED.text_sha, embedding = EXCLUDED.embedding, updated_at = now()""")
# A pack whose detection time changed (a merge) keeps one row: the old one goes before the new one is written.
_DROP_MOVED = text(f"DELETE FROM {TABLE} WHERE pack_id = :pack_id AND profile = :profile "
                   "AND detected_at <> :detected_at")
_META_FIELDS = ("repo", "file_path", "kind", "status", "severity", "resolved_at")
_UPDATE_META = text(f"""
    UPDATE {TABLE} SET repo = :repo, file_path = :file_path, kind = :kind, status = :status, severity = :severity, resolved_at = :resolved_at, updated_at = now()
    WHERE pack_id = :pack_id AND profile = :profile AND detected_at = :detected_at""")


def _plan(entries: list[dict[str, Any]], existing: dict[str, dict[str, Any]], emb: Embedder, *,
          recheck: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Split the finding packs into (to embed, metadata to refresh, no detection time)."""
    to_embed, to_update, undated = [], [], 0
    for e in entries:
        m = _meta(e)
        if m is None:
            undated += 1
            continue
        row = existing.get(m["pack_id"])
        # the title and class are in the embedded text: a change to either re-embeds
        if (row is None or recheck or row["embedder"] != emb.identity or row["title"] != m["title"]
                or row["finding_class"] != m["finding_class"] or row["detected_at"] != m["detected_at"]):
            to_embed.append(m)
        elif any(row[f] != m[f] for f in _META_FIELDS):
            to_update.append(m)
    return to_embed, to_update, undated


def backfill(output_dir: str | Path, *, engine: Engine | None = None, embedder: Embedder | None = None,
             limit: int = 0, batch_size: int = BATCH, recheck: bool = False, dry_run: bool = False,
             log: Callable[[str], None] = logger.info) -> dict[str, Any]:
    """Embed every finding pack that has no row (or a row from another embedder, or a changed title), and refresh
    the status, severity and resolution time of the rest. Idempotent and resumable: each batch commits.

    *recheck* re-reads every pack's text and re-embeds the ones whose text changed. *dry_run* plans and prices
    (a local model: no spend, only time) and writes nothing. Fails open: returns ``stopped`` with the reason
    when the embedder is unavailable, leaving the rest for the next run."""
    from auditor.agent_pack import _index_entries, load_pack

    eng = engine or _engine()
    emb = embedder or load_embedder()
    profile = _profile()
    with eng.connect() as conn:
        if not available(conn):
            return {"available": False, "dialect": conn.dialect.name,
                    "reason": "no finding_embeddings table (run `ai-audit embeddings init` on a pgvector Postgres)"}
        existing = {r.pack_id: r._asdict() for r in conn.execute(text(
            f"SELECT pack_id, embedder, title, finding_class, text_sha, detected_at, {', '.join(_META_FIELDS)} "
            f"FROM {TABLE} WHERE profile = :p"), {"p": profile})}
    entries = [e for e in _index_entries(output_dir) if is_finding_entry(e)]
    to_embed, to_update, undated = _plan(entries, existing, emb, recheck=recheck)
    if recheck:  # a row whose text is unchanged only needs its metadata
        texts = {}
        for m in to_embed:
            pack = load_pack(output_dir, m["pack_id"]) or {}
            texts[m["pack_id"]] = finding_text(pack)
        unchanged = [m for m in to_embed if (row := existing.get(m["pack_id"])) and row["embedder"] == emb.identity
                     and row["text_sha"] == text_sha(texts[m["pack_id"]]) and row["detected_at"] == m["detected_at"]]
        keep = {m["pack_id"] for m in unchanged}
        to_update += [m for m in unchanged if any(existing[m["pack_id"]][f] != m[f] for f in _META_FIELDS)]
        to_embed = [m for m in to_embed if m["pack_id"] not in keep]
    if limit:
        to_embed = to_embed[:limit]
    summary: dict[str, Any] = {"available": True, "embedder": emb.identity, "matchable": emb.matchable,
                               "finding_packs": len(entries), "to_embed": len(to_embed),
                               "metadata_updates": len(to_update), "undated": undated, "embedded": 0}
    if dry_run:
        # ~4 chars a token; the texts are capped near SUMMARY_CHARS, so this is an upper-bound estimate.
        summary["est_tokens"] = len(to_embed) * (SUMMARY_CHARS + 200) // 4
        summary["est_cost_usd"] = 0.0 if emb.provider in ("ollama", "local-hash") else None
        return summary

    with eng.begin() as conn:
        for m in to_update:
            conn.execute(_UPDATE_META, {**m, "profile": profile})
    summary["metadata_updated"] = len(to_update)
    if not to_embed:
        return summary
    started = time.monotonic()
    try:
        with embedding_session(emb, caller=f"finding-embeddings backfill ({len(to_embed)})") as embed:
            for i in range(0, len(to_embed), batch_size):
                chunk = to_embed[i:i + batch_size]
                texts = [finding_text(load_pack(output_dir, m["pack_id"]) or {}) for m in chunk]
                vecs = embed(texts)
                with eng.begin() as conn:
                    for m, t, v in zip(chunk, texts, vecs, strict=True):
                        params = {**m, "profile": profile, "embedder": emb.identity, "text_sha": text_sha(t),
                                  "embedding": _vec_literal(v)}
                        conn.execute(_DROP_MOVED, params)
                        conn.execute(_UPSERT, params)
                summary["embedded"] += len(chunk)
                log(f"embedded {summary['embedded']}/{len(to_embed)}")
    except EmbedderUnavailable as exc:
        summary["stopped"] = str(exc)
        logger.warning("finding embeddings: stopped after %d of %d: %s", summary["embedded"], len(to_embed), exc)
    summary["seconds"] = round(time.monotonic() - started, 1)
    return summary


def refresh_after_emit(output_dir: str | Path) -> dict[str, Any] | None:
    """Best-effort backfill after a scan emitted packs, when ``AI_AUDIT_FINDING_EMBEDDINGS=1``. Never raises."""
    if os.getenv(ENABLE_ENV, "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    try:
        return backfill(output_dir)
    except Exception as exc:  # an embedding failure must never fail the scan that called it
        logger.warning("finding embeddings: refresh after emit failed: %s", exc, exc_info=True)
        return {"error": f"{type(exc).__name__}: {exc}"}


# --- the similarity query ---------------------------------------------------------------------------------------

_COLS = ("f.pack_id, f.repo, f.file_path, f.kind, f.finding_class, f.title, f.status, f.severity, f.detected_at, "
         "f.resolved_at")


def similar(pack_id: str = "", *, query_text: str = "", repo: str = "", statuses: Sequence[str] = ("resolved",),
            before: datetime | None = None, after: datetime | None = None,
            max_distance: float = DEFAULT_MAX_DISTANCE, k: int = DEFAULT_K, engine: Engine | None = None,
            embedder: Embedder | None = None) -> dict[str, Any]:
    """Earlier findings near *pack_id* (its stored vector), or near *query_text* (embedded now), in one SQL query.

    For a pack: the same repo and detected before it, unless *repo* (``"*"`` for any) or *before* say otherwise.
    For a text: every repo, unless *repo* names one.
    Only rows written by the same embedder are compared, and never ``local-hash`` rows. Returns
    ``{"available", "matches": [...], ...}``; each match has its cosine ``distance`` and ``same_file``."""
    if not pack_id and not query_text:
        raise ValueError("similar() needs a pack_id or a query_text")
    # Callers (cli `embeddings similar`, the similar route) pass fromisoformat through. A value with no
    # offset is naive; compare it as UTC, as area --outcome does for --since, not in the session time zone.
    if before is not None and before.tzinfo is None:
        before = before.replace(tzinfo=timezone.utc)
    if after is not None and after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    eng = engine or _engine()
    profile = _profile()
    k = max(1, min(int(k), 100))
    with eng.connect() as conn:
        if not available(conn):
            return {"available": False, "dialect": conn.dialect.name, "matches": []}
        params: dict[str, Any] = {"p": profile, "statuses": list(statuses), "maxd": float(max_distance), "k": k,
                                  "repo": None if repo in ("", "*") else repo, "any_repo": repo == "*",
                                  "before": before, "after": after}
        if pack_id:
            anchor = conn.execute(text(f"SELECT repo, file_path, detected_at, embedder FROM {TABLE} "
                                       "WHERE pack_id = :id AND profile = :p ORDER BY detected_at DESC LIMIT 1"),
                                  {"id": pack_id, "p": profile}).first()
            if anchor is None:
                return {"available": True, "embedded": False, "matches": [],
                        "reason": f"{pack_id} has no embedding yet (ai-audit embeddings backfill)"}
            if anchor.embedder.startswith("local-hash/"):
                return {"available": True, "embedded": True, "matchable": False, "embedder": anchor.embedder,
                        "matches": [], "reason": "local-hash vectors carry no meaning and are never matched"}
            q_vec = (f"(SELECT embedding FROM {TABLE} WHERE pack_id = :id AND profile = :p "
                     "ORDER BY detected_at DESC LIMIT 1)")
            params.update(id=pack_id, emb=anchor.embedder, anchor_file=anchor.file_path)
            if params["repo"] is None and not params["any_repo"]:
                params["repo"] = anchor.repo
            if before is None:
                params["before"] = anchor.detected_at
            emb_id = anchor.embedder
        else:
            emb = embedder or load_embedder()
            if not emb.matchable:
                return {"available": True, "matchable": False, "embedder": emb.identity, "matches": [],
                        "reason": "local-hash vectors carry no meaning and are never matched"}
            with embedding_session(emb, caller="finding-embeddings similar") as embed:
                vec = embed([normalise(query_text)])[0]
            q_vec = "CAST(:qv AS vector)"
            params.update(qv=_vec_literal(vec), id="", emb=emb.identity, anchor_file="")
            if params["repo"] is None:  # a text has no repo of its own to default to: search every repo
                params["any_repo"] = True
            emb_id = emb.identity
        sql = text(f"""
            WITH q AS (SELECT {q_vec} AS v)
            SELECT {_COLS}, f.file_path = :anchor_file AS same_file, f.embedding <=> q.v AS distance
            FROM {TABLE} f, q
            WHERE f.profile = :p AND f.embedder = :emb AND f.pack_id <> :id
              AND f.status = ANY(:statuses)
              AND (CAST(:any_repo AS boolean) OR f.repo = CAST(:repo AS text))
              AND (CAST(:before AS timestamptz) IS NULL OR f.detected_at < CAST(:before AS timestamptz))
              AND (CAST(:after AS timestamptz) IS NULL OR f.detected_at >= CAST(:after AS timestamptz))
              AND f.embedding <=> q.v <= :maxd
            ORDER BY distance
            LIMIT :k""")
        rows = conn.execute(sql, params).all()
    matches = []
    for r in rows:
        d = r._asdict()
        d["distance"] = round(float(d["distance"]), 4)
        for f in ("detected_at", "resolved_at"):
            d[f] = d[f].isoformat() if d[f] else None
        matches.append(d)
    return {"available": True, "embedded": True, "matchable": True, "embedder": emb_id,
            "query": {"pack_id": pack_id or None, "repo": params["repo"] or ("*" if params["any_repo"] else None),
                      "statuses": list(statuses),
                      "before": params["before"].isoformat() if params["before"] else None,
                      "after": after.isoformat() if after else None, "max_distance": max_distance, "k": k},
            "evidence_only": True, "matches": matches}
