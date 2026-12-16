"""The trust policy page (#546 task 1): built from what the code loads, so it can't drift from it.

The drift tests read each policy source themselves and fail when policy.json leaves something out: a new
autonomy.Config field, rank, tier, tolerance, harm label, effectiveness signal, sensitive entry, policy path, token
scope, work route, evidence kind, gate or model tier.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, autonomy, limits, pack_loop, suspension, trailers, trust_eval
from auditor import trust_policy, ui


@pytest.fixture
def policy(tmp_path: Path) -> dict:
    return trust_policy.build(tmp_path)


def _flat(policy: dict) -> str:
    return json.dumps(policy)


# ── drift: every policy source is on the page ────────────────────────────────

def test_every_config_field_is_a_setting_with_its_value_meaning_and_source(policy: dict) -> None:
    cfg = autonomy.load_config()
    keys = [s["key"] for s in policy["defines"]["settings"]]
    assert len(keys) == len(set(keys)), "a setting is defined more than once"
    settings = {s["key"]: s for s in policy["defines"]["settings"]}
    assert set(settings) == {f.name for f in dataclasses.fields(autonomy.Config)}
    for f in dataclasses.fields(autonomy.Config):
        s = settings[f.name]
        assert s["meaning"] and s["source"], f.name
        assert s["value"] == trust_policy._jsonable(getattr(cfg, f.name))


def test_duplicate_setting_definition_fails_the_drift_check(policy: dict) -> None:
    # A second, wrong copy listed first: a dict keeps only the last entry, so a silent collapse would let it pass.
    settings = policy["defines"]["settings"]
    policy["defines"]["settings"] = [dict(settings[0], meaning="")] + settings
    with pytest.raises(AssertionError):
        test_every_config_field_is_a_setting_with_its_value_meaning_and_source(policy)


def test_every_rank_is_shown_with_what_it_permits_and_its_old_level(policy: dict) -> None:
    ranks = policy["unlocks"]["ranks"]
    assert [r["rank"] for r in ranks] == list(autonomy.RANKS)
    assert all(r["permits"] and r["reached"] for r in ranks)
    assert set(trust_policy.RANK_PERMITS) == set(autonomy.RANKS)
    assert {r["rank"]: r["level"] for r in ranks} == autonomy.LEVEL_OF_RANK
    cfg = autonomy.load_config()
    marks = {m: r["rank"] for r in ranks for m in r["marks"]}
    assert marks == {"default": cfg.default, "floor": cfg.floor, "ceiling": cfg.ceiling}


def test_every_tier_is_shown_with_its_severities_n_and_bound(policy: dict) -> None:
    from auditor import binomial, risk

    cfg = autonomy.load_config()
    *rows, unknown = policy["defines"]["tiers"]
    shown = {t["tier"]: t for t in rows}
    assert [t["tier"] for t in rows] == list(risk.TIERS)
    assert unknown["tier"] == risk.UNKNOWN_SEVERITY_TIER
    for tier, t in shown.items():
        assert t["severities"] == list(risk.SEVERITIES[tier]), tier
        assert t["n"] == cfg.earn[tier] and t["meaning"], tier
        assert t["failure_rate_bound"] == round(binomial.interval(0, cfg.earn[tier])[1], 4), tier
        assert t["tolerance"] == cfg.effectiveness_tolerance[tier], tier


def test_both_signals_are_shown_from_the_config_with_every_number(policy: dict) -> None:
    from auditor import harm_labels

    cfg = autonomy.load_config()
    harm = _flat(policy["defines"]["harm"])
    assert "any date" in harm and "blocks promotion" in harm and "never demotes" in harm
    assert {r["key"] for r in policy["defines"]["harm"] if "key" in r} == set(harm_labels.LABELS)
    for t, n in cfg.earn.items():
        assert f"{t} {n}" in harm, t
    eff = policy["defines"]["effectiveness"]
    applies = [r for r in eff if "key" in r and r["applies"]]
    assert [r["key"] for r in applies] == [cfg.effectiveness_signal]
    assert {r["key"] for r in eff if "key" in r} == set(autonomy.RECURRENCE_RULE_MEANING)
    text = _flat(eff)
    assert f"last {cfg.effectiveness_window} packs" in text and f"Under {cfg.effectiveness_min_sample} packs" in text
    assert "upper bound" in text and "lower bound" in text and "short" in text
    for tol in cfg.effectiveness_tolerance.values():
        assert f"{tol:.0%}" in text


def test_the_state_shows_each_units_verdict_prior_and_the_pending_harm_candidates(tmp_path: Path) -> None:
    unit = {"agent": "claude-code:x", "tier": "LOW", "rank": "pr", "earned": "pr", "run": 4, "n": 30, "harms": 0,
            "candidates": ["u@abc"], "effectiveness": {"verdict": "short", "came_back": 1, "packs": 12, "rate": 0.0833,
                                                       "lower": 0.004, "upper": 0.34, "tolerance": 0.06},
            "prior": {"text": "before records (by trailer, never added in): 9 PRs, 1 reverted"}}
    (tmp_path / autonomy.STATE_NAME).write_text(json.dumps({"generated_at": "2026-12-08T00:00:00+00:00",
                                                            "units": {"claude-code:x/LOW": unit}}))
    (tmp_path / "trust.json").write_text(json.dumps({"by_unit": {"claude-code:x/LOW": {
        "agent": "claude-code:x", "tier": "LOW", "prs": [
            {"url": "u", "attribution": "verified", "fix_commits": [{"sha": "abc", "at": "2026-12-01", "subject": "fix"}]},
            {"url": "v", "attribution": "before_record", "fix_commits": [{"sha": "def", "at": "2026-11-01"}]}]}}}))
    st = trust_policy.build(tmp_path)["state"]
    (row,) = st["units"]
    assert (row["verdict"], row["came_back"], row["packs"], row["upper"], row["candidates"]) == ("short", 1, 12, 0.34, 1)
    assert row["prior"].startswith("before records")
    assert (st["pending_harm_candidates"], st["pending_harm_candidates_verified"]) == (2, 1)
    assert st["refreshed_at"] == "2026-12-08T00:00:00+00:00"


def test_every_policy_path_and_sensitive_entry_is_shown(policy: dict) -> None:
    from auditor import risk

    cfg = autonomy.load_config()
    o = policy["overrides"]
    assert o["policy_paths"]["paths"] == list(autonomy.POLICY_PATHS)
    assert o["sensitive"]["classes"] == sorted(cfg.sensitive_classes)
    assert o["sensitive"]["security_classes"] == sorted(risk.SECURITY_CLASSES)
    assert o["sensitive"]["paths"] == list(cfg.sensitive_paths)
    assert o["sensitive"]["title_patterns"] == [p.pattern for p in cfg.sensitive_titles]
    assert o["sensitive"]["security_title_pattern"] == risk.SECURITY_TITLE.pattern
    assert o["sensitive"]["cap"] == o["policy_paths"]["cap"] == "pr"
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
    from auditor import comparisons

    tiers = policy["unlocks"]["model_tiers"]
    models = {m for r in tiers["rules"] for m in r["models"]}
    assert {pack_loop.MODEL, pack_loop.SONNET, pack_loop.HAIKU} <= models
    assert set(comparisons.models()) <= models
    text = _flat(tiers)
    for sev in (*pack_loop.OPUS_SEVERITIES, *pack_loop.SONNET_SEVERITIES, *pack_loop.LOW_SEVERITIES,
                *pack_loop.SECURITY_CLASSES):
        assert sev in text, sev


def test_every_comparison_is_a_policy_source_on_the_page(policy: dict) -> None:
    """config/comparisons.yaml decides which model works which pack: each comparison is on the page with its tier,
    salt, deal, start and every arm, and names its source."""
    from auditor import comparisons

    loaded = comparisons.load()
    assert loaded, "the checked-in comparisons file declares the LOW trial and the outside shares"
    tiers = policy["unlocks"]["model_tiers"]
    shown = {c["name"]: c for c in tiers["comparisons"]}
    assert list(shown) == [c.name for c in loaded]
    for c in loaded:
        s = shown[c.name]
        assert (s["tier"], s["salt"], s["deal"], s["start"]) == (c.tier, c.salt, c.deal_rule,
                                                                 c.start.isoformat() if c.start else None)
        assert [(a["agent"], a["model"], a["share_pct"]) for a in s["arms"]] == [
            (a.agent, a.model, a.share_pct) for a in c.arms]
        assert s["source"].endswith(f"comparisons.yaml: comparisons[{c.name}]")
    rules = [r for r in tiers["rules"] if r["tier"] == "compare"]
    assert [r["comparison"] for r in rules] == [c.name for c in loaded]
    assert all("comparisons.yaml" in r["source"] for r in rules)
    assert tiers["comparisons_source"].endswith("comparisons.yaml")


def test_the_tier_data_is_what_route_does() -> None:
    """The constants the page shows are the ones route() follows: a non-security pick of each severity goes where
    the data says, and a LOW pick's arm is the one its comparisons' hashes pick."""
    from auditor import comparisons

    def pick(pid: str, sev: str) -> pack_loop.Pick:
        return pack_loop.Pick(id=pid, repo="r", severity=sev, score=0.5, status="open", checkout="/x/r",
                              title="Typo in a log line")

    for sev in pack_loop.OPUS_SEVERITIES:
        assert pack_loop.route(pick("p", sev)).model == pack_loop.MODEL
    trial = comparisons.by_name("low-haiku-vs-sonnet-1")
    for sev in pack_loop.LOW_SEVERITIES:
        for i in range(20):
            pid = f"pack-r-{i}"  # repo r never opted in to outside models: every LOW pick falls to the trial
            h = int(hashlib.sha256(f"{trial.salt}:{pid}".encode()).hexdigest(), 16)
            assert pack_loop.route(pick(pid, sev)).model == trial.arms[h % len(trial.arms)].model


def test_maturity_earning_and_identity_are_stated_with_their_sources(policy: dict) -> None:
    cfg = autonomy.load_config()
    text = _flat(policy["earned"])
    assert f"{cfg.mature_days} days" in text and "mature_days" in text
    assert "verified" in text and "never below the floor" in text.lower() and "every tier" in text.lower()
    assert "prior, never added in" in text
    assert "Cost never moves a rank" in text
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
    cfg.write_text("default: report\nfloor: report\nceiling: pr\nmature_days: 9\nearn: {LOW: 5, MEDIUM: 6, HIGH: 7}\n"
                   "predecessors: {'claude-code:claude-opus-6': 'claude-code:claude-opus-5.5'}\n"
                   "overrides:\n  - {repo: r1, rank: report, reason: freeze for the release}\n")
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))  # the pytest seam: config/ only in production
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(cfg))
    suspension.suspend(reason="a seeded suspension for the policy page", repo="r2", output_dir=tmp_path)
    (tmp_path / trust_eval.REPORT_NAME).write_text(json.dumps(
        {"at": "2026-12-08T00:00:00+00:00", "gates": [{"id": "trust.reverted", "status": "fail", "value": 0.1, "n": 30}]}))
    p = trust_policy.build(tmp_path)
    settings = {s["key"]: s for s in p["defines"]["settings"]}
    assert settings["mature_days"]["value"] == 9 and settings["mature_days"]["source"] == f"{cfg}: mature_days"
    assert [t["n"] for t in p["defines"]["tiers"][:3]] == [5, 6, 7]
    assert p["earned"]["start"]["rank"] == "report"
    assert "9 days" in _flat(p["earned"])
    assert (p["earned"]["predecessors"][0]["new"], p["earned"]["predecessors"][0]["replaces"]) == (
        "claude-code:claude-opus-6", "claude-code:claude-opus-5.5")
    assert p["overrides"]["config_overrides"]["entries"][0]["repo"] == "r1"
    assert [s["repo"] for s in p["overrides"]["suspensions"]["active"]] == ["r2"]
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
    monkeypatch.setattr(autonomy, "ALLOWED_ROOTS", (tmp_path,))  # the pytest seam: config/ only in production
    monkeypatch.setenv("AI_AUDIT_AUTONOMY_CONFIG", str(bad))
    r = client.get("/audit/trust/policy.json")
    assert r.status_code == 500 and "autonomy config" in r.json()["detail"]


def test_the_page_uses_the_shell_and_is_linked_from_the_trust_page(client: TestClient) -> None:
    r = client.get("/ui/trust/policy")
    assert r.status_code == 200 and '<a href="/ui/trust/policy" aria-current="page">Trust policy</a>' in r.text
    assert 'aria-current="page">Trust</a>' not in r.text
    assert "/audit/trust/policy.json" in r.text
    for heading in ("What defines trust", "How it is earned", "What it unlocks", "What overrides it",
                    "Reliability gates"):
        assert f"<h2>{heading}</h2>" in r.text
    assert 'href="/ui/trust/policy"' in (ui.STATIC_DIR / "trust.html").read_text(encoding="utf-8")


def test_the_menu_links_the_policy_page_right_after_trust(client: TestClient) -> None:
    paths = [p for p, _ in ui.NAV_ITEMS]
    assert paths[paths.index("/ui/trust"):][:3] == ["/ui/trust", "/ui/trust/comparisons", "/ui/trust/policy"]
    page = client.get("/ui/trust").text
    assert '<a href="/ui/trust" aria-current="page">Status</a>' in page and '<a href="/ui/trust/policy">Trust policy</a>' in page


def test_the_page_says_a_person_does_not_merge_here(client: TestClient) -> None:
    """The merge form only copies the agent's line; the page says who does what, so a grant isn't read as a merge."""
    text = client.get("/ui/trust/policy").text
    assert 'id="merge-who"' in text and 'id="grants-who"' in text
    assert "Nothing on this page merges a PR" in text
    assert "After a grant, nothing merges until the agent asks" in text
    assert "A grant merges nothing by itself" in text and "merge the PR on GitHub yourself" in text


def test_grant_expiry_renders_as_a_future_time_with_the_exact_time_as_title() -> None:
    """ui.js has no JS test runner here: this pins the wiring, not UI.until's arithmetic."""
    page = (ui.STATIC_DIR / "trust_policy.html").read_text(encoding="utf-8")
    assert "UI.ago(r.expires)" not in page
    assert '`<span title="${esc(r.expires || "")}">${esc(UI.until(r.expires))}</span>`' in page
    js = (ui.STATIC_DIR / "ui.js").read_text(encoding="utf-8")
    assert "until(iso) {" in js and '"expired"' in js


def test_the_routes_are_in_the_api_docstring() -> None:
    from auditor import audit_api

    doc = audit_api.__doc__ or ""
    assert "GET  /ui/trust/policy " in doc and "GET  /audit/trust/policy.json " in doc
    assert "GET  /ui/trust/comparisons " in doc and "GET  /audit/trust/comparisons.json " in doc
    assert "GET  /audit/trust/comparisons/assign " in doc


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


def test_each_outside_models_share_tier_and_agent_are_shown(set_limits, set_comparisons) -> None:
    from auditor import trust_policy

    set_comparisons('comparisons:\n  - name: outside-medium\n    tier: MEDIUM\n    salt: outside-1\n    arms:\n'
                    '      - {agent: "fix-loop:grok-4.7", model: xai/grok-4.7, share_pct: 10}\n')
    set_limits({"spend.pack_loop_night_usd.xai": 1})
    tiers = trust_policy._model_tiers()
    rows = [r for r in tiers["rules"] if r["tier"] == "compare"]
    assert [(r["models"], r["agents"]) for r in rows] == [(["xai/grok-4.7"], ["fix-loop:grok-4.7"])]
    assert "outside-medium" in rows[0]["when"] and "past 10% the pack falls through" in rows[0]["when"]
    assert "comparisons.yaml: comparisons[outside-medium]" in rows[0]["source"]
    (c,) = tiers["comparisons"]
    assert c["arms"][0]["night_budget_usd"] == 1 and c["arms"][0]["outside"] and c["salt"] == "outside-1"
    order = [r["tier"] for r in tiers["rules"]]
    assert order.index("compare") > order.index("opus") and order.index("compare") < order.index("sonnet")


def test_the_policy_page_links_the_comparisons_page_and_the_nav_lists_it(client: TestClient) -> None:
    text = client.get("/ui/trust/policy").text
    assert 'href="/ui/trust/comparisons"' in text and 'id="comparisons"' in text
    assert "/ui/trust/comparisons" in [p for p, _ in ui.NAV_ITEMS]


def test_the_policy_file_is_named_relative_to_the_checkout(monkeypatch) -> None:
    """Read from the checkout's root since #836, the suite's file is still named config/autonomy.yaml, not a server path."""
    monkeypatch.delenv("AI_AUDIT_AUTONOMY_CONFIG", raising=False)
    assert trust_policy._autonomy_config_path() == "config/autonomy.yaml"
