"""The action record (#546 task 3): one normalised line per agent action, joined from the action log, the pack-loop
logs and the spend ledger. The closed action-type set, cost only where a record backs it, nothing secret, and a
failed validate followed end to end by its ids (the trace, #527 task 8)."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_record, audit_api, limits, pack_loop, usage_store
from auditor.action_record import ActionRecord, build, risk_tier
from auditor.agent_pack import load_pack, rebuild_index, write_pack
from auditor.spend_ledger import SpendLedger
from tests.test_agent_pack import PATCH, _mk_pack, _validate_setup
from tests.test_api_auth_sweep import _non_get_routes

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
SINCE, UNTIL = NOW - timedelta(days=7), NOW
OPUS = "claude-code:claude-opus-5.5"
SID, SHA, OTHER_SHA = "11111111-2222-3333-4444-555555555555", "abcdef012345", "999999999999"
PACK = "pack-r-0001"
TOKEN = "tok-" + "s" * 28


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _rec(**kw) -> ActionRecord:
    base = {f.name: None for f in fields(ActionRecord)}
    base.update(at=_iso(NOW), id="x", agent=OPUS, action_type="claim", billing="unknown", source="action_log")
    base.update(kw)
    return ActionRecord(**base)


INDEX = {PACK: {"id": PACK, "repo": "r", "severity": "MEDIUM", "finding_class": "silent_failure",
                "file_path": "/home/x/mirrors/r/pkg/m.py", "title": "a swallowed error"}}


def _fixture(t0: datetime = NOW - timedelta(hours=3)) -> dict:
    """One pack-loop session on PACK: it claims, validates (the patch fails), sends feedback and releases. Beside it
    an interactive request by the same agent on another token, and the shared token's nightly revalidation."""
    at = lambda m: _iso(t0 + timedelta(minutes=m))
    act = lambda rid, m, route, **kw: {"id": rid, "at": at(m), "method": "POST", "route": route,
                                       "ids": {"pack_id": PACK} if "{pack_id}" in route else {}, "status": 200,
                                       "ms": 40, "client": "loopback", **kw}
    actions = [
        act("r-claim", 1, "/audit/packs/{pack_id}/status", caller=f"agent:{OPUS}", token_sha=SHA),
        act("r-val", 5, "/audit/validate_patch", caller=f"agent:{OPUS}", token_sha=SHA, ms=90_000,
            detail={"repo": "r", "packs": [PACK], "outcome": "failed"}),
        act("r-fb", 7, "/audit/packs/{pack_id}/feedback", caller=f"agent:{OPUS}", token_sha=SHA),
        act("r-rel", 8, "/audit/packs/{pack_id}/status", caller=f"agent:{OPUS}", token_sha=SHA),
        act("r-human", 6, "/audit/packs/{pack_id}/status", caller=f"agent:{OPUS}", token_sha=OTHER_SHA, status=409),
        act("r-night", 4, "/audit/validate_patch", caller="token", origin="revalidate", status=429),
        act("r-mcp", 2, "/mcp", caller="none"),
    ]
    packs = [{"id": PACK,
              "history": [{"status": "claimed", "at": at(1), "request": "r-claim", "agent": OPUS},
                          {"status": "open", "at": at(8), "request": "r-rel", "agent": OPUS}],
              "attempts": [{"at": at(5), "outcome": "failed", "request": "r-val", "agent": OPUS}]}]
    loop = [{"pick": {"id": PACK, "repo": "r", "severity": "MEDIUM"}, "started_at": at(0), "ended_at": at(10),
             "model": "claude-sonnet-5-5", "tier": "sonnet", "billing": "api", "cost_usd": 0.9, "duration_s": 600,
             "status_after": "open", "pr_url": "", "result_line": "RESULT: gave_up", "session_id": SID,
             "token_sha": SHA, "tokens": {"in": 10, "out": 2000, "cache_read": 400_000, "cache_write": 30_000}}]
    for a in actions[:5]:  # the session ran on Sonnet; r-human too, so only its token keeps it out of the session
        a["caller"] = "agent:claude-code:claude-sonnet-5.5"
    ledger = [{"rowid": 7, "ts": (t0 + timedelta(minutes=10, seconds=5)).timestamp(), "lane": "pack_loop",
               "model": "claude-sonnet-5-5", "input_tokens": 10, "output_tokens": 2000, "cache_write": 30_000,
               "cache_read": 400_000, "cost_usd": 0.71, "note": f"pack:{PACK}",
               "request_key": f"pack_loop:{SID}:claude-sonnet-5-5", "agent": "claude-code:claude-sonnet-5.5"},
              {"rowid": 8, "ts": (t0 + timedelta(minutes=20)).timestamp(), "lane": "audit", "model": "claude-haiku-5-5",
               "input_tokens": 1000, "output_tokens": 100, "cache_write": 0, "cache_read": 0, "cost_usd": 0.0002,
               "note": "audit r", "request_key": None, "agent": ""}]
    return {"actions": actions, "packs": packs, "loop_runs": loop, "ci_runs": [], "ledger": ledger, "index": INDEX}


def _build(fx: dict, **kw) -> tuple[list[ActionRecord], dict[str, int]]:
    return build(**fx, since=SINCE, until=UNTIL, **kw)


# ── the closed sets ──────────────────────────────────────────────────────────

def test_an_unknown_action_type_fails_rather_than_passing_through() -> None:
    with pytest.raises(ValueError, match="unknown action type"):
        _rec(action_type="reticulate")
    fx = _fixture()
    fx["actions"].append({"id": "r-new", "at": _iso(NOW - timedelta(hours=1)), "method": "POST",
                          "route": "/audit/brand-new", "caller": "token", "status": 200})
    fx["ledger"].append({**fx["ledger"][1], "rowid": 9, "lane": "brand_new_lane"})
    recs, unmapped = _build(fx)
    assert unmapped == {"route POST /audit/brand-new": 1, "lane brand_new_lane": 1}
    assert not any(r.id in ("request:r-new", "ledger:9") for r in recs)
    with pytest.raises(ValueError, match="unknown action type"):
        list(action_record.matching([], action_type="reticulate"))


def test_unmapped_ledger_lanes_outside_the_window_are_not_counted(tmp_path: Path) -> None:
    """records() reads the ledger from a day before the window so a session's spend can join it. An unmapped
    lane in that extra day is not an in-window record, so it must not inflate the "couldn't be typed" count."""
    db = tmp_path / "spend.db"
    SpendLedger(db)
    outside = (SINCE - timedelta(hours=12)).timestamp()  # loaded (since − 1 day) but outside [since, until)
    inside = (SINCE + timedelta(hours=1)).timestamp()
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO spend (ts, lane, model, input_tokens, output_tokens, cost_usd, profile) "
        "VALUES (?, ?, ?, 1, 1, ?, '')",
        [(outside, "brand_new_lane", "claude-haiku-5-5", 0.1),
         (inside, "brand_new_lane", "claude-haiku-5-5", 0.2),
         (outside, "audit", "claude-haiku-5-5", 0.4),
         (inside, "audit", "claude-haiku-5-5", 0.5)])
    conn.commit()
    conn.close()
    recs, meta = action_record.records(tmp_path, since=SINCE, until=UNTIL, ledger_path=db)
    assert meta["unmapped"] == {"lane brand_new_lane": 1}
    assert [(r.action_type, r.usd) for r in recs if r.source == "ledger"] == [("scan", 0.5)]


def test_every_write_route_has_an_action_type() -> None:
    """A new write route must be typed here: otherwise its requests would only show as unmapped."""
    routes = {f"{m} {r.path}" for m, r in _non_get_routes()} - {f"POST {p}" for p in action_record.SKIP_ROUTES} \
        - {f"DELETE {p}" for p in action_record.SKIP_ROUTES}
    assert routes - set(action_record.ROUTE_TYPES) == set()
    assert set(action_record.ROUTE_TYPES) - routes == set(), "a typed route the API no longer has"
    assert all(t is None or t in action_record.ACTION_TYPES for t in action_record.ROUTE_TYPES.values())


LANE_CONSTANT = re.compile(r'''\bLANE\s*=\s*["']([A-Za-z0-9_-]+)["']''')


def _declared_lanes(root: Path) -> set[str]:
    """Every lane the code names in a ``LANE = "..."`` constant. The character class is the lane names the ledger
    takes as they are: digits, hyphens and single quotes included (``LANE = 'review-pass2'`` is a lane like any
    other). ``[a-z_]+`` matched none of those, so such a lane was dropped from the scan in silence."""
    return {name for src in root.rglob("*.py")
            for name in LANE_CONSTANT.findall(src.read_text(encoding="utf-8"))}


def test_every_ledger_lane_has_an_action_type() -> None:
    root = Path(action_record.__file__).resolve().parent
    declared = _declared_lanes(root)
    assert declared, "the scan found no LANE constant: an empty scan cannot hold this guard"
    named = set(limits.LANE_DEFAULTS) | declared
    named.add("ask")  # the wiki's ask lane (auditor/wiki), recorded by name
    assert named - set(action_record.LANE_TYPES) == set()


def test_a_lane_named_with_digits_hyphens_or_single_quotes_is_found(tmp_path: Path) -> None:
    """The ledger is charged under whatever lane string the caller passes, so the scan must read the constant as
    written: a lane named ``lane2``, ``review-pass``, ``ingest`` (single-quoted) or ``Audit2`` is still a lane that
    needs an action type, and skipping it let one go untyped without a word."""
    for src, want in [('LANE = "lane2"', "lane2"), ('LANE = "review-pass"', "review-pass"),
                      ("LANE = 'ingest'", "ingest"), ('LANE = "Audit2"', "Audit2"),
                      ('LANE = "pack_loop"  # the lane every session is recorded in', "pack_loop")]:
        root = tmp_path / want
        root.mkdir()
        (root / "mod.py").write_text(src + "\n", encoding="utf-8")
        assert _declared_lanes(root) == {want}


def test_the_tier_is_the_mapping_the_pack_loop_routes_by() -> None:
    def pick(sev: str) -> pack_loop.Pick:
        return pack_loop.Pick(id="pack-x-1", repo="r", severity=sev, score=0.5, status="open", checkout="",
                              title="tidy a loop")
    from auditor import comparisons

    by_route = {"opus": "HIGH", "sonnet": "MEDIUM"}
    for sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"):
        r = pack_loop.route(pick(sev))
        tier = comparisons.by_name(r.comparison).tier if r.tier == "compare" else by_route[r.tier]
        assert risk_tier(sev) == tier, sev
    assert risk_tier("") is None and risk_tier("BOGUS") is None
    with pytest.raises(ValueError, match="unknown tier"):
        _rec(tier="SECURITY")  # security is a flag beside the tier, never a tier


def test_the_model_is_the_one_the_agent_id_names() -> None:
    for model in (pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU):
        assert action_record.model_of_agent(pack_loop.agent_for(model)) == model
    for model in ("xai/grok-4.7", "gemini/gemini-4-neon"):  # an outside model's own dots stay: the ledger's name
        assert action_record.model_of_agent(pack_loop.agent_for(model)) == model.split("/")[1]
    assert action_record.model_of_agent("token") is None


# ── cost ─────────────────────────────────────────────────────────────────────

def test_usd_is_null_unless_a_record_backs_it() -> None:
    with pytest.raises(ValueError):
        _rec(usd=0.5, billing="api")  # money with nothing behind it
    with pytest.raises(ValueError):
        _rec(usd=0.5, cost_basis="", billing="api")  # an empty basis backs nothing either
    with pytest.raises(ValueError, match="only API billing"):
        _rec(usd=0.5, cost_basis="run_log", billing="plan")
    fx = _fixture()
    base = fx["loop_runs"][0]
    fx["loop_runs"] += [
        {**base, "session_id": "", "preflight": "the cited line is gone on dev", "cost_usd": 0, "tokens": {}},
        {**base, "session_id": "plan-1", "billing": "plan", "cost_usd": 2.5, "token_sha": "", "tokens": {}},
        {**base, "session_id": "api-old", "cost_usd": 0.4, "token_sha": "", "tokens": {}},
        {**base, "session_id": "api-none", "cost_usd": 0, "token_sha": "", "tokens": {}},
    ]
    recs, _ = _build(fx)
    by_id = {r.id: r for r in recs}
    led = by_id[f"session:{SID}"]
    assert (led.usd, led.cost_basis, led.billing) == (0.71, "ledger", "api")  # the ledger, not the run log's 0.9
    plan = by_id["session:plan-1"]
    assert (plan.usd, plan.cost_basis, plan.billing) == (None, None, "plan")  # Claude Code's estimate, not money
    assert (by_id["session:api-old"].usd, by_id["session:api-old"].cost_basis) == (0.4, "run_log")
    assert by_id["session:api-none"].usd is None
    assert all(r.usd is None for r in recs if r.source == "action_log")  # a request makes no model call
    assert by_id["ledger:8"].usd == 0.0002 and by_id["ledger:8"].agent == action_record.SYSTEM
    assert not any(r.id == "ledger:7" for r in recs), "a session's ledger row is on the session, not counted twice"
    assert sum(r.action_type == "session" for r in recs) == 4, "a pre-flight skip ran no session"


def test_a_session_charged_at_its_cap_says_so() -> None:
    fx = _fixture()
    fx["ledger"][0].update(request_key=None, note=f"pack:{PACK} (claude-sonnet-5-5; cost unknown, charged at the "
                                                  "session cap)", cost_usd=3.0)
    (s,) = [r for r in _build(fx)[0] if r.action_type == "session"]
    assert (s.usd, s.cost_basis) == (3.0, "cap")


def test_an_unreadable_ledger_prices_nothing_from_it(tmp_path: Path) -> None:
    assert action_record.load_ledger(SINCE, UNTIL, tmp_path / "missing.db") is None
    fx = _fixture()
    fx["ledger"] = None
    (s,) = [r for r in _build(fx)[0] if r.action_type == "session"]
    assert (s.usd, s.cost_basis) == (0.9, "run_log")


# ── the trace (#527 task 8) ──────────────────────────────────────────────────

def test_a_failed_validate_is_followed_end_to_end_by_its_ids() -> None:
    fx = _fixture()
    recs, _ = _build(fx)
    by_id = {r.id: r for r in recs}
    val = by_id["request:r-val"]
    action_at = next(a["at"] for a in fx["actions"] if a["id"] == "r-val")
    attempt_at = next(a["at"] for a in fx["packs"][0]["attempts"] if a["request"] == "r-val")
    assert attempt_at == action_at
    assert (val.action_type, val.outcome, val.success, val.error_class) == ("validate", "failed", False, "failed")
    assert (val.session_id, val.model, val.tier, val.repo, val.path) == (SID, "claude-sonnet-5-5", "MEDIUM", "r",
                                                                          "pkg/m.py")
    # from the failed run to its session, and from the session to everything it did, in order
    trail = [r for r in recs if r.session_id == val.session_id]
    assert [(r.action_type, r.request_id) for r in trail] == [
        ("session", None), ("claim", "r-claim"), ("validate", "r-val"), ("feedback", "r-fb"), ("release", "r-rel")]
    session = trail[0]
    assert (session.outcome, session.success, session.usd, session.tokens_out) == ("open", False, 0.71, 2000)
    # the same agent on another token in the same minutes is someone else: not part of this session
    assert by_id["request:r-human"].session_id is None and by_id["request:r-human"].error_class == "http_409"
    assert by_id["request:r-night"].agent == "token" and by_id["request:r-night"].model is None
    assert by_id["request:r-night"].origin == "revalidate"
    assert "request:r-mcp" not in by_id  # the transport: its tool calls are logged under their own routes


def test_before_the_run_log_kept_the_token_a_session_joins_by_its_pack() -> None:
    fx = _fixture()
    fx["loop_runs"][0]["token_sha"] = ""
    for a in fx["actions"]:
        a.pop("token_sha", None)
    by_id = {r.id: r for r in _build(fx)[0]}
    assert by_id["request:r-val"].session_id == SID and by_id["request:r-claim"].session_id == SID


def test_sessions_of_one_agent_that_overlap_each_keep_their_own_packs_requests() -> None:
    # the nightly loop runs sessions side by side on one agent's token: the request's pack says whose it is
    fx = _fixture()
    beside = {**fx["loop_runs"][0], "pick": {"id": "pack-other", "repo": "r", "severity": "MEDIUM"},
              "session_id": "s-beside"}
    for runs in ([beside, *fx["loop_runs"]], [*fx["loop_runs"], beside]):
        by_id = {r.id: r for r in _build({**fx, "loop_runs": runs})[0]}
        assert by_id["request:r-val"].session_id == SID and by_id["request:r-claim"].session_id == SID


# ── nothing secret ───────────────────────────────────────────────────────────

@pytest.fixture
def api(tmp_path: Path, monkeypatch) -> TestClient:
    write_pack(_mk_pack("pack-a", kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", TOKEN)
    monkeypatch.setattr(usage_store, "refresh_isolated", lambda out: usage_store.refresh(out))
    return TestClient(audit_api.app, raise_server_exceptions=False)


def _refresh(api: TestClient) -> None:
    """What the nightly run and the pack loop do, through the route (its child process run in this one here)."""
    r = api.post("/audit/actions/refresh", headers={"X-API-Token": TOKEN})
    assert r.status_code == 200, r.text


def test_no_secret_body_or_query_lands_in_a_record(api: TestClient, tmp_path: Path, monkeypatch) -> None:
    out = Path(_validate_setup(tmp_path, monkeypatch, passed=True))  # a repo to validate on, so the run gets that far
    write_pack(_mk_pack("pack-a", kind="nightly"), out)
    rebuild_index(out)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(out))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", TOKEN)
    patch = PATCH.replace("+two", "+SECRET_PATCH_BODY")
    sent = [
        api.post("/audit/validate_patch?debug=QUERY_SECRET",
                 json={"repo": "argus-cortex", "patch": patch, "pack_id": "pack-a"},
                 headers={"X-API-Token": TOKEN, "Authorization": "Bearer JWT_SECRET", "Cookie": "COOKIE_SECRET=1",
                          "User-Agent": "curl/8 UA_TAIL_SECRET"}),
        api.post("/audit/packs/pack-a/status", headers={"X-API-Token": TOKEN},
                 json={"status": "wontfix", "note": "NOTE_SECRET"}),  # a claim takes an agent's own token
        api.post("/audit/packs/pack-a/feedback", headers={"X-API-Token": TOKEN},
                 json={"category": "other", "message": "MESSAGE_SECRET"})]
    # a refused request holds no secret to leak: each must have been taken, and the pack must hold what it sent
    assert [r.status_code for r in sent] == [200, 200, 200], [r.text for r in sent]
    assert "NOTE_SECRET" in str(load_pack(out, "pack-a"))
    assert api.get("/audit/actions/records.json").status_code == 404  # nothing stored yet: never built here
    _refresh(api)
    r = api.get("/audit/actions/records.json")
    assert r.status_code == 200, r.text
    body = r.text
    assert sorted((x["action_type"], x["pack_id"]) for x in r.json()["records"]) == [
        ("feedback", "pack-a"), ("validate", "pack-a"), ("wontfix", "pack-a")]
    for secret in (TOKEN, "SECRET_PATCH_BODY", "QUERY_SECRET", "JWT_SECRET", "COOKIE_SECRET", "UA_TAIL_SECRET",
                   "NOTE_SECRET", "MESSAGE_SECRET"):
        assert secret not in body
    assert {f.name for f in fields(ActionRecord)} == set(r.json()["records"][0])


def test_the_api_filters_groups_and_refuses_an_unknown_type(api: TestClient) -> None:
    api.post("/audit/packs/pack-a/status", headers={"X-API-Token": TOKEN}, json={"status": "claimed"})
    api.post("/audit/packs/pack-a/status", headers={"X-API-Token": TOKEN}, json={"status": "wontfix"})
    _refresh(api)
    rows = api.get("/audit/actions/records.json", params={"action_type": "claim"}).json()["records"]
    assert [r["action_type"] for r in rows] == ["claim"]
    g = api.get("/audit/actions/summary.json", params={"group_by": "action_type"}).json()["groups"]
    assert {x["action_type"]: x["count"] for x in g} == {"claim": 1, "wontfix": 1}
    assert api.get("/audit/actions/records.json", params={"action_type": "reticulate"}).status_code == 400
    assert api.get("/audit/actions/records.json", params={"group_by": "token"}).status_code == 400
    assert api.get("/audit/actions/records.json", params={"since": "yesterday"}).status_code == 400
    assert api.get("/audit/actions/records.json", params={"limit": 10**9}).json()["limit"] == action_record.MAX_LIMIT


def test_matching_none_field_does_not_match_literal_none() -> None:
    rec = _rec(repo=None)
    assert list(action_record.matching([rec], repo="None")) == []
    assert list(action_record.matching([rec], repo="r")) == []
    rec_with_repo = _rec(repo="r")
    assert list(action_record.matching([rec_with_repo], repo="r")) == [rec_with_repo]


def test_no_gate_reads_the_action_record() -> None:
    """Cost and every self-described field are for efficiency, never trust: nothing that gates, resolves or
    attributes work imports the record."""
    root = Path(action_record.__file__).resolve().parent
    for name in ("merge_trust", "autonomy", "evidence", "agent_pack", "trust_metrics", "agent_tokens", "auth",
                 "pack_gc", "revalidate", "awaiting_evidence", "decisions", "reland", "suspension", "trust_policy"):
        path = root / f"{name}.py"
        if path.exists():
            assert "action_record" not in path.read_text(encoding="utf-8"), f"auditor/{name}.py reads the record"


# ── the write-time fields ────────────────────────────────────────────────────

def test_a_session_line_keeps_its_token_prefix_and_token_use(tmp_path, monkeypatch) -> None:
    from auditor import agent_tokens

    out = {"total_cost_usd": 0.9, "session_id": "s-1", "modelUsage": {"claude-sonnet-5-5": {
        "inputTokens": 1_000, "outputTokens": 2_000, "cacheCreationInputTokens": 30_000,
        "cacheReadInputTokens": 400_000}}}
    monkeypatch.setattr(pack_loop, "_run_group", lambda cmd, **kw: pack_loop.subprocess.CompletedProcess(
        cmd, 0, stdout=json.dumps(out), stderr=""))
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, model="claude-sonnet-5-5", note="pack:p1",
                                billing="plan")
    token = agent_tokens.session_token(pack_loop.agent_for("claude-sonnet-5-5"))
    assert res["token_sha"] == agent_tokens.digest(token)[:12] and token not in json.dumps(res)
    assert pack_loop.session_tokens(res) == {"in": 1_000, "out": 2_000, "cache_read": 400_000, "cache_write": 30_000}
    assert pack_loop.session_tokens({}) == {}


def test_a_ci_fix_session_is_logged_and_the_daily_tallies_dont_change(tmp_path) -> None:
    out = tmp_path / "out"
    looked = pack_loop.CiResult(url="u/1", pack_id=PACK, repo="r", state="green")
    fixed = pack_loop.CiResult(url="u/2", pack_id=PACK, repo="r", state="red", action="fix", model=pack_loop.SONNET,
                               started_at=_iso(NOW - timedelta(hours=1)), cost_usd=0.3, duration_s=60,
                               result_line="RESULT: pushed the import", session_id="ci-s", token_sha=SHA)
    pack_loop._append_ci(out, [looked, fixed])
    (line,) = (out / "pack_loop" / f"ci-{NOW.date()}.jsonl").read_text().splitlines()
    assert json.loads(line)["url"] == "u/2"
    assert pack_loop.status(out, now=NOW)["days"] == []  # the per-night session tallies read <date>.jsonl only
    assert "u/2" not in pack_loop._load_prs(out)
    recs, _ = build(actions=[], packs=[], loop_runs=[], ci_runs=action_record.load_ci_runs(out), ledger=[],
                    index=INDEX, since=SINCE, until=UNTIL)
    (ci,) = recs
    assert (ci.action_type, ci.outcome, ci.success, ci.usd, ci.cost_basis, ci.session_id, ci.source) == (
        "ci_fix", "pushed", True, 0.3, "run_log", "ci-s", "ci_log")


def test_a_ci_session_its_provider_turned_away_is_no_action_unless_it_cost_money(tmp_path) -> None:
    """Retried every half hour while a provider refuses: counted, each would be a failed fix in the cost report."""
    out = tmp_path / "out"
    base = {"action": "fix", "model": pack_loop.SONNET, "started_at": _iso(NOW - timedelta(hours=1)), "duration_s": 3}
    rows = [pack_loop.CiResult(url=f"u/{i}", pack_id=PACK, repo="r", state="red", session_id=f"s{i}", **base, **kw)
            for i, kw in enumerate([{"refused": True}, {"limited": True}, {"refused": True, "cost_usd": 0.2}, {},
                                  {"box_refused": True}])]
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / f"ci-{NOW.date()}.jsonl").write_text("".join(json.dumps(asdict(r)) + "\n" for r in rows))
    recs, _ = build(actions=[], packs=[], loop_runs=[], ci_runs=action_record.load_ci_runs(out), ledger=[],
                    index=INDEX, since=SINCE, until=UNTIL)
    assert sorted(r.session_id for r in recs) == ["s2", "s3"]


def test_a_deeply_nested_ci_line_is_skipped_and_the_other_rows_still_load(tmp_path) -> None:
    """A CI log line of thousands of brackets (malformed or agent-generated) makes ``json.loads`` raise
    ``RecursionError``, which is not a ``ValueError``: one such line used to abort every CI row's load."""
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    deep = "[" * 200_000  # same depth as tests/test_merge_state.py: RecursionError, not JSONDecodeError
    (out / "pack_loop" / f"ci-{NOW.date()}.jsonl").write_text(
        json.dumps({"url": "u/1", "action": "fix"}) + "\n" + deep + "\n"
        + json.dumps({"url": "u/2", "action": "fix"}) + "\n")
    assert [r["url"] for r in action_record.load_ci_runs(out)] == ["u/1", "u/2"]


def test_the_real_loader_reads_the_ledger_read_only_for_this_profile(tmp_path, monkeypatch) -> None:
    db = tmp_path / "spend.db"
    led = SpendLedger(db)
    led.record("audit", "claude-haiku-5-5", 1000, 100, note="audit r")
    led.record("pack_loop", "claude-sonnet-5-5", 10, 2000, note=f"pack:{PACK}", key=f"pack_loop:{SID}:m", agent=OPUS)
    now = datetime.now(UTC)
    rows = action_record.load_ledger(now - timedelta(hours=1), now + timedelta(hours=1), db, profile="")
    assert [r["lane"] for r in rows] == ["audit", "pack_loop"] and rows[1]["agent"] == OPUS
    assert action_record.load_ledger(now - timedelta(hours=1), now + timedelta(hours=1), db, profile="other") == []


def test_a_ledger_missing_its_spend_columns_is_unreadable_not_zero_spend(tmp_path) -> None:
    # A spend table from before cost_usd (or ts) existed: the loader must say "unreadable" (None), not return rows
    # whose cost is NULL, which a sum over cost_usd would read as zero spend.
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE spend (ts REAL NOT NULL, lane TEXT NOT NULL, model TEXT NOT NULL, "
                 "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL)")
    conn.execute("INSERT INTO spend VALUES (?, 'audit', 'm', 1, 1)", ((SINCE + timedelta(days=1)).timestamp(),))
    conn.commit()
    conn.close()
    assert action_record.load_ledger(SINCE, UNTIL, db, profile="") is None



def test_a_millisecond_epoch_session_start_does_not_crash_the_build() -> None:
    # A pack-loop run line whose started_at is a JS Date.now() millisecond epoch: datetime.fromtimestamp raises on it,
    # and one such line must not take down the whole records build.
    fx = _fixture()
    fx["loop_runs"][0]["started_at"] = 1.7e12
    recs, _ = _build(fx)
    assert recs and not any(r.session_id == SID for r in recs)  # the run is missing, the other records still build
