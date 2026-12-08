"""The trust policy page (#546 task 1): built from what the code loads, so it can't drift from it.

The drift tests read each policy source themselves and fail when policy.json leaves something out: a new
autonomy.Config field, level, threshold, policy path, token scope, work route, evidence kind, gate or model tier.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, autonomy, limits, pack_loop, suspension, trailers, trust_eval, trust_metrics
from auditor import trust_policy, ui


@pytest.fixture
def policy(tmp_path: Path) -> dict:
    return trust_policy.build(tmp_path)


def _flat(policy: dict) -> str:
    return json.dumps(policy)


# ── drift: every policy source is on the page ────────────────────────────────

def test_every_config_field_is_a_setting_with_its_value_meaning_and_source(policy: dict) -> None:
    cfg = autonomy.load_config()
    settings = {s["key"]: s for s in policy["defines"]["settings"]}
    assert set(settings) == {f.name for f in dataclasses.fields(autonomy.Config)}
    for f in dataclasses.fields(autonomy.Config):
        s = settings[f.name]
        assert s["meaning"] and s["source"], f.name
        assert s["value"] == trust_policy._jsonable(getattr(cfg, f.name))


def test_every_level_is_shown_with_what_it_permits(policy: dict) -> None:
    levels = policy["unlocks"]["levels"]
    assert [lv["level"] for lv in levels] == list(autonomy.LEVELS)
    assert all(lv["permits"] and lv["reached"] for lv in levels)
    assert set(trust_policy.LEVEL_PERMITS) == set(autonomy.LEVELS)
    cfg = autonomy.load_config()
    marks = {m: lv["level"] for lv in levels for m in lv["marks"]}
    assert marks == {"default": cfg.default, "floor": cfg.floor, "ceiling": cfg.ceiling}


def test_every_threshold_is_shown_with_its_limit(policy: dict) -> None:
    cfg = autonomy.load_config()
    shown = {t["key"]: t for t in policy["defines"]["thresholds"]}
    assert set(shown) == set(autonomy.THRESHOLDS) | set(cfg.thresholds)
    assert set(trust_policy.THRESHOLD_MEANING) == set(autonomy.THRESHOLDS)
    for k, t in shown.items():
        assert t["limit"] == cfg.thresholds[k] and t["meaning"], k


def test_every_policy_path_and_irreversible_entry_is_shown(policy: dict) -> None:
    cfg = autonomy.load_config()
    o = policy["overrides"]
    assert o["policy_paths"]["paths"] == list(autonomy.POLICY_PATHS)
    assert o["irreversible"]["classes"] == sorted(cfg.irreversible_classes)
    assert o["irreversible"]["paths"] == list(cfg.irreversible_paths)
    assert o["irreversible"]["title_patterns"] == [p.pattern for p in cfg.irreversible_titles]
    assert o["config_overrides"]["entries"] == trust_policy._jsonable(list(cfg.overrides))


def test_every_token_scope_work_route_and_model_cap_is_shown(policy: dict) -> None:
    t = policy["unlocks"]["tokens"]
    assert [s["scope"] for s in t["scopes"]] == list(agent_tokens.SCOPES)
    assert set(agent_tokens.SCOPE_PERMITS) == set(agent_tokens.SCOPES)
    assert all(s["permits"] for s in t["scopes"])
    assert {(r["method"], r["route"]) for r in t["work_routes"]} == set(agent_tokens.WORK_ROUTES)
    assert {r["model"]: r["max_scope"] for r in t["max_scope_by_model"]} == limits.max_scope_by_model()


def test_every_evidence_kind_has_a_description(policy: dict) -> None:
    assert set(trailers.EVIDENCE_NEEDS) == set(trailers.EVIDENCE_KINDS)
    shown = policy["defines"]["evidence_kinds"]
    assert [e["kind"] for e in shown] == list(trailers.EVIDENCE_KINDS)
    assert all(e["needs"] for e in shown)


def test_every_gate_is_shown_with_its_threshold_and_minimum_sample(policy: dict) -> None:
    defined = trust_eval.build_gates(None, None)
    shown = {g["id"]: g for g in policy["gates"]["gates"]}
    assert list(shown) == [g.id for g in defined]
    for g in defined:
        assert (shown[g.id]["op"], shown[g.id]["threshold"], shown[g.id]["min_n"]) == (g.op, g.threshold, g.min_n)
        assert shown[g.id]["informational"] == (g.id in trust_eval.INFORMATIONAL)


def test_every_model_tier_and_its_models_are_shown(policy: dict) -> None:
    tiers = policy["unlocks"]["model_tiers"]
    models = {m for r in tiers["rules"] for m in r["models"]}
    assert {pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU} <= models
    assert set(pack_loop.LOW_TRIAL_ARMS) <= models
    assert tiers["low_trial_salt"] == pack_loop.LOW_TRIAL_SALT
    text = _flat(tiers)
    for sev in (*pack_loop.OPUS_SEVERITIES, *pack_loop.SONNET_SEVERITIES, *pack_loop.LOW_TRIAL_SEVERITIES,
                *pack_loop.SECURITY_CLASSES):
        assert sev in text, sev


def test_the_tier_data_is_what_route_does() -> None:
    """The constants the page shows are the ones route() follows: a non-security pick of each severity goes where
    the data says, and a LOW pick's arm is the one its hash picks."""
    def pick(pid: str, sev: str) -> pack_loop.Pick:
        return pack_loop.Pick(id=pid, repo="r", severity=sev, score=0.5, status="open", checkout="/x/r",
                              title="Typo in a log line")

    for sev in pack_loop.OPUS_SEVERITIES:
        assert pack_loop.route(pick("p", sev)).model == pack_loop.MODEL
    for sev in pack_loop.SONNET_SEVERITIES:
        assert pack_loop.route(pick("p", sev)).model == pack_loop.SONNET
    for sev in pack_loop.LOW_TRIAL_SEVERITIES:
        for i in range(20):
            pid = f"pack-r-{i}"
            h = int(hashlib.sha256(f"{pack_loop.LOW_TRIAL_SALT}:{pid}".encode()).hexdigest(), 16)
            assert pack_loop.route(pick(pid, sev)).model == pack_loop.LOW_TRIAL_ARMS[h % len(pack_loop.LOW_TRIAL_ARMS)]


def test_maturity_window_and_identity_are_stated_with_their_sources(policy: dict) -> None:
    text = _flat(policy["earned"])
    assert f"{trust_metrics.REVERT_WINDOW_DAYS} days" in text and "REVERT_WINDOW_DAYS" in text
    assert "SCOPE_WINDOW_PRS" in text
    identity = _flat(policy["defines"]["identity"])
    assert "merge_trust" in identity and "trailers" in identity and "#546" in identity


def test_every_item_names_its_source(policy: dict) -> None:
    def walk(x, where="") -> list[str]:
        if isinstance(x, list):
            return [m for i, v in enumerate(x) for m in walk(v, f"{where}[{i}]")]
        if not isinstance(x, dict):
            return []
        missing = [where] if ({"key", "kind", "scope", "level", "rule", "when", "route", "id", "model", "where"} & set(x)
                              and "source" not in x and "/suspensions/" not in where) else []
        return missing + [m for k, v in x.items() for m in walk(v, f"{where}/{k}")]

    assert walk({k: v for k, v in policy.items() if k != "overrides"}) == []
    assert walk({k: v for k, v in policy["overrides"].items() if k != "suspensions"}) == []


# ── live values, not copies ──────────────────────────────────────────────────

def test_the_document_follows_the_config_and_the_records(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "autonomy.yaml"
    cfg.write_text("default: report\nfloor: report\nceiling: ready_pr\nwindow_prs: 7\n"
                   "overrides:\n  - {repo: r1, level: report, reason: freeze for the release}\n")
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(cfg))
    suspension.suspend(reason="a seeded suspension for the policy page", repo="r2", output_dir=tmp_path)
    (tmp_path / trust_eval.REPORT_NAME).write_text(json.dumps(
        {"at": "2026-12-08T00:00:00+00:00", "gates": [{"id": "trust.reverted", "status": "fail", "value": 0.1, "n": 30}]}))
    p = trust_policy.build(tmp_path)
    settings = {s["key"]: s for s in p["defines"]["settings"]}
    assert settings["window_prs"]["value"] == 7 and settings["window_prs"]["source"] == f"{cfg}: window_prs"
    assert p["earned"]["start"]["level"] == "report"
    assert p["overrides"]["config_overrides"]["entries"][0]["repo"] == "r1"
    assert [s["repo"] for s in p["overrides"]["suspensions"]["active"]] == ["r2"]
    assert p["earned"]["window_mismatch"]  # the metrics window (SCOPE_WINDOW_PRS) no longer matches window_prs
    gates = {g["id"]: g for g in p["gates"]["gates"]}
    assert (gates["trust.reverted"]["status"], gates["trust.reverted"]["n"]) == ("fail", 30)
    assert gates["evidence.lint_only"]["status"] is None  # not in the report: not evaluated, never a pass
    assert p["gates"]["evaluated_at"] == "2026-12-08T00:00:00+00:00"


def test_zero_tolerance_gates_are_marked_as_suspending(policy: dict) -> None:
    for g in policy["gates"]["gates"]:
        perfect = (g["op"], g["threshold"]) in (("<=", 0.0), (">=", 1.0))
        assert g["suspends_on_fail"] == (perfect and not g["informational"]), g["id"]


# ── the route and the page ───────────────────────────────────────────────────

def test_the_route_serves_the_document_read_only(client: TestClient) -> None:
    r = client.get("/audit/trust/policy.json")
    assert r.status_code == 200
    body = r.json()
    assert set(body) >= {"defines", "earned", "unlocks", "overrides", "gates"}
    assert client.post("/audit/trust/policy.json").status_code == 405


def test_a_bad_autonomy_config_is_an_error_not_an_empty_policy(client: TestClient, tmp_path: Path, monkeypatch) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("default: nonsense\n")
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(bad))
    r = client.get("/audit/trust/policy.json")
    assert r.status_code == 500 and "autonomy config" in r.json()["detail"]


def test_the_page_uses_the_shell_and_is_linked_from_the_trust_page(client: TestClient) -> None:
    r = client.get("/ui/trust/policy")
    assert r.status_code == 200 and 'aria-current="page">Trust</a>' in r.text
    assert "/audit/trust/policy.json" in r.text
    for heading in ("What defines trust", "How it is earned", "What it unlocks", "What overrides it",
                    "Reliability gates"):
        assert f"<h2>{heading}</h2>" in r.text
    assert 'href="/ui/trust/policy"' in (ui.STATIC_DIR / "trust.html").read_text(encoding="utf-8")


def test_the_routes_are_in_the_api_docstring() -> None:
    from auditor import audit_api

    doc = audit_api.__doc__ or ""
    assert "GET  /ui/trust/policy " in doc and "GET  /audit/trust/policy.json " in doc


def test_a_seeded_new_policy_item_shows_up_without_a_description(tmp_path: Path, monkeypatch) -> None:
    """The document lists what the sources hold, not a copy: a kind, scope or policy path added to a source
    appears at once, and one with no line to say what it means is shown blank, which the checks above refuse."""
    monkeypatch.setattr(trailers, "EVIDENCE_KINDS", (*trailers.EVIDENCE_KINDS, "seeded_kind"))
    monkeypatch.setattr(agent_tokens, "SCOPES", (*agent_tokens.SCOPES, "seeded_scope"))
    monkeypatch.setattr(autonomy, "POLICY_PATHS", (*autonomy.POLICY_PATHS, "seeded/policy.py"))
    p = trust_policy.build(tmp_path)
    kinds = {e["kind"]: e["needs"] for e in p["defines"]["evidence_kinds"]}
    scopes = {s["scope"]: s["permits"] for s in p["unlocks"]["tokens"]["scopes"]}
    assert kinds["seeded_kind"] == "" and scopes["seeded_scope"] == ""
    assert "seeded/policy.py" in p["overrides"]["policy_paths"]["paths"]
    assert set(trailers.EVIDENCE_NEEDS) != set(trailers.EVIDENCE_KINDS)  # what the drift test asserts fails


def test_each_outside_models_share_tier_and_agent_are_shown(set_limits) -> None:
    from auditor import trust_policy

    set_limits({"pack_loop.outside.xai/grok-4.7.tier": "sonnet", "pack_loop.outside.xai/grok-4.7.share_pct": 10,
                "spend.pack_loop_night_usd.xai": 1})
    tiers = trust_policy._model_tiers()
    rows = [r for r in tiers["rules"] if r["tier"] == "outside"]
    assert [(r["models"], r["agents"]) for r in rows] == [(["xai/grok-4.7"], ["fix-loop:grok-4.7"])]
    assert rows[0]["when"].startswith("10% of the remaining packs of severity MEDIUM or LOW or INFO")
    assert "$1 a night for xai" in rows[0]["when"] and "pack_loop.outside" in rows[0]["source"]
    assert tiers["outside_salt"] == pack_loop.OUTSIDE_SALT
    order = [r["tier"] for r in tiers["rules"]]
    assert order.index("outside") > order.index("opus") and order.index("outside") < order.index("sonnet")
