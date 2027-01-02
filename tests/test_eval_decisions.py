"""A person's rejection of an eval-bot routing proposal is kept, and held to the evidence it was made on."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, api_app, chancellor, eval_bot, governance_surfaces, rankings

WHY = "Luna's PRs still wait for a person to merge them"
PROMOTE: dict[str, Any] = {"proposal_id": "ep-aaaaaaaaaaaa", "kind": "promote_to_regular_share", "summary": "Promote luna",
                           "target_file": "config/routing.yaml", "evidence": {"challenger": {"n_total": 32}}}
TRIP: dict[str, Any] = {"proposal_id": "ep-bbbbbbbbbbbb", "kind": "investigate_circuit_trip", "summary": "Look at grok",
                        "evidence": {"tripped_at": "2026-12-25", "circuit_reason": "timeouts"}}
SEED: dict[str, Any] = {"proposal_id": "ep-cccccccccccc", "kind": "seed_proving_ground", "summary": "Seed luna",
                        "evidence": {"regular_share": ["b", "a"], "candidate_unit_price_usd": 1.0}}
REBALANCE: dict[str, Any] = {"proposal_id": "ep-eeeeeeeeeeee", "kind": "rebalance_regular_share", "summary": "Less opus",
                             "evidence": {"incumbent": {"n_total": 100}, "best_alternative": {"model": "haiku"}}}


def _run(out: Path, *proposals: dict[str, Any]) -> None:
    """What a run leaves: the whole file is written again."""
    (out / eval_bot.PROPOSALS_FILENAME).write_text(json.dumps({"proposals": list(proposals)}), encoding="utf-8")


def _status(out: Path) -> dict[str, str]:
    return {p["proposal_id"]: p.get("status", "") for p in eval_bot.load_proposals(out)["proposals"]}


def test_load_proposals_recounts_rows_after_filtering(tmp_path: Path) -> None:
    (tmp_path / eval_bot.PROPOSALS_FILENAME).write_text(json.dumps({
        "proposal_count": 3,
        "proposals": [PROMOTE, "not a proposal", None],
    }), encoding="utf-8")

    loaded = eval_bot.load_proposals(tmp_path)

    assert loaded["proposals"] == [PROMOTE]
    assert loaded["proposal_count"] == 1


class NoForge:
    """No PRs: only the proposals feed matters here."""

    def list_open_prs(self, *a: Any, **k: Any) -> list[Any]:
        return []

    def list_merged_prs(self, *a: Any, **k: Any) -> list[Any]:
        return []

    def get_pr(self, *a: Any, **k: Any) -> None:
        return None


def _digest(out: Path) -> dict[str, Any]:
    """The proposals' cards by id, as the Chancellor shows them."""
    src = chancellor.DefaultChancellorSources(out, mirrors={}, forge=NoForge())
    return {c.item_id: c for c in chancellor.build_digest(out, sources=src, feed="eval_proposals").cards}


def _cards(out: Path) -> set[str]:
    return set(_digest(out))


def test_a_missing_proposal_id_does_not_use_an_empty_decision_key(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    decision_lookup = "_last_" + "decisions"
    monkeypatch.setitem(eval_bot.with_decisions.__globals__, decision_lookup, lambda _: {
        "": {"decision": "rejected", "reason": WHY},
    })
    proposal = {"kind": "promote_to_regular_share", "summary": "No id"}

    assert eval_bot.with_decisions(tmp_path, [proposal]) == [proposal]


def test_a_rejection_outlives_the_next_run(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE, TRIP)
    eval_bot.reject(tmp_path, "eval:ep-aaaaaaaaaaaa", reason=WHY, recorded_by="cli")
    grown = {**PROMOTE, "evidence": {"challenger": {"n_total": 40, "resolve_rate": 0.9}}}
    for again in (PROMOTE, grown):
        _run(tmp_path, again, TRIP)
        assert _status(tmp_path) == {"ep-aaaaaaaaaaaa": "rejected", "ep-bbbbbbbbbbbb": ""}
        assert _cards(tmp_path) == {"eval:ep-bbbbbbbbbbbb"}
    assert eval_bot.load_proposals(tmp_path)["proposals"][0]["decision"]["reason"] == WHY


@pytest.mark.parametrize(("then", "now", "says"), [
    (PROMOTE, {"challenger": {"n_total": 64}}, "from 32 to 64"),
    (TRIP, {"tripped_at": "2027-01-02", "circuit_reason": "timeouts"}, "tripped_at"),
    (TRIP, {"tripped_at": "2026-12-25"}, "circuit_reason"),
    (SEED, {"regular_share": ["a", "c"], "candidate_unit_price_usd": 1.0}, "regular_share"),
    (REBALANCE, {"incumbent": {"n_total": 101}, "best_alternative": {"model": "luna"}}, "best_alternative"),
])
def test_it_returns_on_new_evidence_and_says_what_changed(
        tmp_path: Path, then: dict[str, Any], now: dict[str, Any], says: str) -> None:
    _run(tmp_path, then)
    eval_bot.reject(tmp_path, then["proposal_id"], reason=WHY, recorded_by="cli")
    assert set(_status(tmp_path).values()) == {"rejected"}
    _run(tmp_path, {**then, "evidence": now})
    (p,) = eval_bot.load_proposals(tmp_path)["proposals"]
    assert p["status"] == "pending" and "decision" not in p and says in p["returned_because"]
    assert p["returned_because"] in _digest(tmp_path)[f"eval:{then['proposal_id']}"].why_needed


def test_new_evidence_omits_active_rejection_decision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    secret = "shared-" + "s" * 30
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", secret)
    headers = {"X-API-Token": secret}
    client = TestClient(api_app.app)

    def run_trip(tripped_at: str) -> None:
        (tmp_path / "routing_circuit.json").write_text(json.dumps({
            "bug_security:LOW:fix-loop:grok-4.7": {
                "task_type": "bug_security", "tier": "LOW", "agent": "fix-loop:grok-4.7",
                "tripped": True, "tripped_at": tripped_at, "reason": "consecutive_failures=3 >= 3",
            }
        }), encoding="utf-8")
        eval_bot.run_eval_bot(tmp_path)

    run_trip("2026-12-25")
    (initial,) = [p for p in client.get("/audit/eval-proposals", headers=headers).json()["proposals"]
                  if p["kind"] == "investigate_circuit_trip"]
    pid = initial["proposal_id"]

    rej = client.post("/audit/chancellor/reject", json={"item_id": f"eval:{pid}", "reason": WHY}, headers=headers)
    assert rej.status_code == 200
    (rejected,) = [p for p in client.get("/audit/eval-proposals", headers=headers).json()["proposals"]
                   if p["proposal_id"] == pid]
    assert rejected["status"] == "rejected" and rejected["decision"]["decision"] == "rejected"

    run_trip("2027-01-02")
    (returned,) = [p for p in client.get("/audit/eval-proposals", headers=headers).json()["proposals"]
                   if p["proposal_id"] == pid]
    assert returned["status"] == "pending"
    assert "decision" not in returned
    assert "tripped_at" in returned["returned_because"]
    card = _digest(tmp_path)[f"eval:{pid}"]
    assert WHY in card.why_needed and "tripped_at" in card.why_needed

    reopened = client.post("/audit/chancellor/reject", json={"item_id": f"eval:{pid}", "reopen": True}, headers=headers)
    assert reopened.status_code == 200
    (cleared,) = [p for p in client.get("/audit/eval-proposals", headers=headers).json()["proposals"]
                  if p["proposal_id"] == pid]
    assert "decision" not in cleared and "prior_decision" not in cleared and "returned_because" not in cleared
    assert "status" not in cleared


def test_removed_evidence_is_new_evidence(tmp_path: Path) -> None:
    (tmp_path / eval_bot.DECISIONS_FILENAME).write_text(json.dumps({
        "proposal_id": "ep-removed", "decision": "rejected", "basis": {"circuit_reason": "timeouts"},
    }) + "\n", encoding="utf-8")
    proposal = {"proposal_id": "ep-removed", "kind": "unknown_kind"}
    (result,) = eval_bot.with_decisions(tmp_path, [proposal])
    assert result["status"] == "pending"
    assert result["returned_because"] == "changed since: circuit_reason"


def test_a_rejected_trip_does_not_hide_one_in_another_tier(tmp_path: Path) -> None:
    def trip(tier: str, at: str) -> dict[str, Any]:
        return {"task_type": "bug_security", "tier": tier, "agent": "fix-loop:grok-4.7", "tripped": True,
                "tripped_at": at, "reason": "consecutive_failures=3 >= 3"}

    def run(*trips: dict[str, Any]) -> dict[str, str]:
        (tmp_path / "routing_circuit.json").write_text(json.dumps(
            {f"bug_security:{t['tier']}:{t['agent']}": t for t in trips}), encoding="utf-8")
        found = [p for p in eval_bot.run_eval_bot(tmp_path)["proposals"] if p["kind"] == "investigate_circuit_trip"]
        return {p["proposal_id"]: p.get("status", "pending") for p in found}

    (first,) = run(trip("LOW", "2026-12-25"))
    eval_bot.reject(tmp_path, first, reason=WHY, recorded_by="cli")
    later = run(trip("LOW", "2026-12-25"), trip("MEDIUM", "2027-01-03"))
    assert later.pop(first) == "rejected" and list(later.values()) == ["pending"]


def test_a_rejected_promotion_stays_rejected_when_another_incumbent_costs_the_most(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "germline"
    config.mkdir()
    (config / "routing.yaml").write_text(json.dumps({"tasks": {"bug_security": {"LOW": {
        "regular_share": [{"model": "inc-a"}, {"model": "inc-b"}], "standby": [{"model": "new-c"}]}}}}), encoding="utf-8")

    def row(model: str, usd: float) -> dict[str, Any]:
        return {"model": model, "agent": f"fix-loop:{model}", "n_total": 40, "resolve_rate": 0.9, "resolve_ci_low": 0.8,
                "resolve_ci_high": 0.95, "usd_per_resolved": usd, "cleanup_overhead_ratio": 0.0, "cleanup_usd": 0.0,
                "initial_usd": usd, "total_lifecycle_usd": usd, "harm_events": 0, "circuit_tripped": False,
                "meets_accuracy_floor": True, "accuracy_proven": True}

    def promotion(usd_a: float, usd_b: float) -> dict[str, Any]:
        report = {"summary": {}, "groups": [{"task_type": "bug_security", "severity": "LOW", "ranked_models": [
            row("new-c", 1.0), row("inc-a", usd_a), row("inc-b", usd_b)]}]}
        monkeypatch.setattr(rankings, "compute_rankings", lambda *a, **k: report)
        proposals = eval_bot.run_eval_bot(tmp_path, config_dir=config)["proposals"]
        (found,) = [p for p in proposals if p["kind"] == "promote_to_regular_share"]
        return found

    first = promotion(1.5, 1.4)
    assert first["evidence"]["incumbent"]["model"] == "inc-a"
    eval_bot.reject(tmp_path, first["proposal_id"], reason=WHY, recorded_by="cli")
    again = promotion(1.4, 1.5)
    assert again["evidence"]["incumbent"]["model"] == "inc-b" and again["status"] == "rejected"


def test_the_order_of_a_list_is_not_new_evidence(tmp_path: Path) -> None:
    _run(tmp_path, SEED)
    eval_bot.reject(tmp_path, SEED["proposal_id"], reason=WHY, recorded_by="cli")
    _run(tmp_path, {**SEED, "evidence": {**SEED["evidence"], "regular_share": ["a", "b"]}})
    assert set(_status(tmp_path).values()) == {"rejected"}


def test_a_saved_status_never_outlives_the_decision(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE)
    eval_bot.reject(tmp_path, PROMOTE["proposal_id"], reason=WHY, recorded_by="cli")
    _run(tmp_path, *eval_bot.load_proposals(tmp_path)["proposals"])  # a caller that saves what it read
    eval_bot.reopen(tmp_path, PROMOTE["proposal_id"], recorded_by="cli")
    assert _status(tmp_path) == {"ep-aaaaaaaaaaaa": ""} and _cards(tmp_path) == {"eval:ep-aaaaaaaaaaaa"}
    with pytest.raises(ValueError, match="not rejected"):
        eval_bot.reopen(tmp_path, PROMOTE["proposal_id"], recorded_by="cli")


def test_undoing_a_saved_rejection_restores_the_status_the_proposal_had(tmp_path: Path) -> None:
    """A run that saves what it read overwrites status; undoing the rejection must put the earlier one back."""
    had = {**PROMOTE, "status": "closed"}
    other = {**TRIP, "status": "open"}
    _run(tmp_path, had, other)
    eval_bot.reject(tmp_path, had["proposal_id"], reason=WHY, recorded_by="cli")
    saved = eval_bot.load_proposals(tmp_path)["proposals"]
    assert saved[0]["status"] == "rejected" and saved[0]["base_status"] == "closed"
    assert saved[1]["status"] == "open" and "decision" not in saved[1] and "base_status" not in saved[1]
    _run(tmp_path, *saved)  # the original status now lives only in base_status
    assert _status(tmp_path)[had["proposal_id"]] == "rejected"

    eval_bot.reopen(tmp_path, had["proposal_id"], recorded_by="cli")
    assert _status(tmp_path) == {"ep-aaaaaaaaaaaa": "closed", "ep-bbbbbbbbbbbb": "open"}
    assert _cards(tmp_path) == {"eval:ep-bbbbbbbbbbbb"}

    eval_bot.reject(tmp_path, had["proposal_id"], reason=WHY, recorded_by="cli")
    _run(tmp_path, *eval_bot.load_proposals(tmp_path)["proposals"])
    (tmp_path / eval_bot.DECISIONS_FILENAME).unlink()  # decision gone: nothing rejected now
    assert _status(tmp_path) == {"ep-aaaaaaaaaaaa": "closed", "ep-bbbbbbbbbbbb": "open"}
    assert _cards(tmp_path) == {"eval:ep-bbbbbbbbbbbb"}


def test_a_missing_base_status_is_not_a_recorded_none(tmp_path: Path) -> None:
    """A saved decision with no base_status must keep the status it has, and must not record None over it.

    ``base_status`` absent means it was never recorded. A recorded None means the proposal had no status.
    Lifting a rejection must not confuse the two, and a still-rejected row must not overwrite a recorded value.
    """
    # Saved by a caller that kept the decision but never a base_status. Nothing rejects it now.
    had = {**PROMOTE, "status": "closed", "decision": {"decision": "rejected", "reason": WHY}}
    _run(tmp_path, had)
    loaded = eval_bot.load_proposals(tmp_path)["proposals"][0]
    assert loaded["status"] == "closed"
    assert "decision" not in loaded and "base_status" not in loaded
    assert _cards(tmp_path) == set()  # closed is not pending; a dropped status would show up

    # Rejection still in effect: record the status still on the row, do not invent None.
    (tmp_path / eval_bot.DECISIONS_FILENAME).write_text(json.dumps({
        "proposal_id": PROMOTE["proposal_id"], "decision": "rejected", "reason": WHY, "basis": {"n": 32},
    }) + "\n", encoding="utf-8")
    _run(tmp_path, had)
    saved = eval_bot.load_proposals(tmp_path)["proposals"]
    assert saved[0]["status"] == "rejected" and saved[0]["base_status"] == "closed"

    _run(tmp_path, *saved)  # the original status now lives only in base_status
    (tmp_path / eval_bot.DECISIONS_FILENAME).unlink()
    assert _status(tmp_path) == {"ep-aaaaaaaaaaaa": "closed"}
    assert _cards(tmp_path) == set()

    # A recorded None is the original absence, not a missing key: keep it, and lift back to no status.
    recorded_none = {**TRIP, "status": "rejected", "base_status": None,
                     "decision": {"decision": "rejected", "reason": WHY}}
    (tmp_path / eval_bot.DECISIONS_FILENAME).write_text(json.dumps({
        "proposal_id": TRIP["proposal_id"], "decision": "rejected", "reason": WHY,
        "basis": {"tripped_at": "2026-12-25", "circuit_reason": "timeouts"},
    }) + "\n", encoding="utf-8")
    _run(tmp_path, recorded_none)
    kept = eval_bot.load_proposals(tmp_path)["proposals"][0]
    assert kept["status"] == "rejected" and kept["base_status"] is None
    _run(tmp_path, kept)
    (tmp_path / eval_bot.DECISIONS_FILENAME).unlink()
    lifted = eval_bot.load_proposals(tmp_path)["proposals"][0]
    assert "status" not in lifted and "base_status" not in lifted and "decision" not in lifted


@pytest.mark.parametrize(("item", "reason", "says"), [
    ("ep-aaaaaaaaaaaa", "no", "at least 20"),
    ("ep-dddddddddddd", WHY, "no proposal"),
    ("pr:repo#1", WHY, "not an eval-bot proposal"),
])
def test_a_rejection_needs_a_reason_and_a_current_proposal(tmp_path: Path, item: str, reason: str, says: str) -> None:
    _run(tmp_path, PROMOTE)
    with pytest.raises(ValueError, match=says):
        eval_bot.reject(tmp_path, item, reason=reason, recorded_by="cli")
    assert not (tmp_path / eval_bot.DECISIONS_FILENAME).exists()


def test_an_unreadable_line_hides_nothing(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE, TRIP)
    (tmp_path / eval_bot.DECISIONS_FILENAME).write_bytes(b'{"proposal_id": "ep-aaaaaaaaaaaa", "deci\n\xff\n[]\n')
    assert _cards(tmp_path) == {"eval:ep-aaaaaaaaaaaa", "eval:ep-bbbbbbbbbbbb"}
    eval_bot.reject(tmp_path, TRIP["proposal_id"], reason=WHY, recorded_by="cli")
    assert _cards(tmp_path) == {"eval:ep-aaaaaaaaaaaa"}


def test_the_fallback_digest_leaves_a_rejected_proposal_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "auditor.chancellor", None)
    _run(tmp_path, PROMOTE, TRIP)
    eval_bot.reject(tmp_path, PROMOTE["proposal_id"], reason=WHY, recorded_by="cli")
    cards = governance_surfaces.get_chancellor_digest(tmp_path, limit=200, adr_root=tmp_path)["cards"]
    assert [c["item_id"] for c in cards if c["feed"] == "eval_proposals"] == ["eval:ep-bbbbbbbbbbbb"]


def test_the_card_gives_the_command_that_rejects_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    import cli

    _run(tmp_path, PROMOTE)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["ai-audit", "chancellor", "reject", "eval:ep-aaaaaaaaaaaa", "--why", WHY])
    cli.main()
    assert "rejected: ep-aaaaaaaaaaaa" in capsys.readouterr().out
    assert _cards(tmp_path) == set()
    monkeypatch.setattr(sys, "argv", ["ai-audit", "chancellor", "reopen", "ep-aaaaaaaaaaaa"])
    cli.main()
    assert _cards(tmp_path) == {"eval:ep-aaaaaaaaaaaa"}


def test_an_agents_token_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, set_limits) -> None:
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.6": "admin"}})  # an unlisted model gets no admin token
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-" + "s" * 30)
    _run(tmp_path, PROMOTE)
    token = agent_tokens.add("claude-code:claude-opus-5.6", "admin")
    client = TestClient(api_app.app)
    body = {"item_id": "eval:ep-aaaaaaaaaaaa", "reason": WHY}
    assert client.post("/audit/chancellor/reject", json=body, headers={"X-API-Token": token}).status_code == 403
    assert not (tmp_path / eval_bot.DECISIONS_FILENAME).exists()
    ok = client.post("/audit/chancellor/reject", json=body, headers={"X-API-Token": "shared-" + "s" * 30})
    assert ok.status_code == 200 and ok.json()["decision"] == "rejected"
    short = client.post("/audit/chancellor/reject", json={**body, "reason": "no"},
                        headers={"X-API-Token": "shared-" + "s" * 30})
    assert short.status_code == 422


@pytest.mark.parametrize(("rejected", "summarised", "outcome"), [
    ([PROMOTE], ["Look at grok"], "messaged"),
    ([PROMOTE, TRIP], [], "quiet"),
])
def test_the_paid_summary_and_the_run_record_leave_rejected_proposals_out(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejected: list[dict[str, Any]], summarised: list[str],
        outcome: str) -> None:
    _run(tmp_path, PROMOTE, TRIP)
    for p in rejected:
        eval_bot.reject(tmp_path, p["proposal_id"], reason=WHY, recorded_by="cli")
    monkeypatch.setattr(eval_bot, "run_eval_bot",
                        lambda out, **k: {**eval_bot.load_proposals(out), "proposal_count": 2})
    monkeypatch.setattr(governance_surfaces, "check_standing_agent_runnable", lambda *a, **k: (None, None))
    recorded: list[str] = []
    monkeypatch.setattr(governance_surfaces, "record_standing_agent_run",
                        lambda *a, outcome, **k: recorded.append(outcome) or {})
    prompts: list[str] = []

    governance_surfaces.run_eval_bot_surface(
        tmp_path, dry_run=False, use_llm=True, record_run=True,
        narrative_complete=lambda model, prompt: (prompts.append(prompt) or "Brief.", 0.01))

    assert len(prompts) == (1 if summarised else 0)
    assert all(s in prompts[0] for s in summarised)
    assert not any(p["summary"] in text for p in rejected for text in prompts)
    assert recorded == [outcome]


def test_a_rejection_ends_an_earlier_snooze(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE)
    item = f"eval:{PROMOTE['proposal_id']}"
    governance_surfaces.apply_chancellor_deferral(tmp_path, item_id=item, duration="14d")
    assert _cards(tmp_path) == set()
    governance_surfaces.decide_eval_proposal(tmp_path, item_id=item, reason=WHY, recorded_by="cli")
    _run(tmp_path, {**PROMOTE, "evidence": {"challenger": {"n_total": 64}}})
    assert _cards(tmp_path) == {item}


def test_a_models_counsel_keeps_why_it_is_back_and_the_command_that_rejects_it(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE)
    eval_bot.reject(tmp_path, PROMOTE["proposal_id"], reason=WHY, recorded_by="cli")
    _run(tmp_path, {**PROMOTE, "evidence": {"challenger": {"n_total": 64}}})
    item = f"eval:{PROMOTE['proposal_id']}"
    counsel = json.dumps({"cards": {item: {"why_needed": "Luna is cheaper.", "options": [
        {"id": "approve_proposal", "label": "Approve"}, {"id": "b", "label": "Reject it", "action": "Say no"}]}}})
    src = chancellor.DefaultChancellorSources(tmp_path, mirrors={}, forge=NoForge())
    (card,) = chancellor.build_digest(tmp_path, sources=src, feed="eval_proposals",
                                      llm_complete=lambda model, prompt: counsel).cards
    assert card.why_needed.startswith("Luna is cheaper.")
    assert WHY in card.why_needed and "from 32 to 64" in card.why_needed
    assert [o.id for o in card.options] == ["approve_proposal", "reject_proposal", "decide_later"]
    assert card.options[1].action.startswith(f"ai-audit chancellor reject {item} ")


def test_an_unreadable_later_decision_has_its_proposal_asked_again(tmp_path: Path) -> None:
    _run(tmp_path, PROMOTE, TRIP)
    for p in (PROMOTE, TRIP):
        eval_bot.reject(tmp_path, p["proposal_id"], reason=WHY, recorded_by="smk")
    assert set(_status(tmp_path).values()) == {"rejected"}
    eval_bot.reopen(tmp_path, PROMOTE["proposal_id"], recorded_by="smk")
    log = tmp_path / eval_bot.DECISIONS_FILENAME
    log.write_bytes(log.read_bytes()[:-12] + b"\n")  # the reopening, cut short after the id
    got = _status(tmp_path)
    assert got[PROMOTE["proposal_id"]] != "rejected" and got[TRIP["proposal_id"]] == "rejected"
    with log.open("a") as fh:
        fh.write('{"at": "2026-12\n')  # names no proposal: the others keep theirs
    assert _status(tmp_path)[TRIP["proposal_id"]] == "rejected"


def test_superseded_preserves_and_restores_base_status(tmp_path: Path) -> None:
    empty_cfg = tmp_path / "empty_cfg"
    empty_cfg.mkdir()
    proposal = {
        "proposal_id": "ep-superseded",
        "kind": "promote_to_regular_share",
        "task_type": "bug_security",
        "severity": "HIGH",
        "status": "pending",
        "proposed_yaml_snippet": "arms: []",
        "replaces": [{"task_type": "bug_security", "severity": "HIGH", "arms": ["a"]}],
    }
    (saved,) = eval_bot.with_decisions(tmp_path, [proposal], config_dir=empty_cfg)
    assert saved["status"] == "superseded"
    assert saved["base_status"] == "pending"
    assert saved.get("superseded_because")

    # On a subsequent read where the proposal is no longer superseded, original status is restored.
    saved.pop("proposed_yaml_snippet")
    (restored,) = eval_bot.with_decisions(tmp_path, [saved], config_dir=empty_cfg)
    assert restored["status"] == "pending"
    assert "superseded_because" not in restored

