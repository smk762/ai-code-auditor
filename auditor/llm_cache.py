"""Content-addressed cache of per-unit LLM reviews.

A unit is reviewed once per (provider, model, effort, instructions, file, symbol, code) —
unchanged code is never re-sent, so spend scales with churn rather than run frequency.
The repo/file briefings are deliberately NOT part of the key: they change often and would
defeat the cache.

The code goes into the key normalised (`normalise_code`), so a format-only change (re-indent,
re-wrapped lines, trailing or blank-line whitespace) is still a cache hit. Python is compared
token by token, so string contents and comments still count; other languages line by line.
Keys from before normalisation (`legacy_review_key`) are still read, and a hit is copied under
the new key with its original age, so the switch triggers no rescan. The fallback can go once
every legacy entry has expired (TTL plus jitter, so 2027-02 at the default 60 days).

Entries expire after AI_AUDIT_LLM_CACHE_TTL_DAYS (default 60) so units are periodically
re-reviewed with fresher context. Each key's TTL is spread by ±AI_AUDIT_LLM_CACHE_TTL_JITTER
(default 0.25, so 45-75 days), fixed per key, so a codebase reviewed in one night does not
all expire, and get re-reviewed, on one night.

Env: AI_AUDIT_LLM_CACHE=0 disables; AI_AUDIT_LLM_CACHE_PATH (default index/llm_review_cache.db).
The DB also tracks in-flight Message Batches so an interrupted run can harvest them later.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sqlite3
import textwrap
import threading
import time
import tokenize
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from auditor.contracts import CodeUnit
from auditor.repo_paths import rel_path

DEFAULT_PATH = "index/llm_review_cache.db"


_WS = re.compile(r"\s+")
_PY_SKIP = {tokenize.NL, tokenize.ENDMARKER, tokenize.ENCODING}
# Layout tokens become markers, comments lose trailing space; every other token is its text.
_PY_TOKEN_TEXT = {
    tokenize.INDENT: lambda tok: "<indent>",
    tokenize.DEDENT: lambda tok: "<dedent>",
    tokenize.NEWLINE: lambda tok: "<nl>",
    tokenize.COMMENT: lambda tok: tok.string.rstrip(),
}


def _normalise_lines(text: str) -> str:
    lines = (_WS.sub(" ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def _normalise_python(text: str) -> str | None:
    """Token stream without layout: indent depth survives, its width and line wrapping don't."""
    out: list[str] = []
    try:
        for tok in tokenize.generate_tokens(io.StringIO(textwrap.dedent(text)).readline):
            if tok.type in _PY_SKIP:
                continue
            text = _PY_TOKEN_TEXT.get(tok.type)
            out.append(text(tok) if text else tok.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return None
    return " ".join(out)


def normalise_code(text: str, language: str = "") -> str:
    """The unit's code with format-only differences removed, for the cache key."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if language in ("python", "py"):
        tokens = _normalise_python(text)
        if tokens is not None:
            return tokens
    return _normalise_lines(text)


def _key(material: list[str]) -> str:
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()


def review_key(*, provider: str, model: str, effort: str, instructions: str, unit: CodeUnit,
               code: str | None = None) -> str:
    """*code* is the unit's code already normalised, for a caller that builds several models' keys of one unit."""
    return _key(["v2", provider, model, effort, instructions, unit.repo, unit.file_path, unit.symbol,
                 normalise_code(unit.raw_text, unit.language) if code is None else code])


def _strip_relative_root(fp: Path, rt: Path) -> str | None:
    """Path of absolute *fp* after relative *rt*, or None. The first match is the checkout root.

    A relative root is not resolved against the process cwd: that would put the cwd into the key.
    """
    needle = rt.parts
    if not needle or needle == (".",):
        return None
    parts = fp.parts
    dirs = parts[:-1]
    width = len(needle)
    for i in range(len(dirs) - width + 1):
        if dirs[i:i + width] == needle:
            rest = parts[i + width:]
            return Path(*rest).as_posix() if rest else "."
    return None


def _absolute_counted_from(fp: Path, rt: Path, repo: str) -> str:
    """*fp* counted from *rt*, independent of where the repo is checked out.

    Strip the root when a normalised comparison shows *fp* is under it. Otherwise
    ``os.path.relpath`` would return a ``../`` chain of this host's checkout (or of the
    cwd, when *rt* is relative). Fall back to the repo-relative path instead.
    """
    fp_n, rt_n = Path(os.path.normpath(fp)), Path(os.path.normpath(rt))
    if fp_n.is_absolute() and rt_n.is_absolute() and fp_n.is_relative_to(rt_n):
        return fp_n.relative_to(rt_n).as_posix()
    if not rt_n.is_absolute():
        stripped = _strip_relative_root(fp_n, rt_n)
        if stripped is not None:
            return stripped
    return rel_path(repo, fp_n.as_posix())


def unit_key(unit: CodeUnit, root: str | Path) -> str:
    """The unit alone, whichever model and prompt review it and wherever the repo is checked out: what a mix deals on
    (``auditor/job_models.py``). *root* is the repo's scan root; the path counts from there. Changing what goes in here
    deals every unit again."""
    fp, rt = Path(unit.file_path), Path(root)
    if not fp.is_absolute():
        if rt.is_absolute():
            fp = rt / fp
        else:
            rt_n, fp_n = Path(os.path.normpath(rt)), Path(os.path.normpath(fp))
            rel = fp_n.relative_to(rt_n) if fp_n.is_relative_to(rt_n) else fp_n
            return _key(["unit", unit.repo, rel.as_posix(), unit.symbol, normalise_code(unit.raw_text, unit.language)])
        path = Path(os.path.relpath(fp, rt)).as_posix()
    else:
        path = _absolute_counted_from(fp, rt, unit.repo)
    return _key(["unit", unit.repo, path, unit.symbol, normalise_code(unit.raw_text, unit.language)])


def legacy_review_key(*, provider: str, model: str, effort: str, instructions: str,
                      unit: CodeUnit) -> str:
    """The key before normalisation: exact code. Read-only fallback, see the module docstring."""
    return _key([provider, model, effort, instructions, unit.repo, unit.file_path, unit.symbol,
                 unit.raw_text])


# How a night ended for a unit a mix dealt. deferred: not sent (over a limit of ours, a send that failed, or nobody to take it). sent: sent, but
# what came of it wasn't read. running: its batch had not ended. A unit read back on a later night gets a row then.
# delegated: its model's provider was out, so another took it the same night; how that ended is under the other model's key.
DEAL_STATES = ("deferred", "sent", "reviewed", "failed", "running", "delegated")
DEAL_NIGHTS_DAYS = 90  # longer than any comparison runs


class ReviewCache:
    def __init__(self, path: str | Path, ttl_days: float = 60.0, ttl_jitter: float = 0.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl_s = ttl_days * 86400 if ttl_days > 0 else None
        self.ttl_jitter = min(max(ttl_jitter, 0.0), 0.9)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                key TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                response TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS batches (
                batch_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                created_at REAL NOT NULL,
                harvested INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS batch_results (
                batch_id TEXT NOT NULL,
                custom_id TEXT NOT NULL,
                PRIMARY KEY (batch_id, custom_id)
            );
            CREATE TABLE IF NOT EXISTS batch_keys (
                batch_id TEXT NOT NULL,
                custom_id TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (batch_id, custom_id)
            );
            CREATE INDEX IF NOT EXISTS batch_keys_custom_id ON batch_keys (custom_id);
            CREATE TABLE IF NOT EXISTS deals (
                key TEXT PRIMARY KEY,
                unit TEXT NOT NULL,
                repo TEXT NOT NULL,
                mix TEXT NOT NULL,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                first TEXT NOT NULL,
                reason TEXT NOT NULL,
                opted_in INTEGER NOT NULL,
                risky INTEGER NOT NULL,
                chars INTEGER NOT NULL,
                dealt_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deal_nights (
                key TEXT NOT NULL,
                at REAL NOT NULL,
                state TEXT NOT NULL,
                why TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS deal_nights_key ON deal_nights (key);
            """
        )
        # The spend lane a batch is charged to: the nightly prefetch's (audit_batch, every batch before this
        # column) or the merge refresh's (audit). Each lane harvests only its own.
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(batches)")}
        if "lane" not in cols:
            try:
                self._conn.execute("ALTER TABLE batches ADD COLUMN lane TEXT NOT NULL DEFAULT 'audit_batch'")
            except sqlite3.OperationalError as exc:  # another process added it first
                if "duplicate column" not in str(exc).lower():
                    raise
        self._conn.commit()

    @classmethod
    def from_env(cls) -> ReviewCache | None:
        if os.getenv("AI_AUDIT_LLM_CACHE", "1").strip().lower() in {"0", "false", "no", "off"}:
            return None
        return cls(
            os.getenv("AI_AUDIT_LLM_CACHE_PATH", DEFAULT_PATH),
            ttl_days=float(os.getenv("AI_AUDIT_LLM_CACHE_TTL_DAYS", "60")),
            ttl_jitter=float(os.getenv("AI_AUDIT_LLM_CACHE_TTL_JITTER", "0.25")),
        )

    def ttl_for(self, key: str) -> float | None:
        """This key's TTL in seconds: the base TTL spread by ±jitter, the same on every call."""
        if self.ttl_s is None:
            return None
        u = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:8], 16) / 0xFFFFFFFF
        return self.ttl_s * (1 + self.ttl_jitter * (2 * u - 1))

    def _fresh(self, key: str) -> tuple[str, str, float] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT response, model, created_at FROM reviews WHERE key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        ttl = self.ttl_for(key)
        if ttl is not None and time.time() - row[2] > ttl:
            return None
        return str(row[0]), str(row[1]), float(row[2])

    def get(self, key: str, *legacy: str) -> str | None:
        """The cached review under ``key``, else under a ``legacy`` key, which is then copied
        to ``key`` keeping its age (so it still expires when it would have)."""
        hit = self._fresh(key)
        if hit is not None:
            return hit[0]
        for old in legacy:
            hit = self._fresh(old)
            if hit is not None:
                # Each key has its own jittered TTL, so shift created_at by the difference:
                # the copy then expires exactly when the legacy entry would have.
                created = hit[2]
                new_ttl, old_ttl = self.ttl_for(key), self.ttl_for(old)
                if new_ttl is not None and old_ttl is not None:
                    created += old_ttl - new_ttl
                # An expired row under ``key`` is replaced (else the copy never lands and every
                # read repeats the legacy lookup); a fresh row written meanwhile by put() is kept.
                # Judged on the row's real age: the shifted ``created`` can lie after put()'s stamp.
                expired_before = time.time() - new_ttl if new_ttl is not None else -1e308
                with self._lock:
                    self._conn.execute(
                        "INSERT INTO reviews (key, model, response, created_at) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET model = excluded.model, "
                        "response = excluded.response, created_at = excluded.created_at "
                        "WHERE reviews.created_at < ?",
                        (key, hit[1], hit[0], created, expired_before),
                    )
                    self._conn.commit()
                return hit[0]
        return None

    def entry(self, key: str, *legacy: str) -> tuple[str, str, float] | None:
        """(response, model, created_at) of the fresh review :meth:`get` finds, or None."""
        return self._fresh(key) if self.get(key, *legacy) is not None else None

    # ── how a mix dealt a unit (auditor/job_models.py) ───────────────────────
    def add_deals(self, rows: Iterable[dict[str, Any]]) -> None:
        """Record each unit a night dealt, sent or not, under the review key it has with its model: ``key``, ``unit``,
        ``repo``, ``mix``, ``model``, ``effort``, ``first`` (the model the hash gave it), ``reason`` (why that isn't
        ``model``: ``not_opted_in``, or ``exhausted`` or ``offline`` when it was handed over, or ""), ``opted_in`` (every model of the mix may see the repo: a comparison between them counts only
        these), ``risky`` (security-relevant units go first, so a model that runs out reviews more of them) and
        ``chars``. A unit dealt again keeps the time it was first dealt. A unit handed over has a row under each
        model's key, with the same ``unit`` and ``first``."""
        cols = ("key", "unit", "repo", "mix", "model", "effort", "first", "reason", "opted_in", "risky", "chars")
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                f"INSERT INTO deals ({', '.join(cols)}, dealt_at) VALUES ({', '.join('?' * (len(cols) + 1))}) "
                f"ON CONFLICT(key) DO UPDATE SET {', '.join(f'{c} = excluded.{c}' for c in cols[1:])}",
                [(*(r[c] for c in cols), now) for r in rows])

    def add_deal_nights(self, states: dict[str, tuple[str, str]]) -> None:
        """Append how a night ended for each dealt unit: ``{key: (one of DEAL_STATES, why)}``. A key without a deal (a
        batch from before the mix) is left out. Rows older than ``DEAL_NIGHTS_DAYS`` are dropped."""
        if bad := {s for s, _ in states.values()} - set(DEAL_STATES):
            raise ValueError(f"unknown deal state {sorted(bad)}")
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO deal_nights (key, at, state, why) SELECT ?, ?, ?, ? WHERE EXISTS "
                "(SELECT 1 FROM deals WHERE key = ?)", [(k, now, s, why[:300], k) for k, (s, why) in states.items()])
            self._conn.execute("DELETE FROM deal_nights WHERE at < ?", (now - DEAL_NIGHTS_DAYS * 86400,))

    def deal(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT mix, first, reason, opted_in FROM deals WHERE key = ?", (key,)).fetchone()
        return {"mix": row[0], "first": row[1], "reason": row[2], "opted_in": bool(row[3])} if row else None

    def has(self, key: str, *legacy: str) -> bool:
        return self.get(key, *legacy) is not None

    def put(self, key: str, model: str, response: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO reviews (key, model, response, created_at) VALUES (?, ?, ?, ?)",
                (key, model, response, time.time()),
            )
            self._conn.commit()

    # ── Message Batch bookkeeping ────────────────────────────────────────────
    def add_batch(self, batch_id: str, model: str, *, lane: str = "audit_batch",
                  keys: list[str] | tuple[str, ...] = (), notes: dict[str, str] | None = None) -> None:
        """Record a submitted batch, charged to *lane*. *keys* (its custom_ids, the review keys) are kept so a
        later refresh knows a unit is in flight, or was already tried by a batch (:meth:`batch_keys`); *notes*
        (key -> repo) label its ledger rows when it is harvested without its units."""
        notes = notes or {}
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO batches (batch_id, model, created_at, lane) VALUES (?, ?, ?, ?)",
                (batch_id, model, time.time(), lane),
            )
            self._conn.executemany("INSERT OR IGNORE INTO batch_keys (batch_id, custom_id, note) VALUES (?, ?, ?)",
                                   [(batch_id, k, notes.get(k, "")) for k in keys])
            self._conn.commit()

    def rename_batch(self, old: str, new: str) -> None:
        """Give a batch recorded before it was sent the id the provider gave it."""
        with self._lock, self._conn:
            for table in ("batches", "batch_keys"):
                self._conn.execute(f"UPDATE {table} SET batch_id = ? WHERE batch_id = ?", (new, old))

    def drop_batch(self, batch_id: str) -> None:
        """Forget a batch that was recorded and never made."""
        with self._lock, self._conn:
            for table in ("batches", "batch_keys"):
                self._conn.execute(f"DELETE FROM {table} WHERE batch_id = ?", (batch_id,))

    def batch_request_keys(self, batch_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT custom_id FROM batch_keys WHERE batch_id = ?", (batch_id,)).fetchall()
        return [r[0] for r in rows]

    def batch_notes(self, batch_id: str) -> dict[str, str]:
        with self._lock:
            rows = self._conn.execute("SELECT custom_id, note FROM batch_keys WHERE batch_id = ?",
                                      (batch_id,)).fetchall()
        return {r[0]: r[1] for r in rows if r[1]}

    def pending_batches(self, lane: str | None = None, *, before: float | None = None) -> list[str]:
        """Batches not harvested yet, oldest first; with *lane*, only that lane's; with *before*, only those recorded
        before that time."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT batch_id FROM batches WHERE harvested = 0 AND (? IS NULL OR lane = ?) "
                "AND (? IS NULL OR created_at < ?) ORDER BY created_at",
                (lane, lane, before, before),
            ).fetchall()
        return [r[0] for r in rows]

    def batch_model(self, batch_id: str) -> str:
        with self._lock:
            row = self._conn.execute("SELECT model FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        return str(row[0]) if row else ""

    def batch_lane(self, batch_id: str) -> str:
        with self._lock:
            row = self._conn.execute("SELECT lane FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
        return str(row[0]) if row else "audit_batch"

    def batch_keys(self, lane: str, *, stale_after_s: float,
                   tried_within_s: float = 7 * 86400) -> tuple[dict[str, str], set[str]]:
        """*lane*'s review keys as its batches hold them: (in flight: key -> batch id, for a batch not harvested
        and younger than *stale_after_s*; tried: keys a batch of the last *tried_within_s* was sent for that has
        ended, or is older than *stale_after_s*, whether or not it answered)."""
        now = time.time()
        cutoff = now - stale_after_s
        with self._lock:
            rows = self._conn.execute(
                "SELECT k.custom_id, b.batch_id, b.harvested, b.created_at FROM batch_keys k "
                "JOIN batches b ON b.batch_id = k.batch_id WHERE b.lane = ? AND b.created_at >= ?",
                (lane, now - tried_within_s)).fetchall()
        inflight: dict[str, str] = {}
        tried: set[str] = set()
        for key, bid, harvested, created in rows:
            if harvested or created < cutoff:
                tried.add(key)
            else:
                inflight[key] = bid
        return inflight, tried - set(inflight)

    def harvested_results(self, batch_id: str) -> set[str]:
        """custom_ids of this batch whose result was already processed (usage recorded), so a
        harvest that died partway through doesn't bill them twice when it is retried."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT custom_id FROM batch_results WHERE batch_id = ?", (batch_id,)
            ).fetchall()
        return {r[0] for r in rows}

    def mark_result_harvested(self, batch_id: str, custom_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO batch_results (batch_id, custom_id) VALUES (?, ?)",
                (batch_id, custom_id),
            )
            self._conn.commit()

    def mark_harvested(self, batch_id: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE batches SET harvested = 1 WHERE batch_id = ?", (batch_id,))
            self._conn.commit()
