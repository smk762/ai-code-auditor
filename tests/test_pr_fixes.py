"""What became of each session on a blocked agent PR (auditor/pr_fixes.py): a push is not a fix until the forge shows
the PR got past its block, and a later session's success is never an earlier one's."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import action_record, audit_api, cost_efficiency, pr_fixes

T0 = datetime(2026, 12, 20, 10, tzinfo=UTC)
NOW = T0 + timedelta(hours=12)
URL = "https://github.com/acme/demo/pull/{}"
GROK, OPUS = "fix-loop:grok-4.7", "claude-code:claude-opus-5.5"


def _m(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def _run(start: datetime = T0, state: str = "red", line: str = "RESULT: pushed x", **kw) -> dict:
    return {"url": URL.format(1), "repo": "demo", "state": state, "action": "review" if state == "review" else "fix",
            "started_at": start.isoformat(), "duration_s": 300, "result_line": line, "error": "", "agent": GROK,
            "model": "xai/grok-4.7", "billing": "api", "cost_usd": 0.5, "session_id": "s1", **kw}


def _judge(run: dict, *line: tuple[float, str], next_start: datetime | None = None, pr: dict | None = None,
           now: datetime = NOW) -> str:
    return pr_fixes.judge(run, [(_m(a), s) for a, s in line], next_start=next_start, pr=pr or {}, now=now)[0]


def test_a_push_counts_only_once_the_pr_got_past_its_block() -> None:
    assert _judge(_run(), (-60, "red"), (6, "pending"), (20, "green")) == "cleared"
    assert _judge(_run(), (-60, "red"), (6, "merged")) == "cleared"
    assert _judge(_run(), (-60, "red"), (6, "pending"), (20, "review")) == "cleared"  # CI passed: a red PR's is done
    assert _judge(_run(state="review", line="RESULT: reviewed 0"), (-60, "review"), (6, "pending"), (9, "review")) == (
        "still_blocked")
    assert _judge(_run(), (-60, "red"), (6, "pending"), (20, "red")) == "still_blocked"
    assert _judge(_run(), (-60, "red")) == "still_blocked"  # twelve hours on, nothing moved
    assert _judge(_run(), (-60, "red"), (6, "pending"), now=_m(30)) == "waiting"
    assert _judge(_run(), (-60, "red"), (6, "closed")) == "closed"


def test_a_moment_of_green_before_the_checks_start_is_not_a_fix() -> None:
    assert _judge(_run(), (-60, "red"), (5, "green"), (7, "pending"), (20, "red")) == "still_blocked"
    assert _judge(_run(), (-60, "red"), (5, "green"), now=_m(6)) == "waiting"


def test_a_later_sessions_success_is_not_the_earlier_ones() -> None:
    line = [(-60, "red"), (6, "pending"), (20, "red"), (50, "pending"), (60, "green")]
    assert _judge(_run(), *line, next_start=_m(40)) == "still_blocked"
    assert _judge(_run(_m(40)), *line) == "cleared"


def test_a_pr_blocked_the_same_way_again_is_not_cleared_by_whoever_fixes_it_later() -> None:
    line = [(-60, "red"), (6, "pending"), (20, "red")]
    assert _judge(_run(), *line, now=_m(30)) == "still_blocked"
    assert _judge(_run(), *line, (300, "pending"), (320, "green")) == "still_blocked"  # its author, by hand
    assert _judge(_run(), *line, (300, "merged"), pr={"state": "merged"}) == "still_blocked"


def test_a_session_that_pushed_nothing_never_clears_a_pr() -> None:
    green = [(-60, "red"), (20, "green")]
    assert _judge(_run(line="RESULT: cant_fix no"), *green) == "handed_over"
    assert _judge(_run(line="", error="timed out"), *green) == "failed"


def test_sessions_a_provider_refused_never_count_against_the_agents_clear_rate(out: Path) -> None:
    """Their attempt is given back, so they are retried every half hour for as long as the provider refuses."""
    before = pr_fixes.trust(out, now=NOW)
    error = {"line": "", "error": "session ended on error: HTTPError: 402", "url": URL.format(2)}
    with (out / "pack_loop" / "ci-2026-12-20.jsonl").open("a") as fh:
        for i in range(10):
            kind = ("limited", "refused", "box_refused")[i % 3]
            fh.write(json.dumps(_run(_m(120 + 30 * i), session_id=f"r{i}", cost_usd=0.0, **{kind: True}, **error)) + "\n")
    got = pr_fixes.trust(out, now=NOW)
    assert (got["judged"], got["cleared_rate"]) == (before["judged"], before["cleared_rate"])
    assert got["by_agent"][GROK]["cleared_rate"] == 1.0
    # one that cost money did work on the PR
    assert _judge(_run(refused=True, **{k: v for k, v in error.items() if k != "url"}), (-60, "red")) == "failed"


def test_sessions_from_before_the_state_log_are_unknown_unless_the_pr_merged() -> None:
    assert _judge(_run()) == "unknown"
    assert _judge(_run(), next_start=_m(40), pr={"state": "merged"}) == "unknown"
    assert _judge(_run(), pr={"state": "merged"}) == "cleared"


def test_a_stretch_blocked_runs_through_pending_and_other_blocks_until_green() -> None:
    line = [(_m(a), s) for a, s in ((0, "green"), (10, "red"), (20, "pending"), (30, "conflict"), (40, "pending"),
                                    (60, "green"), (90, "red"))]
    assert pr_fixes.episodes(line, NOW) == [(_m(10), _m(60)), (_m(90), None)]
    assert pr_fixes.episodes([(_m(0), "red"), (_m(5), "closed")], NOW) == []


@pytest.fixture
def out(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    d = tmp_path / "pack_loop"
    d.mkdir()
    rows = [_run(), _run(_m(60), url=URL.format(2), session_id="s2", agent=OPUS, model="claude-opus-5-5"),
            _run(_m(90), url=URL.format(3), session_id="s3", billing="plan", state="review",
                 line="RESULT: reviewed 1 fixed", agent=OPUS, model="claude-opus-5-5")]
    (d / "ci-2026-12-20.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    (d / "prs.json").write_text(json.dumps({URL.format(1): {"author": "cursor:grok-4.7", "repo": "demo"}}))
    states = [(1, -60, "red"), (1, 6, "pending"), (1, 60, "green"), (2, 30, "red"), (2, 80, "pending"),
              (2, 100, "red"), (3, 80, "review"), (3, 100, "green"), (4, 0, "red"), (4, 60, "merged")]
    (d / "pr_states.jsonl").write_text("".join(
        json.dumps({"at": _m(a).isoformat(), "url": URL.format(n), "state": s}) + "\n" for n, a, s in states))
    return tmp_path


def test_the_report_counts_per_agent_and_prices_only_money_spent(out: Path) -> None:
    rep = pr_fixes.report(out, now=NOW)
    assert [(f["number"], f["outcome"]) for f in rep["fixes"]] == [(3, "cleared"), (2, "still_blocked"), (1, "cleared")]
    one = rep["fixes"][2]
    assert one["blocked_hours"] == 2.0 and one["author"] == "cursor:grok-4.7" and one["agent"] == GROK
    t = rep["totals"]
    assert (t["sessions"], t["cleared"], t["still_blocked"], t["judged"]) == (3, 2, 1, 3)
    assert t["usd"] == 1.0 and t["usd_per_cleared"] == 1.0  # the plan-billed review is neither
    assert rep["blocked"] == {"cleared": 3, "open": 1, "cleared_without_session": 1, "hours_median": 1.0}
    assert {a["agent"]: a["cleared_rate"] for a in rep["agents"]} == {GROK: 1.0, OPUS: 0.5}
    page = pr_fixes.report(out, now=NOW, agent=OPUS, outcome="cleared", limit=1)
    assert page["total"] == 1 and page["fixes"][0]["number"] == 3 and page["totals"]["sessions"] == 3


def test_a_pr_the_log_stopped_following_is_not_blocked_forever(out: Path) -> None:
    """unblock.tracked leaves out a loop PR once prs.json has it merged, closed or handed to a person, so its last
    logged state stays the block."""
    prs = out / "pack_loop" / "prs.json"
    for entry, cleared, still in (({"state": "red"}, 3, 1), ({"state": "red", "needs_human": True}, 3, 0),
                                  ({"state": "red", "needs_human": True, "source": "registered"}, 3, 1),
                                  ({"state": "closed"}, 3, 0),
                                  ({"state": "merged", "checked_at": _m(210).isoformat()}, 4, 0)):
        prs.write_text(json.dumps({URL.format(2): entry}))
        got = pr_fixes.report(out, now=NOW)["blocked"]
        assert (got["cleared"], got["open"]) == (cleared, still), entry
    assert got["hours_median"] == 1.5  # 2h, 3h, 20 min and 1h


def test_a_clean_merge_that_left_the_pr_blocked_is_waste_too(out: Path) -> None:
    """It ran no model, so its line has no session id to join on."""
    run = _run(_m(60), url=URL.format(2), state="conflict", line="RESULT: pushed dev merged cleanly", session_id="")
    (out / "pack_loop" / "ci-2026-12-20.jsonl").write_text(json.dumps(run) + "\n")
    recs, _ = action_record.build(actions=[], packs=[], loop_runs=[], ci_runs=action_record.load_ci_runs(out),
                                  ledger=None, index={}, since=T0, until=NOW)
    work, _ = cost_efficiency.collect(recs, loop_runs=[], index={}, feedback={},
                                      pr_outcomes=pr_fixes.outcomes(out, now=NOW))
    assert [(w.bucket, w.cause) for w in work] == [("nothing", "the PR stayed blocked")]


def test_trust_gets_the_clear_rate_per_agent_and_no_cost(out: Path) -> None:
    got = pr_fixes.trust(out, now=NOW)
    assert got["cleared_rate"] == round(2 / 3, 4) and got["by_agent"][OPUS]["cleared_rate"] == 0.5
    assert "usd" not in json.dumps(got)


def test_a_push_that_left_the_pr_blocked_is_waste_in_the_cost_report(out: Path) -> None:
    recs, _ = action_record.build(actions=[], packs=[], loop_runs=[], ci_runs=action_record.load_ci_runs(out),
                                  ledger=None, index={}, since=T0, until=NOW)
    assert [(r.repo, r.success) for r in recs] == [("demo", True)] * 3  # a posted review is a success too
    work, _ = cost_efficiency.collect(recs, loop_runs=[], index={}, feedback={},
                                      pr_outcomes=pr_fixes.outcomes(out, now=NOW))
    assert [(w.bucket, w.cause) for w in work] == [("resolved", None), ("nothing", "the PR stayed blocked"),
                                                   ("resolved", None)]


def test_the_route_serves_one_page_and_refuses_an_unknown_outcome(out: Path) -> None:
    (out / "pack_loop" / pr_fixes.scanner_status("red_ci_bot")).write_text(json.dumps(
        {"started_at": NOW.isoformat(), "looked_at": 2, "leased": ["x"], "left": {URL.format(2): "why"}, "later": {}}))
    with TestClient(audit_api.app) as c:
        got = c.get("/audit/prs/fixes.json", params={"days": 365, "limit": 1})
        assert got.status_code == 200 and got.json()["limit"] == 1
        bots = {b["bot"]: b for b in got.json()["bots"]}
        assert bots["red_ci_bot"]["last_pass"]["waiting"] == [{"url": URL.format(2), "why": "why"}]
        assert bots["review_bot"]["last_pass"] is None and c.get("/audit/cleanup.json").json()["bots"] == got.json()["bots"]
        assert c.get("/audit/prs/fixes.json", params={"outcome": "nope"}).status_code == 422
