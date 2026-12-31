"""Monthly API spend ledger with per-lane caps.

Every Claude call records its real token usage here (sync, batch, conductor). Before a call,
callers ask `check(lane)`; once a lane's cap or the overall cap for the current budget month is
reached it raises BudgetExceeded, and the caller degrades (audit → heuristics/skip, batch → submit
only what fits, conductor → task fails with the reason).

Caps are the ``spend`` keys of the host's own limits file, outside git (auditor/limits.py reads it; no environment
variable sets one). The budget month starts on ``spend.reset_day``, the day your API credit renews. Caps (USD, per budget
month): ``spend.total_usd`` overall, ``spend.lanes.<lane>_usd`` per lane (audit, audit_batch, conductor, wiki,
classes, prose_rules, fixer_eval, hunter_loop, hunter_weekly, recurrence, pack_loop; the file says what each
lane is), ``spend.providers.<provider>_usd`` per outside provider. ``null`` = no cap; ``0`` refuses every call.
Providers: the total cap counts Anthropic spend only (it mirrors the Console workspace limit), so a
spent Claude budget doesn't stop an outside model; Anthropic has no provider entry of its own. Each outside
provider (auditor/providers.py: gemini, xai, openai) has its own monthly cap, and a call names its model to be
checked against it. Lane caps count every provider.
Profiles: one ledger for every audit profile (auditor/profile.py), since it is one bill. Each row
records the profile that spent it ('' for the default). Lane caps count the current profile's rows
only, so a profile never eats the suite's lanes; the total and provider caps count everyone's; and a
profile is also held to its own monthly cap (profile.yaml budget_usd) across every lane.
Storage: AI_AUDIT_SPEND_DB (default index/llm_spend.db — shared with the audit-api container).
Replays: a row may carry a ``request_key``, the provider's stable id for the call (a Message Batch id plus the
request's custom_id, or a message id). It is unique where set, and a write with a key already recorded is a no-op,
so a process that crashes between the ledger write and saving its own state can write again without charging twice.
Rows without a key (most callers) are recorded every time, as before. Never use a value that is new per attempt.
Agents: a row may name the agent that spent it (``agent``, e.g. ``claude-code:claude-sonnet-5.5``): the pack loop
sets it from the session it ran, never from a trailer or a request's own claim. '' on every other row and on rows
from before the column (#501). auditor/agent_usage.py sums it per agent.
Credit readings: ``credit_reading`` holds a person's reading of a provider account's prepaid balance (no provider
has a reliable balance API), with the UTC epoch it was recorded at. auditor/provider_credit.py subtracts the spend
recorded after it to show the credit left; a provider with no reading has no credit figure at all, never $0.
"""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import Any

from auditor import limits
from auditor.model_registry import REGISTRY
from auditor.providers import free_tier, model_name_of, provider_of

# The prices are in config/models.yaml, loaded and checked by auditor/model_registry.py.
# $ per 1M tokens: (input, output). Cache writes bill at 1.25x input (5-minute TTL) or 2x
# (1-hour TTL); reads at 0.1x, except the models in CACHE_READ_MULT.
PRICES: dict[str, tuple[float, float]] = REGISTRY.prices
# Announced price changes: from each date on, the model is charged the new (input, output) rate.
PRICE_CHANGES: dict[str, list[tuple[date, tuple[float, float]]]] = REGISTRY.price_changes
CACHE_READ_MULT: dict[str, float] = REGISTRY.cache_read
# Providers with their own monthly cap; spend on anything else (Anthropic, manual entries) counts
# toward the total cap. The caps' defaults are in auditor/limits.py, a host's own values in
# ~/.config/ai-code-auditor/limits/limits.yaml.
OUTSIDE_PROVIDERS = limits.OUTSIDE_PROVIDERS
DEFAULT_LANE_CAPS = limits.LANE_DEFAULTS
DEFAULT_PATH = "index/llm_spend.db"
# A reservation outlives the longest batch wait (24 h) plus a margin, then lapses so a dead process frees its money.
RESERVATION_TTL_S = 26 * 3600
# Providers that run on our own hardware: their calls really are free.
LOCAL_PROVIDERS = ("ollama/", "ollama_chat/")

logger = logging.getLogger(__name__)
_WARNED_UNPRICED: set[str] = set()


class BudgetExceeded(RuntimeError):
    pass


def bare_model(model: str) -> str:
    return model.split("/", 1)[-1]


def stored_model(model: str) -> str:
    """The name a row keeps: the bare model, unless dropping its ``<prefix>/`` would change who hosts it
    (``xai/some-model`` and ``vertex_ai/claude-…`` stay whole, so their spend counts toward xAI and Vertex, never
    the Anthropic total). An unknown host's stays whole too, so the row still names it; the total cap counts it."""
    bare = bare_model(model)
    pid = provider_of(model)
    keep = pid not in ("anthropic", "local") and (pid in OUTSIDE_PROVIDERS or "/" in model)
    return model if keep and provider_of(bare) != pid else bare


def _priced_name(model: str) -> str | None:
    """The PRICES key for *model* (whoever hosts it: ``providers.model_name_of``, then a trailing -YYYYMMDD date
    dropped), or None."""
    name = model_name_of(model)
    if name in PRICES:
        return name
    undated = re.sub(r"-\d{8}$", "", name)
    return undated if undated in PRICES else None


def is_priced(model: str) -> bool:
    """Whether *model* has a rate of its own in PRICES (a local model needs none). The watchdog's price-drift
    check (auditor/watchdog.py) warns for any model used or configured without one."""
    return model.startswith(LOCAL_PROVIDERS) or _priced_name(model) is not None


def model_rates(model: str, today: date | None = None) -> tuple[float, float]:
    """$ per 1M (input, output) tokens. A model missing from PRICES is charged the dearest known
    rate, with a warning, so an unpriced model can never slip past a budget cap as $0."""
    if model.startswith(LOCAL_PROVIDERS) or free_tier(provider_of(model)):
        return (0.0, 0.0)
    name = _priced_name(model)
    if name is not None:
        today = today or date.today()
        rates = PRICES[name]
        for since, changed in sorted(PRICE_CHANGES.get(name, [])):
            if today >= since:
                rates = changed
        return rates
    if model not in _WARNED_UNPRICED:
        _WARNED_UNPRICED.add(model)
        logger.warning("no price for model %r; charging the highest known rate — add it to "
                       "config/models.yaml", model)
    return max(PRICES.values(), key=lambda p: (p[1], p[0]))


def cache_rate_known(model: str) -> bool:
    """Whether *model*'s cache-read rate is written down (``CACHE_READ_MULT``) rather than the 0.1x default, which
    is Anthropic's and would undercharge another provider's model."""
    return (_priced_name(model) or bare_model(model)) in CACHE_READ_MULT


def cost_usd(model: str, input_tokens: int, output_tokens: int, *, cache_write: int = 0,
             cache_read: int = 0, cache_write_1h: int = 0, batch: bool = False, on: date | None = None) -> float:
    """*cache_write_1h* is the part of *cache_write* written with the 1-hour TTL; *on*, the day of the call when it
    isn't today (a ``PRICE_CHANGES`` rate holds from its date)."""
    name = _priced_name(model) or bare_model(model)
    pin, pout = model_rates(model, on)
    write_1h = min(cache_write_1h, cache_write)
    usd = (input_tokens * pin + (cache_write - write_1h) * pin * 1.25 + write_1h * pin * 2.0
           + cache_read * pin * CACHE_READ_MULT.get(name, 0.1) + output_tokens * pout) / 1e6
    return usd * 0.5 if batch else usd


def budget_month_start(today: date | None = None, reset_day: int | None = None) -> date:
    today = today or date.today()
    day = reset_day or limits.count("spend.reset_day")
    day = max(1, min(day, 28))
    if today.day >= day:
        return today.replace(day=day)
    prev_month = today.month - 1 or 12
    prev_year = today.year if today.month > 1 else today.year - 1
    return date(prev_year, prev_month, day)


class SpendLedger:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()  # reserve() calls remaining() while holding it
        self._unrecorded = ""  # a paid call record_usage_or_refuse couldn't record: check() refuses from then on
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS spend (
                   ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL,
                   input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                   cache_write INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,
                   batch INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL, note TEXT DEFAULT ''
               )"""
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS spend_ts ON spend(ts)")
        # Money promised to calls that are sent but not yet charged (a Message Batch is charged when it is
        # harvested, hours later): remaining() subtracts it, so a cap holds across processes (#411).
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS reservation (
                   key TEXT PRIMARY KEY, lane TEXT NOT NULL, provider TEXT NOT NULL, usd REAL NOT NULL,
                   expires_at REAL NOT NULL, profile TEXT NOT NULL DEFAULT ''
               )"""
        )
        # A person's reading of a provider account's prepaid balance (auditor/provider_credit.py). Additive: an older
        # ledger gains the empty table on open and keeps every spend row.
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS credit_reading (
                   ts REAL NOT NULL, provider TEXT NOT NULL, usd REAL NOT NULL, note TEXT NOT NULL DEFAULT ''
               )"""
        )
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(spend)")}
        if "profile" not in cols:  # ledgers from before audit profiles: every row was the default's
            self._add_column("profile TEXT NOT NULL DEFAULT ''")
        if "cache_write_1h" not in cols:  # the 1-hour part of cache_write, priced at 2x: a row's cost rebuilds from it
            self._add_column("cache_write_1h INTEGER NOT NULL DEFAULT 0")
        if "request_key" not in cols:  # the idempotency key: NULL on every older row, so none of them collide
            self._add_column("request_key TEXT")
        if "agent" not in cols:  # the agent that spent the row (#501): '' on every older row
            self._add_column("agent TEXT NOT NULL DEFAULT ''")
        # IF NOT EXISTS makes a second process's create a no-op; SQLite serialises the two schema writes
        self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS spend_request_key ON spend(request_key) "
                           "WHERE request_key IS NOT NULL")
        self._conn.commit()

    def _add_column(self, ddl: str) -> None:
        """Add a column to ``spend``; another process opening the same old ledger may have added it first."""
        try:
            self._conn.execute(f"ALTER TABLE spend ADD COLUMN {ddl}")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise

    @staticmethod
    def scope() -> str:
        """The audit profile this process spends for: its name, or '' for the default profile."""
        from auditor.profile import name

        return name()

    # ── recording ────────────────────────────────────────────────────────────
    def record(self, lane: str, model: str, input_tokens: int, output_tokens: int, *,
               cache_write: int = 0, cache_read: int = 0, cache_write_1h: int = 0,
               batch: bool = False, note: str = "", key: str | None = None, agent: str = "") -> float:
        """Record one call; returns the USD charged. With *key* (the provider's stable id for this call) a replay of
        a write already recorded charges nothing and returns 0.0. *agent*: the agent whose session spent it, or ""."""
        usd = cost_usd(model, input_tokens, output_tokens, cache_write=cache_write,
                       cache_read=cache_read, cache_write_1h=cache_write_1h, batch=batch)
        with self._write():
            cur = self._conn.execute(
                f"INSERT INTO spend ({_COLS}, request_key, agent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (time.time(), lane, stored_model(model), input_tokens, output_tokens,
                 cache_write, cache_read, min(cache_write_1h, cache_write), int(batch), usd, note, self.scope(),
                 key or None, agent or ""),
            )
        if cur.rowcount == 0:
            logger.info("spend for %s already recorded in the %s lane; not charged again", key, lane)
            return 0.0
        return usd

    def record_usage(self, lane: str, model: str, usage: Any, *, batch: bool = False,
                     note: str = "", key: str | None = None) -> float:
        """Record from an API usage object or dict (Anthropic field names); *key* as in record()."""
        get = usage.get if isinstance(usage, dict) else (lambda k, d=0: getattr(usage, k, d))
        split = get("cache_creation", None) or {}
        write_1h = (split.get("ephemeral_1h_input_tokens") if isinstance(split, dict)
                    else getattr(split, "ephemeral_1h_input_tokens", 0))
        return self.record(
            lane, model, int(get("input_tokens", 0) or 0), int(get("output_tokens", 0) or 0),
            cache_write=int(get("cache_creation_input_tokens", 0) or 0),
            cache_read=int(get("cache_read_input_tokens", 0) or 0),
            cache_write_1h=int(write_1h or 0), batch=batch, note=note, key=key,
        )

    def record_usage_or_refuse(self, lane: str, model: str, usage: Any, *, note: str = "",
                               key: str | None = None) -> float:
        """:meth:`record_usage` after a paid call has returned, never raising: the call is never failed over
        bookkeeping. A failure is logged and stops this ledger instead: every later :meth:`check` refuses, so
        spend the ledger couldn't record never runs on past a cap. Returns the cost, 0.0 when unrecorded."""
        try:
            return self.record_usage(lane, model, usage, note=note, key=key)
        except Exception as exc:  # any failure leaves the spend unrecorded
            logger.exception("spend ledger record failed (%s/%s): refusing further paid calls", lane, model)
            self._unrecorded = f"{lane}/{model}: {type(exc).__name__}"
            return 0.0

    def record_manual(self, lane: str, usd: float, note: str = "", *, key: str | None = None,
                      agent: str = "") -> None:
        """Record a known dollar figure with no token counts; *key* and *agent* as in record()."""
        with self._write():
            self._conn.execute(
                f"INSERT INTO spend ({_COLS}, request_key, agent) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT DO NOTHING",
                (time.time(), lane, "manual", 0, 0, 0, 0, 0, 0, usd, note, self.scope(), key or None, agent or ""),
            )

    @contextlib.contextmanager
    def _write(self) -> Iterator[None]:
        """One write, committed when the block ends and rolled back when it or the commit fails. A failed write left
        open would pin this connection to the ledger as it was then: later caps would miss what others spend."""
        with self._lock:
            try:
                yield
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    # ── reserving ────────────────────────────────────────────────────────────
    def reserve(self, lane: str, amounts: dict[str, float], *, model: str | None = None,
                ttl_s: float = RESERVATION_TTL_S, replace: Sequence[str] = ()) -> None:
        """Hold *amounts* (key → estimated USD) in *lane* until each key is released or *ttl_s* passes.

        Atomic across processes: the check and the insert share one write transaction, so two runners can't
        both fit into the same money. Raises BudgetExceeded, holding nothing, if the sum doesn't fit. A key
        already held (or named in *replace*) is replaced atomically, credited only against the caps its existing
        reservation actually occupies."""
        total = sum(amounts.values())
        if not amounts:
            return
        provider = provider_of(model) if model else "anthropic"
        expires = time.time() + ttl_s
        drop = list(dict.fromkeys([*amounts, *replace]))
        to_delete = [k for k in replace if k not in amounts]
        with self._lock:
            self._conn.commit()  # end any implicit transaction so BEGIN IMMEDIATE can take the write lock
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                left = self.remaining(lane, model, exclude_keys=drop)
                if total > left:
                    raise BudgetExceeded(f"{lane}: ${total:.2f} to reserve, but ${left:.2f} is left after "
                                         f"${self.reserved(lane):.2f} already reserved this budget month")
                if to_delete:
                    self._conn.executemany("DELETE FROM reservation WHERE key = ?", [(k,) for k in to_delete])
                self._conn.executemany(
                    "INSERT OR REPLACE INTO reservation (key, lane, provider, usd, expires_at, profile) "
                    "VALUES (?,?,?,?,?,?)",
                    [(k, lane, provider, float(v), expires, self.scope()) for k, v in amounts.items()])
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    def release(self, keys: list[str] | tuple[str, ...]) -> None:
        """Drop the reservations for *keys* (call once their real cost is recorded, or they won't be sent)."""
        if not keys:
            return
        with self._write():
            self._conn.executemany("DELETE FROM reservation WHERE key = ?", [(k,) for k in keys])

    def held(self, keys: Sequence[str]) -> dict[str, float]:
        """What *keys* hold, those that have run out but were never released included."""
        with self._lock:
            rows = self._conn.execute(f"SELECT key, usd FROM reservation WHERE key IN ({','.join('?' * len(keys))})",
                                      list(keys)).fetchall()
        return {k: float(usd) for k, usd in rows}

    def rename_holds(self, names: dict[str, str]) -> None:
        """Give holds a new key each (old -> new), the money unchanged, so no cap is asked again."""
        with self._write():
            self._conn.executemany("UPDATE OR REPLACE reservation SET key = ? WHERE key = ?",
                                   [(new, old) for old, new in names.items()])

    @contextlib.contextmanager
    def hold(self, lane: str, usd: float, *, model: str | None = None) -> Iterator[str]:
        """Reserve *usd* for one synchronous call, released when the block ends (record the real cost inside)."""
        key = f"hold:{os.getpid()}:{threading.get_ident()}:{uuid.uuid4().hex}"
        self.reserve(lane, {key: usd}, model=model)
        try:
            yield key
        finally:
            self.release([key])

    def reserved(self, lane: str | None = None, *, provider: str | None = None, profile: str | None = None,
                 anthropic_only: bool = False, exclude_keys: Sequence[str] = ()) -> float:
        """USD held by live (unexpired) reservations, narrowed like spent()."""
        q = "SELECT COALESCE(SUM(usd),0) FROM reservation WHERE expires_at > ?"
        args: list[Any] = [time.time()]
        for col, val in (("lane", lane), ("provider", provider), ("profile", profile)):
            if val is not None:
                q += f" AND {col} = ?"
                args.append(val)
        if anthropic_only:
            q += f" AND provider NOT IN ({','.join('?' * len(OUTSIDE_PROVIDERS))})"
            args.extend(OUTSIDE_PROVIDERS)
        if exclude_keys:
            q += f" AND key NOT IN ({','.join('?' * len(exclude_keys))})"
            args.extend(exclude_keys)
        with self._lock:
            return float(self._conn.execute(q, args).fetchone()[0])

    # ── credit readings ──────────────────────────────────────────────────────
    def record_credit(self, provider: str, usd: float, note: str = "", *, ts: float | None = None) -> float:
        """Record a reading of *provider*'s prepaid balance (USD) taken now (or at epoch *ts*); returns its ts."""
        from auditor.providers import BY_ID

        if provider not in BY_ID:
            raise ValueError(f"unknown provider {provider!r}; one of {', '.join(BY_ID)}")
        usd = float(usd)
        if not math.isfinite(usd) or usd < 0:
            raise ValueError("a credit reading is a finite amount of at least $0")
        at = time.time() if ts is None else float(ts)
        with self._write():
            self._conn.execute("INSERT INTO credit_reading (ts, provider, usd, note) VALUES (?,?,?,?)",
                               (at, provider, usd, note.strip()[:200]))
        return at

    def latest_credit(self, provider: str) -> tuple[float, float, str] | None:
        """(ts, usd, note) of *provider*'s latest credit reading, or None when there is none."""
        with self._lock:
            row = self._conn.execute("SELECT ts, usd, note FROM credit_reading WHERE provider = ? "
                                     "ORDER BY ts DESC, rowid DESC LIMIT 1", (provider,)).fetchone()
        return (float(row[0]), float(row[1]), str(row[2] or "")) if row else None

    def all_rows_since(self, ts: float) -> list[tuple[float, str, str, float]]:
        """(ts, model, note, cost_usd) of every profile's rows recorded after *ts*: one account pays for them all."""
        with self._lock:
            return [(float(t), m, n, float(c)) for t, m, n, c in self._conn.execute(
                "SELECT ts, model, COALESCE(note,''), cost_usd FROM spend WHERE ts > ? ORDER BY ts", (ts,))]

    def cost_by_model_after(self, ts: float, *, skip_notes: str = "") -> list[tuple[str, float]]:
        """(model, cost_usd) of :meth:`all_rows_since`'s rows, summed per model; rows whose note starts with
        *skip_notes* are left out."""
        with self._lock:
            return [(m, float(c)) for m, c in self._conn.execute(
                "SELECT model, SUM(cost_usd) FROM spend WHERE ts > ? "
                "AND (? = '' OR substr(COALESCE(note,''), 1, length(?)) != ?) GROUP BY model",
                (ts, skip_notes, skip_notes, skip_notes))]

    # ── querying ─────────────────────────────────────────────────────────────
    def spent_by_agent(self, since: float, until: float | None = None) -> dict[str, dict[str, Any]]:
        """Every profile's rows that name an agent, ``since`` <= ts < ``until``: ``{agent: {usd, rows, by_model}}``.
        Rows with no agent (most lanes, and pack-loop rows from before #501) are left out."""
        q = "SELECT agent, model, COUNT(*), COALESCE(SUM(cost_usd),0) FROM spend WHERE agent != '' AND ts >= ?"
        args: list[Any] = [float(since)]
        if until is not None:
            q += " AND ts < ?"
            args.append(float(until))
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for agent, model, n, usd in self._conn.execute(q + " GROUP BY agent, model", args):
                a = out.setdefault(agent, {"usd": 0.0, "rows": 0, "by_model": {}})
                a["usd"] += float(usd)
                a["rows"] += int(n)
                a["by_model"][model] = round(a["by_model"].get(model, 0.0) + float(usd), 6)
        return out

    def unattributed(self, lane: str, since: float, until: float | None = None) -> float:
        """Every profile's spend in *lane* with no agent named, ``since`` <= ts < ``until``."""
        q, args = "SELECT COALESCE(SUM(cost_usd),0) FROM spend WHERE agent = '' AND lane = ? AND ts >= ?", [lane, since]
        if until is not None:
            q += " AND ts < ?"
            args.append(float(until))
        with self._lock:
            return float(self._conn.execute(q, args).fetchone()[0])

    def totals_by_model(self, since: float, until: float | None = None) -> list[tuple[str, int, int, int, float]]:
        """(model, calls, input_tokens, output_tokens, cost_usd) per model of every profile's rows from epoch *since*
        up to *until* (None = now): one account pays for them all (auditor/provider_spend.py)."""
        q, args = ("SELECT model, COUNT(*), COALESCE(SUM(input_tokens),0), COALESCE(SUM(output_tokens),0), "
                   "COALESCE(SUM(cost_usd),0) FROM spend WHERE ts >= ?"), [float(since)]
        if until is not None:
            q += " AND ts < ?"
            args.append(float(until))
        with self._lock:
            return [(str(m), int(n), int(i), int(o), float(c))
                    for m, n, i, o, c in self._conn.execute(q + " GROUP BY model", args)]

    def _since(self) -> float:
        start = budget_month_start()
        return datetime(start.year, start.month, start.day).timestamp()

    def spent(self, lane: str | None = None, *, profile: str | None = None) -> float:
        """This budget month's spend, in *lane* if given, for one *profile* if given ('' = the default's)."""
        q = "SELECT COALESCE(SUM(cost_usd),0) FROM spend WHERE ts >= ?"
        args: list[Any] = [self._since()]
        if lane:
            q += " AND lane = ?"
            args.append(lane)
        if profile is not None:
            q += " AND profile = ?"
            args.append(profile)
        with self._lock:
            return float(self._conn.execute(q, args).fetchone()[0])

    def mean_output_tokens(self, lane: str, model: str, *, days: float = 30.0, min_rows: int = 200) -> float | None:
        """Mean output tokens (thinking included) per call of *lane*'s calls to *model* in the last *days*,
        or None below *min_rows* calls: an estimate from what the calls really cost, not an assumed figure."""
        q = "SELECT COUNT(*), AVG(output_tokens) FROM spend WHERE lane = ? AND model = ? AND ts >= ?"
        with self._lock:
            n, mean = self._conn.execute(q, (lane, model, time.time() - days * 86400)).fetchone()
        return float(mean) if n and n >= min_rows and mean is not None else None

    def spent_by_provider(self, lane: str | None = None) -> dict[str, float]:
        """Spend this budget month per outside provider, plus ``total``: everything else, which the
        total cap counts."""
        q = "SELECT model, COALESCE(SUM(cost_usd),0) FROM spend WHERE ts >= ?"
        args: list[Any] = [self._since()]
        if lane:
            q += " AND lane = ?"
            args.append(lane)
        with self._lock:
            rows = self._conn.execute(q + " GROUP BY model", args).fetchall()
        out = {p: 0.0 for p in OUTSIDE_PROVIDERS} | {"total": 0.0}
        for model, usd in rows:
            pid = provider_of(model)
            out[pid if pid in OUTSIDE_PROVIDERS else "total"] += float(usd)
        return out

    def spent_toward_total(self) -> float:
        """What the total cap counts: this month's spend on anything but an outside provider."""
        return self.spent_by_provider()["total"]

    def provider_caps(self) -> dict[str, float | None]:
        return limits.provider_caps()

    def caps(self) -> dict[str, float | None]:
        return {"total": limits.usd("spend.total_usd"), **limits.lane_caps()}

    def profile_cap(self) -> float | None:
        """The active audit profile's monthly cap (profile.yaml ``budget_usd``); None for the default profile."""
        from auditor.profile import active

        p = active()
        return p.budget_usd if p is not None else None

    def spent_by_profile(self) -> dict[str, float]:
        """This budget month's spend per profile, every lane and provider ('default' for the default's)."""
        with self._lock:
            rows = self._conn.execute("SELECT profile, COALESCE(SUM(cost_usd),0) FROM spend WHERE ts >= ? "
                                      "GROUP BY profile", (self._since(),)).fetchall()
        return {(p or "default"): round(float(usd), 4) for p, usd in rows}

    def remaining(self, lane: str | None, model: str | None = None, *, exclude_keys: Sequence[str] = ()) -> float:
        """USD left for a call in *lane*, after live reservations: the tighter of the lane's cap (this profile's spend in it) and, for an
        outside provider's *model*, that provider's cap, else the total cap; in an audit profile, also its own cap.
        No model means Anthropic; no lane, that no lane's cap counts."""
        caps = self.caps()
        scope = self.scope()
        provider = provider_of(model) if model else "anthropic"
        left = []
        if provider in OUTSIDE_PROVIDERS:
            cap = self.provider_caps()[provider]
            if cap is not None:
                left.append(cap - self.spent_by_provider()[provider]
                            - self.reserved(provider=provider, exclude_keys=exclude_keys))
        elif (total := caps.get("total")) is not None:
            left.append(total - self.spent_toward_total()
                        - self.reserved(anthropic_only=True, exclude_keys=exclude_keys))
        if lane is not None and (lane_cap := caps.get(lane)) is not None:
            left.append(lane_cap - self.spent(lane, profile=scope)
                        - self.reserved(lane, profile=scope, exclude_keys=exclude_keys))
        pcap = self.profile_cap()
        if pcap is not None:
            left.append(pcap - self.spent(profile=scope)
                        - self.reserved(profile=scope, exclude_keys=exclude_keys))
        return min(left) if left else float("inf")

    def check(self, lane: str, model: str | None = None) -> None:
        if self._unrecorded:
            raise BudgetExceeded(f"the spend ledger couldn't record a paid call ({self._unrecorded}): refusing "
                                 f"lane '{lane}' for the rest of this process (fix the ledger, then restart)")
        if self.remaining(lane, model) <= 0:
            by = self.spent_by_provider()
            scope = self.scope()
            prof = (f"; profile {scope} ${self.spent(profile=scope):.2f} of ${self.profile_cap():.2f}"
                    if scope else "")
            raise BudgetExceeded(
                f"monthly budget reached for lane '{lane}'{f' ({model})' if model else ''} "
                f"(lane ${self.spent(lane, profile=scope):.2f}, total ${by['total']:.2f}{prof}; "
                f"caps {self.caps()}, providers {self.provider_caps()})"
            )

    def rows_since(self, ts: float, *, every_profile: bool = False) -> list[tuple]:
        """(ts, lane, model, note, input_tokens, output_tokens, batch, cost_usd) rows since ts: this profile's, or
        *every_profile*'s, which is what the total and provider caps count."""
        with self._lock:
            return self._conn.execute(
                "SELECT ts, lane, model, COALESCE(note,''), input_tokens, output_tokens, batch, cost_usd "
                "FROM spend WHERE ts >= ? AND (? OR profile = ?) ORDER BY ts",
                (ts, every_profile, self.scope()),
            ).fetchall()

    def usage_buckets(self, ts: float) -> list[tuple]:
        """Every profile's rows since ts, summed per 15 minutes, profile, lane, model, note and batch, for the usage
        page: (first ts, lane, model, note, input_tokens, output_tokens, batch, cost_usd, calls, last ts, profile).

        The first eight fields are :meth:`rows_since`'s, but one tuple is *calls* rows and the times are whole seconds
        (rounded down). In order of the first call. A bucket lies within one local hour and one local day, so its first
        ts dates every row in it: UTC offsets are whole quarter hours. (A whole-hour bucket would cross midnight where
        the offset is a half hour.) The buckets come back as one JSON value because sqlite3 gives up the interpreter
        lock at every row it fetches: beside a busy thread, thousands of rows each wait milliseconds for it."""
        with self._lock:
            (buckets,) = self._conn.execute(
                "SELECT json_group_array(json_array(CAST(first_ts AS INTEGER), lane, model, label, tin, tout, batch, "
                "usd, calls, CAST(last_ts AS INTEGER), profile)) FROM ("
                "SELECT MIN(ts) AS first_ts, lane, model, COALESCE(note,'') AS label, SUM(input_tokens) AS tin, "
                "SUM(output_tokens) AS tout, batch, SUM(cost_usd) AS usd, COUNT(*) AS calls, MAX(ts) AS last_ts, "
                "profile FROM spend WHERE ts >= ? "
                "GROUP BY CAST(ts AS INTEGER) / 900, profile, lane, model, label, batch ORDER BY first_ts, MIN(rowid))",
                (ts,),
            ).fetchone()
        return [tuple(b) for b in json.loads(buckets)]

    def lane_costs(self, lane: str, since: float, until: float) -> list[tuple[str | None, float]]:
        """(request key, USD) of *lane*'s rows in [since, until), this profile's. A synchronous call may have no key."""
        with self._lock:
            return self._conn.execute(
                "SELECT request_key, cost_usd FROM spend WHERE lane = ? AND ts >= ? AND ts < ? AND profile = ?",
                (lane, since, until, self.scope())).fetchall()

    def summary(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT lane, model, COUNT(*), SUM(input_tokens), SUM(output_tokens), SUM(cost_usd), "
                "SUM(cache_write), SUM(cache_read), SUM(cache_write_1h) "
                "FROM spend WHERE ts >= ? AND profile = ? GROUP BY lane, model ORDER BY SUM(cost_usd) DESC",
                (self._since(), self.scope()),
            ).fetchall()
        caps = self.caps()
        scope = self.scope()
        pcap = self.profile_cap()

        def left(lane: str) -> float | None:  # None = uncapped (inf is not valid JSON)
            r = self.remaining(lane)
            return round(r, 4) if math.isfinite(r) else None

        lanes = sorted({r[0] for r in rows} | set(DEFAULT_LANE_CAPS))
        return {
            "month_start": budget_month_start().isoformat(),
            "total_spent": round(self.spent_toward_total(), 4),
            "providers": {pid: {"spent": round(v, 4), "cap": self.provider_caps()[pid]}
                          for pid, v in self.spent_by_provider().items() if pid != "total"},
            "total_cap": caps["total"],
            # lanes and by_model: this profile's rows (the default's without one); total: everyone's
            "profile": scope or "default",
            **({"profile_cap": {"spent": round(self.spent(profile=scope), 4), "cap": pcap,
                                "remaining": round(pcap - self.spent(profile=scope), 4)}} if pcap is not None else {}),
            "by_profile": self.spent_by_profile(),
            "lanes": {
                lane: {"spent": round(self.spent(lane, profile=scope), 4), "cap": caps.get(lane),
                       "reserved": round(self.reserved(lane, profile=scope), 4), "remaining": left(lane)}
                for lane in lanes
            },
            "by_model": [
                {"lane": r[0], "model": r[1], "calls": r[2], "input_tokens": r[3],
                 "output_tokens": r[4], "cache_write": r[6], "cache_read": r[7], "cache_write_1h": r[8],
                 "cache_hit_rate": _hit_rate(r[3], r[6], r[7]), "cost": round(r[5], 4)}
                for r in rows
            ],
        }


def spent_matching(*, lanes: list[str] | tuple[str, ...] = (), note_prefix: str = "", since: float,
                   until: float | None = None, profile: str = "", path: str | Path | None = None) -> float | None:
    """USD the ledger recorded for one *profile* ('' = the default's) in *lanes* (any of them) and/or with a note
    starting *note_prefix*, from *since* up to *until* (epoch seconds; None = up to now).

    Read-only: the ledger is opened ``mode=ro`` and never created or migrated. None when it can't be read, so a
    missing ledger never reads as $0 (the harness change log, #223, prices changes with this)."""
    if not lanes and not note_prefix:
        raise ValueError("name a lane or a note prefix: the whole ledger is not one change's cost")
    db = Path(path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH)
    if not db.is_file():
        return None
    q = "SELECT COALESCE(SUM(cost_usd),0) FROM spend WHERE ts >= ?"
    args: list[Any] = [float(since)]
    if until is not None:
        q += " AND ts < ?"
        args.append(float(until))
    if lanes:
        q += f" AND lane IN ({','.join('?' * len(lanes))})"
        args.extend(lanes)
    if note_prefix:
        q += " AND substr(note, 1, ?) = ?"
        args.extend([len(note_prefix), note_prefix])
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        logger.warning("spend ledger %s unreadable: %s", db, exc)
        return None
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
        if not cols:
            return None
        if "profile" in cols:
            q += " AND profile = ?"
            args.append(profile)
        elif profile:  # a ledger from before profiles holds only the default's spend
            return 0.0
        return float(conn.execute(q, args).fetchone()[0])
    except sqlite3.Error as exc:
        logger.warning("spend ledger %s unreadable: %s", db, exc)
        return None
    finally:
        conn.close()


_COLS = ("ts, lane, model, input_tokens, output_tokens, cache_write, cache_read, cache_write_1h, batch, cost_usd, "
         "note, profile")


def _hit_rate(uncached: int | None, write: int | None, read: int | None) -> float | None:
    """Share of prompt tokens served from the cache: read / (uncached + written + read). None with no input."""
    total = (uncached or 0) + (write or 0) + (read or 0)
    return round((read or 0) / total, 4) if total else None
_LEDGER: SpendLedger | None = None
_LEDGER_LOCK = threading.Lock()


def get_ledger() -> SpendLedger:
    global _LEDGER
    with _LEDGER_LOCK:
        if _LEDGER is None or str(_LEDGER.path) != os.getenv("AI_AUDIT_SPEND_DB", str(_LEDGER.path)):
            _LEDGER = SpendLedger()
        return _LEDGER
