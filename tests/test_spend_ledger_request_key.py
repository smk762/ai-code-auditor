"""pack-ai-code-auditor-11b43512e9: the spend ledger's idempotency key (``request_key``).

A process that crashes between its ledger write and saving its own state writes again on the next run; with the
provider's stable id as the key, that replay records nothing. Writes without a key record every time, as before."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import auditor.batch_review as br
from auditor.llm_cache import ReviewCache
from auditor.spend_ledger import SpendLedger
from wiki import batch as wiki_batch
from wiki.batch import Runner

USAGE = {"input_tokens": 1_000, "output_tokens": 500}


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SpendLedger:
    path = tmp_path / "spend.db"
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(path))
    for k in ("AI_AUDIT_BUDGET_TOTAL_USD", "AI_AUDIT_BUDGET_WIKI_USD", "AI_AUDIT_BUDGET_AUDIT_BATCH_USD",
              "AI_AUDIT_BUDGET_RESET_DAY"):
        monkeypatch.delenv(k, raising=False)
    led = SpendLedger(path)
    for mod in (wiki_batch, br):
        monkeypatch.setattr(mod, "get_ledger", lambda: led)
    return led


def _rows(led: SpendLedger) -> int:
    return led._conn.execute("SELECT COUNT(*) FROM spend").fetchone()[0]


def test_a_replayed_key_is_recorded_once_and_charges_nothing(ledger: SpendLedger) -> None:
    usd = ledger.record_usage("wiki", "claude-opus-5-5", USAGE, batch=True, key="batch:b1:c1")
    assert usd > 0
    assert ledger.record_usage("wiki", "claude-opus-5-5", USAGE, batch=True, key="batch:b1:c1") == 0.0
    assert _rows(ledger) == 1
    assert ledger.spent("wiki") == pytest.approx(usd)


def test_a_write_without_a_key_still_records_every_time(ledger: SpendLedger) -> None:
    ledger.record_usage("wiki", "claude-opus-5-5", USAGE)
    ledger.record_usage("wiki", "claude-opus-5-5", USAGE, key="")
    ledger.record_manual("wiki", 1.0)
    assert _rows(ledger) == 3


# ── wiki/batch.py harvest ───────────────────────────────────────────────────
def _entry(cid: str) -> SimpleNamespace:
    msg = SimpleNamespace(id=f"msg_{cid}", model="claude-opus-5-5", stop_reason="end_turn", usage=dict(USAGE),
                          content=[SimpleNamespace(type="text", text="ok")])
    return SimpleNamespace(custom_id=cid, result=SimpleNamespace(type="succeeded", message=msg))


class _Batches:
    def __init__(self, entries: list[SimpleNamespace]) -> None:
        self.entries = entries

    def retrieve(self, batch_id: str) -> SimpleNamespace:
        return SimpleNamespace(processing_status="ended", request_counts=SimpleNamespace(processing=0))

    def results(self, batch_id: str):
        yield from self.entries


def test_a_harvest_replayed_after_a_crash_between_ledger_write_and_save_records_once(
        ledger: SpendLedger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = SimpleNamespace(messages=SimpleNamespace(batches=_Batches([_entry("c1"), _entry("c2")])))
    runner = Runner(tmp_path / "out", client=client, poll_s=0)
    runner._update_state(lambda batches: batches.__setitem__("msgbatch_1", {"notes": {"c1": "wiki:r", "c2": "wiki:r"}}))
    real_store = Runner._store

    def crash_on_paid(self, r):  # the store that clears ``unpaid`` dies: the ledger already has the charge
        if r.custom_id == "c1" and r.unpaid is None and r.error is None:
            raise OSError("disk full")
        return real_store(self, r)

    monkeypatch.setattr(Runner, "_store", crash_on_paid)
    with pytest.raises(OSError):
        runner.harvest_pending()
    assert _rows(ledger) == 1
    assert runner._stored("c1").unpaid  # on disk it still reads as owed
    monkeypatch.setattr(Runner, "_store", real_store)

    assert runner.harvest_pending() == 1  # the rerun harvests the same batch again
    assert _rows(ledger) == 2  # c1 once, c2 once
    keys = {k for (k,) in ledger._conn.execute("SELECT request_key FROM spend")}
    assert keys == {"batch:msgbatch_1:c1", "batch:msgbatch_1:c2"}
    assert runner._stored("c1").unpaid is None
    assert runner.in_flight() == set()


def test_a_sync_reply_is_keyed_by_its_message_id(ledger: SpendLedger, tmp_path: Path) -> None:
    msg = _entry("c1").result.message

    class _Stream:
        def __enter__(self):
            return SimpleNamespace(get_final_message=lambda: msg)

        def __exit__(self, *exc):
            return False

    client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **params: _Stream()))
    runner = Runner(tmp_path / "out", client=client, mode="sync")
    runner._run_sync("s", [wiki_batch.Request("c1", {}, 0.01, "wiki:r")], wiki_batch.StageStats())
    assert [k for (k,) in ledger._conn.execute("SELECT request_key FROM spend")] == ["msg:msg_c1"]
    stored = runner._stored("c1")
    stored.unpaid = {"model": msg.model, "usage": dict(USAGE), "batch": False, "note": "wiki:r", "key": "msg:msg_c1"}
    runner._store(stored)  # as if the store after the ledger write had been lost
    assert runner._settle(runner._stored("c1")) == 0.0
    assert _rows(ledger) == 1


# ── batch_review harvest (audit_batch lane) ─────────────────────────────────
def test_a_review_harvest_replayed_after_a_crash_before_marking_records_once(
        ledger: SpendLedger, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = ReviewCache(tmp_path / "c.db")
    cache.add_batch("b1", "claude-haiku-5-5")
    entry = _entry("k1")
    entry.result.message.content[0].text = "[]"
    client = SimpleNamespace(messages=SimpleNamespace(batches=_Batches([entry])))
    real_mark = cache.mark_result_harvested
    monkeypatch.setattr(cache, "mark_result_harvested", lambda *a: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        br._harvest(client, cache, "b1", {}, "claude-haiku-5-5", br.BatchStats(), 0, 10)
    monkeypatch.setattr(cache, "mark_result_harvested", real_mark)
    assert br._harvest(client, cache, "b1", {}, "claude-haiku-5-5", br.BatchStats(), 0, 10)
    assert _rows(ledger) == 1


# ── migration ───────────────────────────────────────────────────────────────
OLD_SCHEMA = ("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, "
              "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
              "cache_write INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0, "
              "batch INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL, note TEXT DEFAULT '', "
              "profile TEXT NOT NULL DEFAULT '', cache_write_1h INTEGER NOT NULL DEFAULT 0)")


def _old_ledger(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")  # persistent: every ledger SpendLedger ever opened is in WAL mode
    conn.execute(OLD_SCHEMA)
    conn.executemany("INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd) "
                     "VALUES (strftime('%s','now'), 'wiki', 'claude-opus-5-5', 1, 1, ?)", [(0.5,), (0.5,)])
    conn.commit()
    conn.close()


def test_an_old_ledger_gains_the_key_and_keeps_its_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "spend.db"
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(path))
    _old_ledger(path)
    led = SpendLedger(path)
    SpendLedger(path)  # a second open migrates nothing and raises nothing
    assert "request_key" in {r[1] for r in led._conn.execute("PRAGMA table_info(spend)")}
    assert led.spent("wiki") == pytest.approx(1.0)  # the old rows (key NULL) don't collide with each other
    led.record_usage("wiki", "claude-opus-5-5", USAGE, key="k")
    led.record_usage("wiki", "claude-opus-5-5", USAGE, key="k")
    assert _rows(led) == 3


def test_two_processes_migrating_an_old_ledger_at_once_both_start(tmp_path: Path) -> None:
    path = tmp_path / "spend.db"
    _old_ledger(path)
    errors: list[BaseException] = []
    start = threading.Barrier(4)

    def open_it() -> None:
        try:
            start.wait()
            SpendLedger(path)
        except BaseException as exc:  # noqa: BLE001 — reported below
            errors.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    names = {r[1] for r in sqlite3.connect(path).execute("PRAGMA index_list(spend)")}
    assert "spend_request_key" in names
