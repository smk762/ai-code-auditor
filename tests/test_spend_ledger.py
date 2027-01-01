from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from auditor.spend_ledger import (
    BudgetExceeded,
    SpendLedger,
    budget_month_start,
    cost_usd,
    get_ledger,
)


@pytest.fixture
def ledger_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "spend.db"
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(path))
    return path


def test_cost_math() -> None:
    assert cost_usd("claude-opus-5-5", 1_000_000, 0) == pytest.approx(4.0)
    assert cost_usd("anthropic/claude-opus-5-5", 0, 1_000_000, batch=True) == pytest.approx(10.0)
    assert cost_usd("claude-haiku-5-5", 0, 0, cache_read=1_000_000) == pytest.approx(0.01)


def test_budget_month_start_respects_reset_day() -> None:
    assert budget_month_start(date(2026, 11, 13), reset_day=27) == date(2026, 10, 27)
    assert budget_month_start(date(2026, 11, 27), reset_day=27) == date(2026, 11, 27)
    assert budget_month_start(date(2026, 1, 5), reset_day=27) == date(2025, 12, 27)
    assert budget_month_start(date(2026, 11, 13), reset_day=1) == date(2026, 11, 1)


def test_lane_and_total_caps(ledger_env: Path, monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.lanes.audit_usd": 1.00})
    set_limits({"spend.total_usd": 5.00})
    led = SpendLedger(ledger_env)
    led.record("audit", "claude-haiku-5-5", 0, 2_000_000)  # $1.00
    with pytest.raises(BudgetExceeded):
        led.check("audit")
    led.check("conductor")  # other lane still fine
    led.record_manual("eval", 4.5)
    with pytest.raises(BudgetExceeded):
        led.check("conductor")  # total cap now hit
    s = led.summary()
    assert s["total_spent"] == pytest.approx(5.5)
    assert s["lanes"]["audit"]["remaining"] < 0


def test_conductor_records_usage_and_enforces_budget(ledger_env: Path, monkeypatch: pytest.MonkeyPatch,
                                                     set_limits) -> None:
    import sys

    import conductor.llm as cl

    monkeypatch.setitem(sys.modules, "litellm", None)  # requests path
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    set_limits({"spend.lanes.conductor_usd": 0.05})

    class Resp:
        ok = True

        def json(self) -> dict[str, Any]:
            return {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                    "usage": {"input_tokens": 10_000, "output_tokens": 1_000}}

    import requests

    monkeypatch.setattr(requests, "post", lambda *a, **kw: Resp())
    assert cl.completion([{"role": "user", "content": "hi"}], model="anthropic/claude-opus-5-5") == "ok"
    led = get_ledger()
    assert led.spent("conductor") == pytest.approx((10_000 * 4 + 1_000 * 20) / 1e6)  # $0.06
    with pytest.raises(BudgetExceeded):
        cl.completion([{"role": "user", "content": "hi"}], model="anthropic/claude-opus-5-5")


def test_batch_prefetch_trims_to_budget(ledger_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                        set_limits) -> None:
    import auditor.batch_review as br
    from auditor.config import RepoConfig
    from auditor.contracts import CodeUnit

    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AI_AUDIT_LLM_MODEL", "claude-opus-5-5")
    units = [
        CodeUnit(id=f"u{i}", repo="r", file_path="r/a.py", symbol=f"s{i}", kind="function",
                 language="python", start_line=1, end_line=2,
                 raw_text=("def check_auth(token):\n" if i == 3 else "def f():\n") + "    x = 1\n" * 50)
        for i in range(5)
    ]
    monkeypatch.setattr(br, "resolve_scan_root", lambda repo: Path("/tmp"))
    monkeypatch.setattr(br, "scan_repo", lambda repo: ["/tmp/a.py"])
    monkeypatch.setattr(br, "extract_code_units", lambda name, f: units)
    monkeypatch.setattr(br, "build_repo_briefing", lambda name, root: "")
    probe = br.LLMClient()
    prompt = "".join(b["text"] for b in probe.build_prompt_blocks(units[0], repo_path="/tmp", ttl="1h"))
    one = br.estimate_usd("claude-opus-5-5", prompt, br.output_tokens("claude-opus-5-5"))
    set_limits({"spend.lanes.audit_batch_usd": one * 2.5})

    stats = br.prefetch_reviews([RepoConfig(name="r", path="/tmp")], dry_run=True)
    assert stats.candidates == 5
    assert 1 <= stats.candidates - stats.deferred_for_budget < 5
    assert stats.estimated_usd <= one * 2.5


def test_cache_only_never_calls_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor.config import ModelProviderConfig
    from auditor.contracts import CodeUnit
    from auditor.llm_client import LLMClient

    monkeypatch.setenv("AI_AUDIT_LLM_CACHE", "1")
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setenv("AI_AUDIT_LLM_CACHE_ONLY", "1")
    c = LLMClient(provider_config=ModelProviderConfig(provider="anthropic", model="claude-opus-5-5", endpoint=""))
    monkeypatch.setattr(c, "generate", lambda p, **kw: pytest.fail("cache-only must not call the model"))
    u = CodeUnit(id="u", repo="r", file_path="r/a.py", symbol="f", kind="function", language="python",
                 start_line=1, end_line=1, raw_text="def f(): pass")
    assert c.analyze_code(u) == [] and c.cache_misses == 1
    _ = SimpleNamespace  # keep import used


def test_unpriced_model_is_charged_the_dearest_rate_not_zero() -> None:
    dearest = cost_usd("claude-fable-5-2", 1_000_000, 1_000_000)
    assert cost_usd("claude-unknown-9", 1_000_000, 1_000_000) == pytest.approx(dearest)
    assert cost_usd("", 0, 1_000_000) > 0
    # dated ids price as their base model; local models really are free
    assert cost_usd("claude-opus-5-5-20261101", 1_000_000, 0) == pytest.approx(4.0)
    assert cost_usd("ollama/qwen2.5-coder:32b", 1_000_000, 1_000_000) == 0.0


def test_summary_is_strict_json_with_caps_disabled(ledger_env: Path, monkeypatch: pytest.MonkeyPatch,
                                                   set_limits) -> None:
    import json

    set_limits({"spend.total_usd": None})
    set_limits({"spend.lanes.audit_usd": None})
    s = SpendLedger(ledger_env).summary()
    assert s["lanes"]["audit"]["remaining"] is None
    json.dumps(s, allow_nan=False)


def test_a_spent_claude_budget_leaves_outside_providers_their_own_caps(monkeypatch: pytest.MonkeyPatch,
                                                                       set_limits) -> None:
    from auditor.spend_ledger import BudgetExceeded

    monkeypatch.delenv("AI_AUDIT_FREE_TIER_PROVIDERS", raising=False)
    set_limits({"spend.total_usd": 1})
    led = get_ledger()
    led.record("audit", "claude-opus-5-5", 0, 100_000)                  # $2: total cap spent
    with pytest.raises(BudgetExceeded):
        led.check("eval")                                                 # Claude: refused
    led.check("eval", "gemini/gemini-3.8-flash")                          # Gemini: its own $10 cap
    assert led.spent_toward_total() == pytest.approx(2.0)

    gemini = cost_usd("gemini-3.8-flash", 0, 3_000_000)                  # its price doubles on 2027-01-01
    assert gemini > 10
    led.record("eval", "gemini-3.8-flash", 0, 3_000_000)
    with pytest.raises(BudgetExceeded):
        led.check("eval", "gemini/gemini-3.8-flash")
    led.check("eval", "xai/grok-4.7")                                     # xAI untouched
    assert led.spent_toward_total() == pytest.approx(2.0)                 # outside spend isn't total
    assert led.spent_by_provider()["gemini"] == pytest.approx(gemini)

    set_limits({"spend.providers.xai_usd": None})                     # null = no provider cap
    set_limits({"spend.lanes.classes_usd": 1})
    led.record("classes", "gemini-3.8-flash", 0, 300_000)                # over $1 in the classes lane
    with pytest.raises(BudgetExceeded):                                   # a lane cap counts every provider
        led.check("classes", "xai/grok-4.7")


def test_the_scan_estimate_uses_the_output_its_calls_really_produce(ledger_env: Path) -> None:
    """The prefetch's budget fit used an assumed 700 output tokens per Opus review against a measured 237, so
    it priced every night at about twice its cost and deferred units it could afford."""
    from auditor import batch_review as br

    ledger = get_ledger()
    assert br.output_tokens("claude-opus-5-5", ledger) == br.EST_OUTPUT_TOKENS["claude-opus-5-5"]  # nothing measured
    for _ in range(199):
        ledger.record(br.LANE, "claude-opus-5-5", 2000, 400, batch=True)
    assert br.output_tokens("claude-opus-5-5", ledger) == br.EST_OUTPUT_TOKENS["claude-opus-5-5"]  # below 200 calls
    ledger.record(br.LANE, "claude-opus-5-5", 2000, 400, batch=True)
    assert br.output_tokens("claude-opus-5-5", ledger) == 400
    assert ledger.mean_output_tokens("audit", "claude-opus-5-5") is None  # another lane's calls don't count
    est = br.estimate_usd("claude-opus-5-5", "x" * int(2000 * br.CHARS_PER_TOKEN), 400)
    assert est == pytest.approx(cost_usd("claude-opus-5-5", 2000, 400, batch=True), rel=0.01)


def test_the_fallback_estimate_is_within_a_quarter_of_what_a_review_costs() -> None:
    from auditor import batch_review as br

    # The nightly scan's mean Opus review, 2026-11-13..12-03: 2,227 input tokens (664 of them cache reads at a
    # tenth of the price) and 237 output, about $0.0056 at batch rates.
    real = cost_usd("claude-opus-5-5", 1563, 237, batch=True) + 664 * 0.2 / 1e6
    est = br.estimate_usd("claude-opus-5-5", "x" * int(2227 * br.CHARS_PER_TOKEN))
    assert abs(est - real) / real < 0.25, (est, real)


def test_reserved_money_is_spent_for_every_process_until_released(ledger_env: Path,
                                                                 monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    """#411: a batch is charged only at harvest; its reservation keeps a second process from spending the same
    money meanwhile, and a re-reservation of the same key is not counted twice."""
    set_limits({"spend.lanes.wiki_usd": 2.00})
    a, b = SpendLedger(ledger_env), SpendLedger(ledger_env)  # two processes on one ledger
    a.reserve("wiki", {"req-1": 1.5})
    assert b.remaining("wiki") == pytest.approx(0.5)
    with pytest.raises(BudgetExceeded):
        b.reserve("wiki", {"req-2": 1.0})
    assert b.reserved("wiki") == pytest.approx(1.5)  # the refused reservation held nothing
    a.reserve("wiki", {"req-1": 1.5})  # a rerun re-reserving its own request
    assert b.remaining("wiki") == pytest.approx(0.5)

    a.record("wiki", "claude-haiku-5-5", 0, 2_000_000, note="req-1")  # harvested: $1.00 real cost
    a.release(["req-1"])
    assert b.remaining("wiki") == pytest.approx(1.0)
    assert b.summary()["lanes"]["wiki"]["reserved"] == 0


def test_a_reservation_also_holds_the_total_cap_and_lapses(ledger_env: Path,
                                                          monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"spend.total_usd": 3.00})
    led = SpendLedger(ledger_env)
    led.reserve("wiki", {"k": 2.5})
    assert led.remaining("conductor") == pytest.approx(0.5)  # another lane, same total
    led.reserve("wiki", {"old": 0.4}, ttl_s=-1)  # a dead process's reservation, already expired
    assert led.remaining("conductor") == pytest.approx(0.5)


def test_hold_releases_after_the_call_even_when_it_fails(ledger_env: Path) -> None:
    led = SpendLedger(ledger_env)
    with pytest.raises(RuntimeError), led.hold("audit", 1.0):
        assert led.reserved("audit") == pytest.approx(1.0)
        raise RuntimeError("call failed")
    assert led.reserved("audit") == 0

def test_a_rows_cost_rebuilds_from_its_columns_and_the_summary_shows_cache(ledger_env: Path) -> None:
    """#413: the 1-hour cache write is stored, so cost_usd() on a row's columns gives its recorded cost back,
    and summary() sums cache writes and reads so hit rates are visible in `ai-audit budget`."""
    import sqlite3

    led = SpendLedger(ledger_env)
    usage = {"input_tokens": 1_000, "output_tokens": 500, "cache_creation_input_tokens": 4_000,
             "cache_read_input_tokens": 15_000, "cache_creation": {"ephemeral_1h_input_tokens": 3_000}}
    usd = led.record_usage("wiki", "claude-opus-5-5", usage, batch=True)
    row = sqlite3.connect(ledger_env).execute(
        "SELECT model, input_tokens, output_tokens, cache_write, cache_read, cache_write_1h, batch, cost_usd "
        "FROM spend").fetchone()
    model, i, o, w, r, w1h, batch, stored = row
    assert w1h == 3_000
    assert cost_usd(model, i, o, cache_write=w, cache_read=r, cache_write_1h=w1h, batch=bool(batch)) \
        == pytest.approx(stored) == pytest.approx(usd)

    m = led.summary()["by_model"][0]
    assert (m["cache_write"], m["cache_read"], m["cache_write_1h"]) == (4_000, 15_000, 3_000)
    assert m["cache_hit_rate"] == pytest.approx(15_000 / 20_000)


def test_a_ledger_from_before_cache_write_1h_gains_the_column(ledger_env: Path) -> None:
    import sqlite3

    conn = sqlite3.connect(ledger_env)
    conn.execute("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, "
                 "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
                 "cache_write INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0, "
                 "batch INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL, note TEXT DEFAULT '', "
                 "profile TEXT NOT NULL DEFAULT '')")
    conn.execute("INSERT INTO spend VALUES (strftime('%s','now'), 'audit', 'claude-haiku-5-5', 10, 10, 0, 0, 0, "
                 "0.5, '', '')")
    conn.commit()
    led = SpendLedger(ledger_env)
    led.record_manual("audit", 1.0)
    m = {r["model"]: r for r in led.summary()["by_model"]}
    assert m["claude-haiku-5-5"]["cache_write_1h"] == 0
    assert m["claude-haiku-5-5"]["cache_hit_rate"] == 0
    assert m["manual"]["cache_hit_rate"] is None


def test_a_column_another_process_added_first_does_not_crash_the_start(ledger_env: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-117cd71f17: two processes opening an old ledger both saw the column missing; the second
    ALTER TABLE raised 'duplicate column name'."""
    import sqlite3

    SpendLedger(ledger_env)  # the columns exist now, as if another process had just migrated
    real = sqlite3.connect

    class Stale:  # this process read PRAGMA table_info before the other one's ALTER landed
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *args):
            return iter(()) if sql.startswith("PRAGMA table_info") else self._c.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._c, name)

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: Stale(real(*a, **kw)))
    SpendLedger(ledger_env)


def test_a_paid_call_the_ledger_cant_record_stops_later_calls(ledger_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-0048e93daa: a failed record cost 0.0 and the cap stopped seeing the spend
    from conductor import llm

    led = SpendLedger(ledger_env)
    monkeypatch.setattr(llm, "get_ledger", lambda: led)

    def broken(*a: Any, **k: Any) -> float:
        raise OSError("disk full")

    monkeypatch.setattr(led, "record", broken)
    reply = SimpleNamespace(usage={"input_tokens": 1000, "output_tokens": 100})
    client = SimpleNamespace(messages=SimpleNamespace(create=lambda **k: reply))
    resp, cost = llm.tool_turn(client, model="claude-opus-5-5", system="s", messages=[], tools=[], lane="hunt")
    assert resp is reply and cost == 0.0  # the paid call itself still returns
    with pytest.raises(BudgetExceeded, match="couldn't record"):
        led.check("hunt")
    with pytest.raises(BudgetExceeded):  # the next turn is refused before it is sent
        llm.tool_turn(client, model="claude-opus-5-5", system="s", messages=[], tools=[], lane="hunt")


def test_reserve_does_not_credit_held_usd_from_another_lane_or_provider(ledger_env: Path, set_limits) -> None:
    """pack-ai-code-auditor-0f461f291f: replacing a key must credit only the caps its old hold occupied."""
    set_limits({
        "spend.total_usd": 10.0,
        "spend.lanes.wiki_usd": 5.0,
        "spend.lanes.audit_usd": 1.0,
        "spend.lanes.classes_usd": 5.0,
        "spend.providers.xai_usd": 0.5,
    })
    led = SpendLedger(ledger_env)
    # Cross-lane: key held in wiki ($1.50) must not inflate audit's $1.00 lane cap
    led.reserve("wiki", {"k1": 1.50})
    with pytest.raises(BudgetExceeded):
        led.reserve("audit", {"k1": 1.50})
    # Same-lane replacement still fits without double-counting
    led.reserve("wiki", {"k1": 4.50})
    assert led.reserved("wiki") == pytest.approx(4.50)
    # Cross-provider: key held under anthropic ($1.00) must not inflate xai's $0.50 provider cap
    led.reserve("classes", {"k2": 1.00}, model="claude-haiku-5-5")
    with pytest.raises(BudgetExceeded):
        led.reserve("classes", {"k2": 0.80}, model="grok-4.7")


@pytest.mark.parametrize("write", [
    lambda led: led.record("audit", "claude-opus-5-5", 1000, 1000),
    lambda led: led.record_manual("audit", 1.0),
    lambda led: led.release(["k"]),
    lambda led: led.rename_holds({"k": "k2"}),
    lambda led: led.record_credit("anthropic", 5.0),
], ids=["record", "record_manual", "release", "rename_holds", "record_credit"])
def test_a_failed_write_never_hides_what_another_process_spends_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: Any,
) -> None:
    """A write that found the ledger locked left its transaction open: every later read in it saw the old spend."""
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, **{**kw, "timeout": 0.05}))
    path = tmp_path / "spend.db"
    ours, theirs = SpendLedger(path), SpendLedger(path)
    lock = connect(path, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        write(ours)
    assert ours.spent() == 0
    lock.execute("ROLLBACK")
    lock.close()
    theirs.record_manual("audit", 50.0)
    assert ours.spent() == 50.0
    write(ours)  # and it can write again
