"""Tests for Phase 3.2 outcome-learned ``bug_security`` sub-class routing and Chancellor proposals."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from auditor import (
    agents_config,
    eval_bot,
    lifecycle_cost,
    pack_loop,
    pre_escalation,
    rankings,
    risk,
    task_routing,
)
from auditor.profile import REPO_ROOT


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _session_row(
    pack_id: str,
    *,
    agent: str,
    model: str,
    finding_class: str,
    severity: str = "MEDIUM",
    kind: str = "bughunt",
    cost_usd: float = 0.05,
    resolved: bool = True,
    started_at: str = "2026-12-26T01:00:00+00:00",
) -> dict[str, Any]:
    return {
        "session_id": f"sess-{pack_id}-{model}",
        "started_at": started_at,
        "agent": agent,
        "model": model,
        "cost_usd": cost_usd,
        "status_after": "resolved" if resolved else "open",
        "result_line": "RESULT: resolved" if resolved else "RESULT: gave_up",
        "pr_url": f"https://github.com/smk762/demo/pull/{pack_id}",
        "pick": {
            "id": pack_id,
            "repo": "demo",
            "severity": severity,
            "kind": kind,
            "finding_class": finding_class,
            "title": f"finding {pack_id}",
        },
    }


def test_bug_security_subclass_classification_is_deterministic() -> None:
    assert risk.BUG_SECURITY_SUBCLASSES == (
        "concurrency_async",
        "boundary_validation",
        "resource_lifecycle",
        "test_repair",
        "general",
    )
    for cls_id in ("race_condition", "blocking_io_async", "stale_state"):
        assert risk.classify_bug_security_subclass(cls_id) == "concurrency_async"
    for cls_id in ("missing_validation", "undecodable_input", "path_traversal", "ssrf", "injection", "fail_open"):
        assert risk.classify_bug_security_subclass(cls_id) == "boundary_validation"
    for cls_id in ("resource_leak", "unbounded_resource", "missing_timeout"):
        assert risk.classify_bug_security_subclass(cls_id) == "resource_lifecycle"
    assert risk.classify_bug_security_subclass("test_quality") == "test_repair"
    for cls_id in ("", "logic_error", "unhandled_error", "silent_failure", "unknown_class"):
        assert risk.classify_bug_security_subclass(cls_id) == "general"


def test_routing_loaders_support_optional_subclasses_and_enforce_last_resort_barrier(tmp_path: Path) -> None:
    doc = yaml.safe_load((REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))
    doc["trials"] = []
    doc["tasks"]["bug_security"]["subclasses"] = {
        "concurrency_async": {
            "MEDIUM": {
                "salt": "bs-concurrency-med-v1",
                "standby_pct": 0,
                "regular_share": [
                    {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 100},
                ],
                "standby": [],
            }
        },
        "test_repair": {
            "LOW": {
                "salt": "bs-test-repair-low-v1",
                "standby_pct": 0,
                "regular_share": [
                    {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5", "share_pct": 100},
                ],
                "standby": [],
            }
        },
    }
    cfg_path = tmp_path / "routing.yaml"
    cfg_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    # 1. Both loaders accept valid subclass overrides, and a MEDIUM subclass override to Opus never expels Opus from frontier_models
    ac_cfg = agents_config.load_routing_config(cfg_path)
    assert ac_cfg.policy_for("bug_security", "MEDIUM", subclass="concurrency_async").salt == "bs-concurrency-med-v1"
    assert ac_cfg.policy_for("bug_security", "MEDIUM", subclass="resource_lifecycle").salt == "bug-security-medium-v1"
    assert "claude-opus-5-6" in pre_escalation.frontier_models(cfg_path)
    assert pre_escalation.is_frontier_agent("claude-code:claude-opus-5.6", cfg_path) is True

    pick_race = pack_loop.Pick(
        id="pack-race-1",
        repo="demo",
        severity="MEDIUM",
        score=0.6,
        status="open",
        checkout=str(tmp_path),
        title="TOCTOU race on cache map",
        kind="nightly",
        finding_class="race_condition",
    )
    pick_leak = pack_loop.Pick(
        id="pack-leak-1",
        repo="demo",
        severity="MEDIUM",
        score=0.6,
        status="open",
        checkout=str(tmp_path),
        title="Socket handle left open",
        kind="nightly",
        finding_class="resource_leak",
    )

    r_race = pack_loop.route_with_task_policy(
        pick_race,
        routing_cfg=cfg_path,
        public_repo=True,
        allow_outside_models=True,
    )
    assert r_race.model == "claude-opus-5-6"
    assert r_race.deal["subclass"] == "concurrency_async"
    assert r_race.deal["subclass_override"] is True

    # Unconfigured subclass falls back seamlessly to parent tasks.bug_security.MEDIUM
    r_leak = pack_loop.route_with_task_policy(
        pick_leak,
        routing_cfg=cfg_path,
        public_repo=True,
        allow_outside_models=True,
    )
    assert r_leak.deal["subclass"] == "resource_lifecycle"
    assert r_leak.deal["subclass_override"] is False
    assert r_leak.deal["salt"] == "bug-security-medium-v1"

    # 2. Unknown subclass name is rejected by both loaders
    bad_sub = copy.deepcopy(doc)
    bad_sub["tasks"]["bug_security"]["subclasses"]["made_up_family"] = bad_sub["tasks"]["bug_security"]["subclasses"]["test_repair"]
    bad_sub_path = tmp_path / "bad_sub.yaml"
    bad_sub_path.write_text(yaml.safe_dump(bad_sub, sort_keys=False), encoding="utf-8")
    with pytest.raises(agents_config.AgentsConfigError, match="made_up_family"):
        agents_config.load_routing_config(bad_sub_path)
    with pytest.raises(task_routing.RoutingConfigError, match="made_up_family"):
        pack_loop.route_with_task_policy(pick_race, routing_cfg=bad_sub_path, public_repo=True, allow_outside_models=True)

    # 3. Weismann last_resort models (Carbon / Fable) are rejected in LOW/MEDIUM subclass cells too
    bad_lr = copy.deepcopy(doc)
    bad_lr["tasks"]["bug_security"]["subclasses"]["concurrency_async"]["MEDIUM"]["regular_share"] = [
        {"agent": "fix-loop:gemini-4-carbon", "model": "gemini/gemini-4-carbon", "share_pct": 100}
    ]
    bad_lr_path = tmp_path / "bad_lr.yaml"
    bad_lr_path.write_text(yaml.safe_dump(bad_lr, sort_keys=False), encoding="utf-8")
    with pytest.raises(agents_config.AgentsConfigError, match="last_resort"):
        agents_config.load_routing_config(bad_lr_path)
    with pytest.raises(task_routing.RoutingConfigError, match="last_resort"):
        pack_loop.route_with_task_policy(pick_race, routing_cfg=bad_lr_path, public_repo=True, allow_outside_models=True)


def test_lifecycle_cost_and_rankings_aggregate_by_subclass_severity(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    for i in range(12):
        rows.append(
            _session_row(
                f"race-opus-{i}",
                agent="claude-code:claude-opus-5.6",
                model="claude-opus-5-6",
                finding_class="race_condition",
                severity="MEDIUM",
                cost_usd=0.18,
                resolved=i < 11,
            )
        )
        rows.append(
            _session_row(
                f"testq-haiku-{i}",
                agent="claude-code:claude-haiku-5.5",
                model="claude-haiku-5-5",
                finding_class="test_quality",
                severity="LOW",
                cost_usd=0.02,
                resolved=i < 11,
            )
        )
    # Also include an architecture row to ensure subclass_severity scopes strictly to bug_security
    rows.append(
        _session_row(
            "arch-1",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            finding_class="",
            severity="MEDIUM",
            kind="architecture",
            cost_usd=0.10,
            resolved=True,
        )
    )
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-26.jsonl", rows)

    joined = lifecycle_cost.join_lifecycle_records(rows, [])
    by_id = {r.pack_id: r for r in joined}
    assert by_id["race-opus-0"].subclass == "concurrency_async"
    assert by_id["testq-haiku-0"].subclass == "test_repair"
    assert by_id["arch-1"].subclass == ""

    rep = rankings.compute_rankings(tmp_path, by="subclass_severity")
    assert rep["by"] == "subclass_severity"
    keys = {g["key"]: g for g in rep["groups"]}
    assert set(keys) == {"bug_security:concurrency_async|MEDIUM", "bug_security:test_repair|LOW"}
    assert keys["bug_security:concurrency_async|MEDIUM"]["subclass"] == "concurrency_async"
    assert keys["bug_security:test_repair|LOW"]["subclass"] == "test_repair"

    narrow = rankings.compute_rankings(tmp_path, by="subclass_severity", subclass="test_repair")
    assert [g["key"] for g in narrow["groups"]] == ["bug_security:test_repair|LOW"]


def test_eval_bot_subclass_proposals_require_min_n_on_both_sides_and_apply_cleanly(tmp_path: Path) -> None:
    out = tmp_path / "reports"
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir(parents=True)
    base_doc = yaml.safe_load((REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))
    base_doc["trials"] = []
    base_doc["tasks"]["bug_security"]["MEDIUM"] = {
        "salt": "bug-security-medium-v1",
        "standby_pct": 15,
        "regular_share": [
            {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 60},
            {"agent": "fix-loop:gemini-helium", "model": "gemini/gemini-helium", "share_pct": 40},
        ],
        "standby": [
            {"agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5-6", "share_pct": 100},
        ],
    }
    routing_path = cfg_dir / "routing.yaml"
    original_yaml = yaml.safe_dump(base_doc, sort_keys=False)
    routing_path.write_text(original_yaml, encoding="utf-8")

    # Case A: Challenger has n=32, but incumbent has n=15 (< 30) on concurrency_async/MEDIUM -> NO subclass proposal!
    sparse_rows: list[dict[str, Any]] = []
    for i in range(32):
        sparse_rows.append(
            _session_row(
                f"challenger-{i}",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                finding_class="race_condition",
                severity="MEDIUM",
                cost_usd=0.04,
                resolved=i < 30,
            )
        )
    for i in range(15):
        sparse_rows.append(
            _session_row(
                f"inc-sparse-{i}",
                agent="claude-code:claude-opus-5.6",
                model="claude-opus-5-6",
                finding_class="race_condition",
                severity="MEDIUM",
                cost_usd=0.30,
                resolved=i < 14,
            )
        )
    _write_jsonl(out / "pack_loop" / "2026-12-27.jsonl", sparse_rows)
    sparse_res = eval_bot.run_eval_bot(out, config_dir=cfg_dir)
    assert [p for p in sparse_res["proposals"] if p["kind"] == "promote_subclass_share"] == []

    # Case B: Incumbent also reaches n=32 (>= 30) on concurrency_async/MEDIUM -> emits promote_subclass_share!
    dense_rows = list(sparse_rows)
    for i in range(15, 32):
        dense_rows.append(
            _session_row(
                f"inc-dense-{i}",
                agent="claude-code:claude-opus-5.6",
                model="claude-opus-5-6",
                finding_class="race_condition",
                severity="MEDIUM",
                cost_usd=0.30,
                resolved=i < 30,
            )
        )
    _write_jsonl(out / "pack_loop" / "2026-12-27.jsonl", dense_rows)
    dense_res = eval_bot.run_eval_bot(out, config_dir=cfg_dir)
    # Strict Weismann Barrier: config/routing.yaml untouched
    assert routing_path.read_text(encoding="utf-8") == original_yaml

    sub_promos = [p for p in dense_res["proposals"] if p["kind"] == "promote_subclass_share"]
    assert len(sub_promos) == 1
    promo = sub_promos[0]
    assert promo["evidence"]["subclass"] == "concurrency_async"
    assert promo["evidence"]["challenger"]["n_total"] == 32
    assert promo["evidence"]["incumbent"]["n_total"] == 32
    assert "tasks.bug_security.subclasses.concurrency_async.MEDIUM" in promo["rationale"]

    # Apply the proposed YAML snippet to routing.yaml and verify BOTH loaders accept it!
    snippet_doc = yaml.safe_load(promo["proposed_yaml_snippet"])
    merged_doc = copy.deepcopy(base_doc)
    merged_doc["tasks"]["bug_security"].setdefault("subclasses", {}).update(
        snippet_doc["tasks"]["bug_security"]["subclasses"]
    )
    applied_path = cfg_dir / "applied.yaml"
    applied_path.write_text(yaml.safe_dump(merged_doc, sort_keys=False), encoding="utf-8")

    loaded_ac = agents_config.load_routing_config(applied_path)
    pol = loaded_ac.policy_for("bug_security", "MEDIUM", subclass="concurrency_async")
    shares = {a.model: a.share_pct for a in pol.regular_share}
    assert shares == pytest.approx({"claude-opus-5-6": 30, "gemini/gemini-helium": 40, "claude-sonnet-5-6": 30})

    # Verify pack_loop._load_task_routing_config routes race_condition via the applied snippet
    pick_race = pack_loop.Pick(
        id="pack-race-check",
        repo="demo",
        severity="MEDIUM",
        score=0.5,
        status="open",
        checkout=str(tmp_path),
        title="Race on state",
        kind="nightly",
        finding_class="race_condition",
    )
    routed = pack_loop.route_with_task_policy(
        pick_race,
        routing_cfg=applied_path,
        public_repo=True,
        allow_outside_models=True,
    )
    assert routed.deal["subclass"] == "concurrency_async"
    assert routed.deal["subclass_override"] is True

    # Rejection memory works on subclass proposals too
    eval_bot.reject(out, promo["proposal_id"], reason="Hold concurrency override until January trial finishes", recorded_by="cli")
    reloaded = eval_bot.load_proposals(out, config_dir=cfg_dir)
    matched = next(p for p in reloaded["proposals"] if p["proposal_id"] == promo["proposal_id"])
    assert matched["status"] == "rejected"


def test_governance_surfaces_and_trust_policy_expose_subclass_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """HTTP/CLI governance surfaces support by=subclass_severity & subclass filter, and trust_policy renders subclass overrides."""
    import argparse
    import sys

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from auditor import governance_surfaces, routes, trust_policy

    out = tmp_path / "reports"
    packs_dir = out / "agent_packs"
    loop_dir = out / "pack_loop"
    packs_dir.mkdir(parents=True)
    loop_dir.mkdir(parents=True)

    index_packs = [
        {"id": "pack-race-1", "kind": "bughunt", "severity": "MEDIUM", "finding_class": "race_condition"},
        {"id": "pack-val-1", "kind": "security", "severity": "MEDIUM", "finding_class": "path_traversal"},
    ]
    (packs_dir / "INDEX.json").write_text(json.dumps({"packs": index_packs}), encoding="utf-8")
    rows = [
        {"pack_id": "pack-race-1", "agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5.6", "severity": "MEDIUM", "outcome": "resolved", "cost_usd": 0.4},
        {"pack_id": "pack-val-1", "agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5.6", "severity": "MEDIUM", "outcome": "resolved", "cost_usd": 0.2},
    ]
    (loop_dir / "2027-01-01.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # 1. FastAPI route /audit/rankings accepts by=subclass_severity & subclass=concurrency_async
    app = FastAPI()
    app.include_router(governance_surfaces.build_router(person_auth=lambda: None))
    app.dependency_overrides[routes.output_dir] = lambda: str(out)
    client = TestClient(app)

    resp = client.get("/audit/rankings", params={"by": "subclass_severity", "subclass": "concurrency_async"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["by"] == "subclass_severity"
    assert body["filters"]["subclass"] == "concurrency_async"
    assert [g["key"] for g in body["groups"]] == ["bug_security:concurrency_async|MEDIUM"]

    # 2. Standalone fallback in governance_surfaces produces matching subclass_severity keys
    with monkeypatch.context() as mp:
        mp.setitem(sys.modules, "auditor.rankings", None)
        fb = governance_surfaces.get_rankings(out, by="subclass_severity", subclass="boundary_validation")
    assert fb["source"] == "standalone_fallback"
    assert [g["key"] for g in fb["groups"]] == ["bug_security:boundary_validation|MEDIUM"]

    # 3. CLI parser & handler accept --by subclass_severity --subclass concurrency_async
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    governance_surfaces.register_cli_parsers(sub)
    parsed = parser.parse_args(["rankings", "--by", "subclass_severity", "--subclass", "concurrency_async", "--json"])
    governance_surfaces.run_cli(parsed, out)
    cli_out = json.loads(capsys.readouterr().out)
    assert [g["key"] for g in cli_out["groups"]] == ["bug_security:concurrency_async|MEDIUM"]

    # 4. trust_policy.build() renders active tasks.bug_security.subclasses.<subclass>.<TIER> rules
    doc = yaml.safe_load((REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))
    doc["trials"] = []
    doc["tasks"]["bug_security"]["subclasses"] = {
        "concurrency_async": {
            "MEDIUM": {
                "salt": "bs-concurrency-med-v1",
                "standby_pct": 10,
                "regular_share": [
                    {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 100},
                ],
                "standby": [
                    {"agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5.6", "weight": 1},
                ],
            }
        }
    }
    for t_cells in doc["tasks"].values():
        for tier_key, cell_val in t_cells.items():
            if tier_key != "subclasses" and isinstance(cell_val, dict):
                for s_arm in cell_val.get("standby") or []:
                    if "share_pct" in s_arm and "weight" not in s_arm:
                        s_arm["weight"] = s_arm.pop("share_pct")
    loaded_cfg = task_routing.parse_routing_config(doc, source="routing.yaml")
    monkeypatch.setattr(pack_loop, "use_task_routing", lambda: True)
    monkeypatch.setattr(pack_loop, "routing_config", lambda: loaded_cfg)
    pol_doc = trust_policy.build(tmp_path)
    rules = pol_doc["unlocks"]["model_tiers"]["rules"]
    sub_rules = [r for r in rules if "tasks.bug_security.subclasses.concurrency_async.MEDIUM" in r["source"]]
    assert len(sub_rules) == 2
    assert any("subclass concurrency_async" in r["when"] and "claude-opus-5-6" in r["models"] for r in sub_rules)
    parent_med = [
        r for r in rules
        if ".MEDIUM.regular_share" in r["source"] and "subclasses" not in r["source"]
    ]
    assert any("except bug_security subclass concurrency_async" in r["when"] for r in parent_med)

