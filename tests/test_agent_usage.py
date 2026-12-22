"""Usage per agent (#501): each count from fixture records, the window boundaries, shared-token calls kept apart from
agents, and pack-loop spend recorded against the agent whose session spent it."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_log, agent_tokens, agent_usage, audit_api, pack_loop
from auditor.agent_pack import rebuild_index, write_pack
from auditor.spend_ledger import SpendLedger, get_ledger
from tests.test_agent_pack import _mk_pack

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINS = agent_usage.windows(NOW, month_start=date(2026, 12, 1))  # month: Dec 1 00:00 → now; 7d: Dec 3 12:00 → now
OPUS, SONNET, GROK = "claude-code:claude-opus-5.5", "claude-code:claude-sonnet-5.5", "grok-cli:grok-4"
SHARED = "shared-" + "t" * 25


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _act(rid: str, caller: str, at: datetime, route: str = "/audit/packs/{pack_id}/status", status: int = 200):
    return {"id": rid, "caller": caller, "at": _iso(at), "route": route, "method": "POST", "status": status}


def _compute(*, actions=(), packs=(), loop_runs=(), merged=(), spend=None, ever=None, agents=(OPUS, SONNET, GROK),
             opened=()):
    return agent_usage.compute(actions=actions, packs=packs, loop_runs=loop_runs, merged_prs=merged,
                               spend=spend, spend_ever=ever, unattributed_spend=None, wins=WINS, agents=agents,
                               opened=opened)


def _row(report, key: str, window: str = "month") -> dict:
    return next(r for r in report["rows"] if r["key"] == key)["windows"][window]


D5 = datetime(2026, 12, 5, tzinfo=UTC)  # in both windows
D2 = datetime(2026, 12, 2, tzinfo=UTC)  # this month, not the last 7 days
N28 = datetime(2026, 11, 28, tzinfo=UTC)  # neither


# ── each count ───────────────────────────────────────────────────────────────

def test_api_calls_refusals_and_validate_runs_by_caller_leaving_out_the_mcp_transport() -> None:
    rep = _compute(actions=[
        _act("a1", f"agent:{OPUS}", D5),
        _act("a2", f"agent:{OPUS}", D5, status=409),
        _act("a3", f"agent:{OPUS}", D5, route="/audit/validate_patch"),
        _act("a4", f"agent:{OPUS}", D5, route="/audit/validate_patch", status=422),  # refused: not a run
        _act("a5", f"agent:{OPUS}", D2, route="/audit/validate_patch"),
        _act("m1", "none", D5, route="/mcp"),  # the transport: its forwarded call is logged on its own
        _act("s1", "token", D5),
    ])
    opus = _row(rep, f"agent:{OPUS}")
    assert (opus["api_calls"], opus["api_refused"], opus["validate_runs"]) == (5, 2, 2)
    assert _row(rep, f"agent:{OPUS}", "7d")["validate_runs"] == 1
    assert _row(rep, "token")["api_calls"] == 1
    assert "none" not in {r["key"] for r in rep["rows"]}  # only the /mcp row named it, and that isn't counted


def test_claims_and_outcomes_from_status_history_once_per_pack_status_and_caller() -> None:
    hist = [
        {"status": "claimed", "at": _iso(D5), "agent": OPUS, "request": "r1"},
        {"status": "open", "at": _iso(D5)},
        {"status": "claimed", "at": _iso(D5 + timedelta(hours=1)), "agent": OPUS, "request": "r2"},  # same pack
        {"status": "resolved", "at": _iso(D5), "agent": OPUS, "request": "r3"},
    ]
    packs = [{"id": "p1", "history": hist},
             {"id": "p2", "history": [{"status": "unverified", "at": _iso(D5), "agent": SONNET},
                                      {"status": "wontfix", "at": _iso(D2), "agent": SONNET}]},
             {"id": "p3", "history": [{"status": "claimed", "at": _iso(D5), "agent": OPUS}]}]
    rep = _compute(packs=packs)
    assert (_row(rep, f"agent:{OPUS}")["claims"], _row(rep, f"agent:{OPUS}")["resolved"]) == (2, 1)
    sonnet_month, sonnet_7d = _row(rep, f"agent:{SONNET}"), _row(rep, f"agent:{SONNET}", "7d")
    assert (sonnet_month["unverified"], sonnet_month["wontfix"]) == (1, 1)
    assert (sonnet_7d["unverified"], sonnet_7d["wontfix"]) == (1, 0)


def test_validate_passed_and_failed_one_run_per_request() -> None:
    actions = [_act("v1", f"agent:{OPUS}", D5, route="/audit/validate_patch"),
               _act("v2", f"agent:{OPUS}", D5, route="/audit/validate_patch"),
               _act("v3", f"agent:{OPUS}", D5, route="/audit/validate_patch")]
    packs = [{"id": "p1", "attempts": [{"request": "v1", "at": _iso(D5), "outcome": "resolved"},
                                       {"request": "v2", "at": _iso(D5), "outcome": "failed"}]},
             {"id": "p2", "attempts": [{"request": "v1", "at": _iso(D5), "outcome": "unverified"},  # same run
                                       {"request": "v3", "at": _iso(D5), "outcome": "not_applied"},
                                       {"at": _iso(D5), "outcome": "failed", "agent": OPUS}]}]  # no request
    opus = _row(_compute(actions=actions, packs=packs), f"agent:{OPUS}")
    assert (opus["validate_runs"], opus["validate_passed"], opus["validate_failed"]) == (3, 1, 2)


def test_prs_opened_by_the_session_and_merged_by_trailer() -> None:
    runs = [{"pr_url": "https://x/pr/1", "model": "claude-sonnet-5-5", "started_at": _iso(D5)},
            {"pr_url": "https://x/pr/1", "model": "claude-sonnet-5-5", "started_at": _iso(D5)},  # a CI fix line
            {"pr_url": "", "model": "claude-opus-5-5", "started_at": _iso(D5)},
            {"pr_url": "https://x/pr/2", "model": "claude-opus-5-5", "started_at": _iso(D2)}]
    merged = [{"merged_at": "2026-12-05T10:00:00Z", "agents": [OPUS]},
              {"merged_at": "2026-12-05T10:00:00Z", "agents": []},
              {"merged_at": "2026-11-20T10:00:00Z", "agents": [OPUS]}]
    rep = _compute(loop_runs=runs, merged=merged)
    assert _row(rep, f"agent:{SONNET}")["prs_opened"] == 1
    assert (_row(rep, f"agent:{OPUS}")["prs_opened"], _row(rep, f"agent:{OPUS}", "7d")["prs_opened"]) == (1, 0)
    assert _row(rep, f"agent:{OPUS}")["prs_merged"] == 1
    assert _row(rep, agent_usage.UNATTRIBUTED)["prs_merged"] == 1
    assert rep["sources"]["prs_merged"].endswith("display only")


def test_a_loop_pr_counts_once_under_the_loop_not_a_registering_token() -> None:
    """A PR the pack loop opened is the loop's agent's, whoever registers it; a registration counts only a PR the
    loop didn't open."""
    opened = [{"repo": "lantern", "pr": 1, "agent": OPUS, "at": _iso(D5)},
              {"repo": "lantern", "pr": 9, "agent": GROK, "at": _iso(D2)}]
    runs = [{"pr_url": "https://github.com/acme/lantern/pull/1", "model": "claude-sonnet-5-5", "started_at": _iso(D5)},
            {"pr_url": "https://github.com/acme/other/pull/4", "model": "claude-sonnet-5-5", "started_at": _iso(D5)}]
    rep = _compute(loop_runs=runs, opened=opened)
    assert _row(rep, f"agent:{OPUS}")["prs_opened"] == 0  # its registration of the loop's PR takes no credit
    assert _row(rep, f"agent:{SONNET}")["prs_opened"] == 2  # lantern#1 (registered by Opus too) and other#4
    assert (_row(rep, f"agent:{GROK}")["prs_opened"], _row(rep, f"agent:{GROK}", "7d")["prs_opened"]) == (1, 0)


def test_spend_per_agent_and_not_recorded_never_zero() -> None:
    spend = {"month": {OPUS: {"usd": 3.5}}, "7d": {OPUS: {"usd": 1.25}}}
    rep = _compute(spend=spend, ever={OPUS, SONNET})
    assert (_row(rep, f"agent:{OPUS}")["spend_usd"], _row(rep, f"agent:{OPUS}", "7d")["spend_usd"]) == (3.5, 1.25)
    assert _row(rep, f"agent:{SONNET}")["spend_usd"] == 0.0  # charged before, nothing in this window
    assert _row(rep, f"agent:{GROK}")["spend_usd"] is None  # never charged: not recorded
    assert _row(rep, "token")["spend_usd"] is None
    unread = _compute(spend=None, ever=None)
    assert all(r["windows"]["month"]["spend_usd"] is None for r in unread["rows"]) and not unread["ledger_readable"]


def test_every_token_store_agent_gets_a_row_even_idle() -> None:
    rep = _compute(agents=(OPUS, SONNET, GROK, "claude-code:claude-haiku-5.5"))
    keys = [r["key"] for r in rep["rows"]]
    assert keys[:4] == sorted(f"agent:{a}" for a in (OPUS, SONNET, GROK, "claude-code:claude-haiku-5.5"))
    assert keys[4] == "token"
    assert all(v in (0, None) for r in rep["rows"] for v in r["windows"]["month"].values())


# ── windows ──────────────────────────────────────────────────────────────────

def test_windows_are_half_open() -> None:
    m_since, until = WINS["month"]
    d_since, _ = WINS["7d"]
    assert (m_since, until, d_since) == (datetime(2026, 12, 1, tzinfo=UTC), NOW, NOW - timedelta(days=7))
    actions = [_act("b1", "token", m_since), _act("b2", "token", m_since - timedelta(seconds=1)),
               _act("b3", "token", until), _act("b4", "token", d_since), _act("b5", "token", d_since - timedelta(seconds=1))]
    rep = _compute(actions=actions)
    assert _row(rep, "token")["api_calls"] == 3  # b1, b4, b5: since is in, until is out
    assert _row(rep, "token", "7d")["api_calls"] == 1  # b4
    naive = _compute(actions=[{**_act("n1", "token", D5), "at": "2026-12-05T00:00:00"}])  # read as UTC
    assert _row(naive, "token", "7d")["api_calls"] == 1


def test_the_budget_month_follows_the_reset_day() -> None:
    wins = agent_usage.windows(datetime(2026, 12, 3, tzinfo=UTC), month_start=None)
    from auditor.spend_ledger import budget_month_start

    start = budget_month_start(date(2026, 12, 3))
    assert wins["month"][0] == datetime(start.year, start.month, start.day, tzinfo=UTC)


# ── shared token apart from agents ──────────────────────────────────────────

def test_a_shared_token_call_is_never_credited_to_the_agent_it_names() -> None:
    """The attempt's own ``agent`` is what the request said (#231): the run counts for its caller in the action log."""
    actions = [_act("s1", "token", D5, route="/audit/validate_patch"),
               _act("s2", "token", D5)]
    packs = [{"id": "p1", "attempts": [{"request": "s1", "at": _iso(D5), "outcome": "resolved", "agent": OPUS}],
              "history": [{"status": "claimed", "at": _iso(D5), "request": "s2"},
                          {"status": "resolved", "at": _iso(D5)},  # no request: the CLI or a nightly job
                          {"status": "wontfix", "at": _iso(D5), "request": "gone"}]}]  # past the log's tail
    rep = _compute(actions=actions, packs=packs)
    assert all(v in (0, None) for v in _row(rep, f"agent:{OPUS}").values())
    shared = _row(rep, "token")
    assert (shared["validate_runs"], shared["validate_passed"], shared["claims"]) == (1, 1, 1)
    assert _row(rep, agent_usage.LOCAL)["resolved"] == 1
    assert _row(rep, agent_usage.UNKNOWN)["wontfix"] == 1


def test_through_the_api_each_token_counts_for_its_own_caller(tmp_path: Path, monkeypatch) -> None:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED)
    api = TestClient(audit_api.app, raise_server_exceptions=False)
    opus, sonnet = agent_tokens.add(OPUS, "work"), agent_tokens.add(SONNET, "work")
    agent_tokens.add(GROK, "work")
    post = lambda tok, st: api.post("/audit/packs/pack-a/status", headers={"X-API-Token": tok}, json={"status": st})
    assert post(opus, "claimed").status_code == 200
    assert post(opus, "open").status_code == 200
    assert post(SHARED, "claimed").status_code == 403  # the shared token never claims
    assert post(sonnet, "claimed").status_code == 200
    assert post(opus, "claimed").status_code == 409  # held by sonnet: refused
    rep = agent_usage.usage(tmp_path)
    opus_row = _row(rep, f"agent:{OPUS}")
    assert (opus_row["claims"], opus_row["api_calls"], opus_row["api_refused"]) == (1, 3, 1)
    token_row = _row(rep, "token")
    assert (token_row["claims"], token_row["api_calls"], token_row["api_refused"]) == (0, 1, 1)
    assert (_row(rep, f"agent:{SONNET}")["claims"], _row(rep, f"agent:{SONNET}")["api_calls"]) == (1, 1)
    assert _row(rep, f"agent:{GROK}")["api_calls"] == 0  # idle, from the token store
    assert api.get("/audit/agents/usage.json").status_code == 404  # nothing stored yet: never built in the API
    from auditor import usage_store

    usage_store.refresh(tmp_path)  # what the nightly run, the pack loop and POST /audit/actions/refresh do
    got = api.get("/audit/agents/usage.json").json()
    assert [r["key"] for r in got["rows"]][:3] == [f"agent:{a}" for a in sorted((OPUS, SONNET, GROK))]
    assert set(got["windows"]) == {"month", "7d"}


# ── pack-loop spend attribution ─────────────────────────────────────────────

def _session(monkeypatch, out: dict) -> None:
    monkeypatch.setattr(pack_loop, "_run_group", lambda cmd, **kw: pack_loop.subprocess.CompletedProcess(
        cmd, 0, stdout=json.dumps(out), stderr=""))


def test_a_pack_loop_session_is_charged_to_the_agent_it_ran_as_once(tmp_path, monkeypatch) -> None:
    out = {"session_id": "s-1", "total_cost_usd": 0.9, "agent": OPUS,  # nothing the session says names the agent
           "modelUsage": {"claude-sonnet-5-5": {"inputTokens": 1_000, "outputTokens": 2_000},
                          "claude-haiku-5-5": {"inputTokens": 500, "outputTokens": 100}}}
    _session(monkeypatch, out)
    pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, model="claude-sonnet-5-5", note="pack:p1")
    pack_loop.record_spend(out, "claude-sonnet-5-5", "pack:p1")  # the same session again: charged once
    led = get_ledger()
    by_agent = led.spent_by_agent(0)
    assert set(by_agent) == {SONNET}
    assert by_agent[SONNET]["rows"] == 2 and set(by_agent[SONNET]["by_model"]) == {"claude-sonnet-5-5",
                                                                                   "claude-haiku-5-5"}
    assert by_agent[SONNET]["usd"] == pytest.approx(led.spent("pack_loop"))
    keys = [k for (k,) in led._conn.execute("SELECT request_key FROM spend ORDER BY request_key")]
    assert keys == ["pack_loop:s-1:claude-haiku-5-5", "pack_loop:s-1:claude-sonnet-5-5"]


def test_a_session_without_model_usage_and_an_unpriced_one_are_charged_to_their_agent(tmp_path, monkeypatch):
    _session(monkeypatch, {"session_id": "s-2", "total_cost_usd": 0.52})
    pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, model="claude-haiku-5-5", note="ci-fix:p2")
    pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, model="claude-haiku-5-5", note="ci-fix:p2")
    monkeypatch.setattr(pack_loop, "_run_group", lambda cmd, **kw: pack_loop.subprocess.CompletedProcess(
        cmd, 0, stdout="not json", stderr=""))
    pack_loop.run_session("claude", "p", tmp_path, budget_usd=2, note="pack:p3")  # Opus, cost unknown: its cap
    by_agent = get_ledger().spent_by_agent(0)
    assert by_agent["claude-code:claude-haiku-5.5"]["usd"] == pytest.approx(0.52)
    assert by_agent[pack_loop.AGENT]["usd"] == pytest.approx(2.0)


def test_report_spend_comes_from_the_ledger_window_and_old_rows_stay_unattributed(tmp_path) -> None:
    led = SpendLedger(tmp_path / "spend.db")
    led.record_manual("pack_loop", 1.0, "pack:old")  # before #501: no agent
    led.record_manual("pack_loop", 2.0, "pack:new", agent=SONNET, key="pack_loop:s-9")
    led.record_manual("audit", 5.0, "scan")
    agent_tokens.add(OPUS, "work")
    rep = agent_usage.usage(tmp_path, ledger=led)
    assert _row(rep, f"agent:{SONNET}")["spend_usd"] == pytest.approx(2.0)
    assert _row(rep, f"agent:{OPUS}")["spend_usd"] is None
    assert rep["unattributed_pack_loop_usd"]["month"] == pytest.approx(1.0)
    since = datetime.now(UTC) + timedelta(days=1)
    assert led.spent_by_agent(since.timestamp()) == {}


def test_an_old_ledger_gains_the_agent_column_and_keeps_its_rows(tmp_path) -> None:
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER "
                "NOT NULL, output_tokens INTEGER NOT NULL, cache_write INTEGER NOT NULL DEFAULT 0, cache_read INTEGER "
                "NOT NULL DEFAULT 0, batch INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL, note TEXT DEFAULT '')")
    con.execute("INSERT INTO spend VALUES (?, 'pack_loop', 'manual', 0, 0, 0, 0, 0, 1.5, 'pack:x')", (datetime.now(UTC).timestamp(),))
    con.commit()
    con.close()
    led = SpendLedger(path)
    assert led.spent("pack_loop") == pytest.approx(1.5) and led.spent_by_agent(0) == {}


def test_the_cli_prints_both_windows(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(agent_usage, "usage", lambda *a, **k: _compute(spend={"month": {}, "7d": {}}, ever={OPUS}))
    import cli

    monkeypatch.setattr("sys.argv", ["ai-audit", "agents", "usage"])
    cli.main()
    text = capsys.readouterr().out
    assert "This budget month" in text and "Last 7 days" in text and "not recorded" in text and "$0.00" in text
    monkeypatch.setattr("sys.argv", ["ai-audit", "agents", "usage", "--json"])
    cli.main()
    assert json.loads(capsys.readouterr().out)["columns"] == list(agent_usage.COLUMNS)


def test_the_action_log_is_read_past_the_pages_default_tail() -> None:
    assert agent_usage.ACTION_LOG_TAIL_BYTES > action_log.READ_TAIL_BYTES


def test_an_unreadable_token_store_is_logged_by_class_only(monkeypatch, caplog) -> None:
    """pack-ai-code-auditor-ce7b0a572f: the store's own text (a YAML error quotes the line) never reaches the log."""
    import logging

    def boom(**_kw):
        raise ValueError("line 3: aat_SECRETSECRET")

    monkeypatch.setattr(agent_tokens, "listing", boom)
    with caplog.at_level(logging.INFO):
        assert agent_usage.token_labels() == {}
        assert agent_usage.known_agents() == []
    assert "agent store unreadable: ValueError" in caplog.text
    assert "SECRETSECRET" not in caplog.text
