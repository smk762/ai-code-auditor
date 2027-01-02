"""Tests for unified ``task_type x severity`` rankings (``auditor/rankings.py``) and
Strict-Weismann advisory ``eval_bot`` (``auditor/eval_bot.py``) (#2268, Epic #2260).
"""
from __future__ import annotations

import ast
import json
import logging
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from auditor import accuracy_bar, eval_bot, governance_surfaces, model_registry, rankings
from auditor.profile import REPO_ROOT


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _session_row(
    pack_id: str,
    *,
    agent: str,
    model: str,
    severity: str = "LOW",
    kind: str = "security",
    cost_usd: float = 0.05,
    resolved: bool = True,
    started_at: str = "2026-12-24T01:00:00+00:00",
    pr_url: str = "",
    status_after: str | None = None,
    result_line: str | None = None,
) -> dict[str, Any]:
    return {
        "session_id": f"sess-{pack_id}-{model}",
        "started_at": started_at,
        "agent": agent,
        "model": model,
        "cost_usd": cost_usd,
        "status_after": status_after if status_after is not None else ("resolved" if resolved else "open"),
        "result_line": result_line if result_line is not None else ("RESULT: resolved" if resolved else "RESULT: gave_up"),
        "pr_url": pr_url or f"https://github.com/smk762/demo/pull/{pack_id}",
        "pick": {
            "id": pack_id,
            "severity": severity,
            "kind": kind,
            "title": f"finding {pack_id}",
        },
    }


def _ci_row(
    pack_id: str,
    *,
    pr_url: str = "",
    cost_usd: float = 0.40,
    started_at: str = "2026-12-24T02:00:00+00:00",
    model: str = "claude-sonnet-5-6",
) -> dict[str, Any]:
    return {
        "session_id": f"ci-{pack_id}",
        "started_at": started_at,
        "pack_id": pack_id,
        "url": pr_url or f"https://github.com/smk762/demo/pull/{pack_id}",
        "model": model,
        "agent": f"claude-code:{model}",
        "action": "fix",
        "cost_usd": cost_usd,
    }


def _write_autonomy(output_dir: Path, units: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> None:
    (output_dir / "autonomy.json").write_text(json.dumps({"units": units}), encoding="utf-8")


def _write_circuit(output_dir: Path, data: dict[str, Any]) -> None:
    (output_dir / "routing_circuit.json").write_text(json.dumps(data), encoding="utf-8")


# ── Rankings: grouping, filtering, confidence & full lifecycle penalties ─────


def test_rankings_grouping_modes_and_filters(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    # 30 bug_security LOW sessions for luna (cheap, 90% resolve)
    for i in range(30):
        rows.append(
            _session_row(
                f"bs-low-luna-{i}",
                agent="fix-loop:gpt-5.6-luna",
                model="gpt-5.6-luna",
                severity="LOW",
                kind="bughunt",
                cost_usd=0.02,
                resolved=i < 27,
                started_at="2026-12-20T10:00:00+00:00",
            )
        )
    # 30 bug_security LOW sessions for sonnet (expensive, 90% resolve)
    for i in range(30):
        rows.append(
            _session_row(
                f"bs-low-sonnet-{i}",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                severity="LOW",
                kind="bughunt",
                cost_usd=0.25,
                resolved=i < 27,
                started_at="2026-12-21T10:00:00+00:00",
            )
        )
    # 5 module_cycle MEDIUM sessions for opus (small-n)
    for i in range(5):
        rows.append(
            _session_row(
                f"mc-med-opus-{i}",
                agent="claude-code:claude-opus-5.6",
                model="claude-opus-5-6",
                severity="MEDIUM",
                kind="module_cycle",
                cost_usd=0.01,
                resolved=True,
                started_at="2026-12-25T10:00:00+00:00",
            )
        )
    # 3 architecture HIGH sessions (outside date filter window)
    for i in range(3):
        rows.append(
            _session_row(
                f"arch-high-old-{i}",
                agent="claude-code:claude-opus-5.6",
                model="claude-opus-5-6",
                severity="CRITICAL",  # risk.tier_of -> HIGH
                kind="architecture",
                cost_usd=0.80,
                resolved=True,
                started_at="2026-11-01T10:00:00+00:00",
            )
        )
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-24.jsonl", rows)
    _write_autonomy(
        tmp_path,
        {
            "fix-loop:gpt-5.6-luna/LOW": {"agent": "fix-loop:gpt-5.6-luna", "tier": "LOW", "rank": "pr", "harms": 0},
            "claude-code:claude-sonnet-5.6/LOW": {
                "agent": "claude-code:claude-sonnet-5.6",
                "tier": "LOW",
                "rank": "merge",
                "harms": 0,
            },
        },
    )

    # by="task_severity"
    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    assert rep["source"] == "lifecycle_cost"
    assert rep["by"] == "task_severity"
    assert rep["generated_at"]
    by_key = {g["key"]: g for g in rep["groups"]}
    assert set(by_key) == {"bug_security|LOW", "module_cycle|MEDIUM", "architecture|HIGH"}

    bs_low = by_key["bug_security|LOW"]
    assert [m["model"] for m in bs_low["ranked_models"]] == ["gpt-5.6-luna", "claude-sonnet-5-6"]
    assert bs_low["recommended_primary"]["model"] == "gpt-5.6-luna"
    assert bs_low["recommended_standby"]["model"] == "claude-sonnet-5-6"
    assert bs_low["ranked_models"][0]["sufficient_sample"] is True
    assert bs_low["ranked_models"][0]["confidence"] == "high"
    assert bs_low["ranked_models"][0]["autonomy_rank"] == "pr"
    assert bs_low["ranked_models"][1]["autonomy_rank"] == "merge"
    assert 0.70 < bs_low["ranked_models"][0]["resolve_ci_low"] < bs_low["ranked_models"][0]["resolve_rate"]
    assert bs_low["ranked_models"][0]["resolve_rate"] < bs_low["ranked_models"][0]["resolve_ci_high"] < 1.0

    # Small-n cell is flagged low confidence and does not become an authoritative recommended_primary.
    mc_med = by_key["module_cycle|MEDIUM"]
    assert mc_med["ranked_models"][0]["sufficient_sample"] is False
    assert mc_med["ranked_models"][0]["confidence"] == "low"
    assert mc_med["recommended_primary"] is None
    assert mc_med["recommended_standby"]["model"] == "claude-opus-5-6"

    # by="task"
    by_task = rankings.compute_rankings(tmp_path, by="task")
    assert {g["key"] for g in by_task["groups"]} == {"bug_security", "module_cycle", "architecture"}

    # by="severity"
    by_sev = rankings.compute_rankings(tmp_path, by="severity")
    assert {g["key"] for g in by_sev["groups"]} == {"LOW", "MEDIUM", "HIGH"}

    # Filters: task_type, severity, min_sample, since/until
    filtered = rankings.compute_rankings(
        tmp_path,
        by="task_severity",
        task_type="bug_security",
        severity="LOW",
        min_sample=10,
        since="2026-12-01",
        until="2026-12-22",
    )
    assert len(filtered["groups"]) == 1
    assert filtered["groups"][0]["key"] == "bug_security|LOW"
    assert filtered["summary"]["total_records"] == 60

    with pytest.raises(ValueError, match="by must be one of"):
        rankings.compute_rankings(tmp_path, by="invalid_mode")


def test_cheap_initial_expensive_ci_cleanup_is_penalized_in_lifecycle_ranking(tmp_path: Path) -> None:
    """A model with cheap initial sessions ($0.02) but heavy CI cleanup ($0.50) loses to a clean fixer ($0.10)."""
    sessions: list[dict[str, Any]] = []
    ci_rows: list[dict[str, Any]] = []

    for i in range(30):
        pid_messy = f"messy-{i}"
        sessions.append(
            _session_row(
                pid_messy,
                agent="fix-loop:messy-model",
                model="messy-model",
                severity="MEDIUM",
                kind="bug_security",
                cost_usd=0.02,
                resolved=True,
            )
        )
        ci_rows.append(_ci_row(pid_messy, cost_usd=0.50))

        pid_clean = f"clean-{i}"
        sessions.append(
            _session_row(
                pid_clean,
                agent="fix-loop:clean-model",
                model="clean-model",
                severity="MEDIUM",
                kind="bug_security",
                cost_usd=0.10,
                resolved=True,
            )
        )

    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", sessions)
    _write_jsonl(tmp_path / "pack_loop" / "ci-2026-12-25.jsonl", ci_rows)

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    (group,) = rep["groups"]
    assert [m["model"] for m in group["ranked_models"]] == ["clean-model", "messy-model"]

    clean, messy = group["ranked_models"]
    assert clean["usd_per_resolved"] == pytest.approx(0.10)
    assert clean["cleanup_overhead_ratio"] == pytest.approx(0.0)
    assert messy["initial_usd"] == pytest.approx(0.60)
    assert messy["cleanup_usd"] == pytest.approx(15.00)
    assert messy["total_lifecycle_usd"] == pytest.approx(15.60)
    assert messy["usd_per_resolved"] == pytest.approx(0.52)
    assert messy["cleanup_overhead_ratio"] == pytest.approx(15.00 / 15.60, abs=1e-4)
    assert group["recommended_primary"]["model"] == "clean-model"


def test_circuit_tripped_model_sorts_below_healthy_models(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    for i in range(30):
        # Super cheap model, but tripped in routing_circuit.json
        rows.append(
            _session_row(
                f"trip-{i}",
                agent="fix-loop:cheap-tripped",
                model="cheap-tripped",
                severity="LOW",
                cost_usd=0.005,
                resolved=True,
            )
        )
        # Pricier healthy model
        rows.append(
            _session_row(
                f"ok-{i}",
                agent="claude-code:claude-haiku-5.5",
                model="claude-haiku-5-5",
                severity="LOW",
                cost_usd=0.08,
                resolved=True,
            )
        )
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    _write_circuit(
        tmp_path,
        {
            "tripped": {
                "cheap-tripped": {
                    "tripped": True,
                    "reason": "5 consecutive provider 5xx failures",
                    "consecutive_failures": 5,
                }
            }
        },
    )

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    (group,) = rep["groups"]
    assert [m["model"] for m in group["ranked_models"]] == ["claude-haiku-5-5", "cheap-tripped"]
    assert group["ranked_models"][0]["circuit_tripped"] is False
    assert group["ranked_models"][1]["circuit_tripped"] is True
    assert "5 consecutive" in group["ranked_models"][1]["circuit_reason"]
    assert group["recommended_primary"]["model"] == "claude-haiku-5-5"
    assert group["recommended_standby"] is None
    assert rep["summary"]["tripped_models"] == ["cheap-tripped"]


def test_scoped_circuit_trip_does_not_match_unscoped_query(tmp_path: Path) -> None:
    rows = [
        _session_row(
            f"s-{i}",
            agent="fix-loop:scoped-model",
            model="scoped-model",
            severity="LOW",
            cost_usd=0.05,
            resolved=True,
        )
        for i in range(5)
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    _write_circuit(
        tmp_path,
        {
            "tripped": {
                "scoped-model": {
                    "tripped": True,
                    "task_type": "patch",
                    "reason": "scoped trip",
                    "consecutive_failures": 5,
                }
            }
        },
    )

    rep_by_sev = rankings.compute_rankings(tmp_path, by="severity")
    (sev_group,) = rep_by_sev["groups"]
    assert sev_group["ranked_models"][0]["circuit_tripped"] is False

    _write_circuit(
        tmp_path,
        {
            "tripped": {
                "scoped-model": {
                    "tripped": True,
                    "severity": "HIGH",
                    "reason": "scoped trip",
                    "consecutive_failures": 5,
                }
            }
        },
    )

    rep_by_task = rankings.compute_rankings(tmp_path, by="task")
    (task_group,) = rep_by_task["groups"]
    assert task_group["ranked_models"][0]["circuit_tripped"] is False


@pytest.mark.parametrize("standalone", [False, True])
def test_scoped_circuit_trip_respects_filters_and_standalone_fallback(
    tmp_path: Path, standalone: bool
) -> None:
    rows = [
        {
            **_session_row(
                f"s-{i}",
                agent="fix-loop:scoped-model",
                model="scoped-model",
                severity="LOW",
                kind="security",
                cost_usd=0.05,
                resolved=True,
            ),
            "kind": "security",
            "severity": "LOW",
            "outcome": "resolved",
        }
        for i in range(5)
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    compute = getattr(governance_surfaces, "_" + "fallback_compute_rankings") if standalone else rankings.compute_rankings

    _write_circuit(
        tmp_path,
        {
            "circuits": {
                "scoped-model": {
                    "tripped": True,
                    "task_type": "BUG_SECURITY",
                    "reason": "scoped trip",
                    "consecutive_failures": 5,
                }
            }
        },
    )
    assert compute(tmp_path, by="severity")["groups"][0]["ranked_models"][0]["circuit_tripped"] is False
    assert (
        compute(tmp_path, by="severity", task_type="bug_security")["groups"][0]["ranked_models"][0]["circuit_tripped"]
        is True
    )

    _write_circuit(
        tmp_path,
        {
            "circuits": {
                "scoped-model": {
                    "tripped": True,
                    "severity": "LOW",
                    "reason": "scoped trip",
                    "consecutive_failures": 5,
                }
            }
        },
    )
    assert compute(tmp_path, by="task")["groups"][0]["ranked_models"][0]["circuit_tripped"] is False
    assert compute(tmp_path, by="task", severity="LOW")["groups"][0]["ranked_models"][0]["circuit_tripped"] is True


def test_small_n_noise_does_not_outrank_sufficient_sample_winner(tmp_path: Path) -> None:
    rows: list[dict[str, Any]] = []
    # 30 proven sessions at $0.12/resolved (90% resolve)
    for i in range(30):
        rows.append(
            _session_row(
                f"proven-{i}",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                severity="MEDIUM",
                cost_usd=0.108,
                resolved=i < 27,
            )
        )
    # 2 lucky sessions at $0.01/resolved (100% resolve, tiny n)
    for i in range(2):
        rows.append(
            _session_row(
                f"lucky-{i}",
                agent="fix-loop:lucky-tiny",
                model="lucky-tiny",
                severity="MEDIUM",
                cost_usd=0.01,
                resolved=True,
            )
        )
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    (group,) = rep["groups"]
    assert [m["model"] for m in group["ranked_models"]] == ["claude-sonnet-5-6", "lucky-tiny"]
    assert group["ranked_models"][0]["sufficient_sample"] is True
    assert group["ranked_models"][1]["sufficient_sample"] is False
    assert group["ranked_models"][1]["confidence"] == "low"
    assert group["recommended_primary"]["model"] == "claude-sonnet-5-6"


def test_rankings_delegates_to_lifecycle_cost_when_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When auditor.lifecycle_cost.build_lifecycle_report exists, rankings delegates to it."""
    fake_mod = types.ModuleType("auditor.lifecycle_cost")

    def build_lifecycle_report(output_dir: Path, since: str = "", until: str = "") -> dict[str, Any]:
        assert Path(output_dir) == tmp_path
        return {
            "lifecycles": [
                {
                    "pack_id": f"lc-{i}",
                    "agent": "fix-loop:gemini-4-neon",
                    "model": "gemini-4-neon",
                    "task_type": "cortex_dedupe",
                    "severity": "HIGH",
                    "resolved": True,
                    "success": True,
                    "initial_usd": 0.15,
                    "cleanup_usd": 0.05,
                    "started_at": "2026-12-25T00:00:00+00:00",
                }
                for i in range(30)
            ]
        }

    setattr(fake_mod, "build_lifecycle_report", build_lifecycle_report)
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", fake_mod)
    import auditor

    monkeypatch.setattr(auditor, "lifecycle_cost", fake_mod, raising=False)

    rep = rankings.compute_rankings(tmp_path, by="task_severity", since="2026-12-01", until="2026-12-31")
    assert rep["source"] == "lifecycle_cost"
    (group,) = rep["groups"]
    assert group["key"] == "cortex_dedupe|HIGH"
    row = group["ranked_models"][0]
    assert row["n_total"] == 30
    assert row["usd_per_resolved"] == pytest.approx(0.20)
    assert row["cleanup_overhead_ratio"] == pytest.approx(0.25)


def test_lifecycle_report_excludes_undated_records_when_window_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When since or until is set, lifecycle records with empty started_at are excluded."""
    fake_mod = types.ModuleType("auditor.lifecycle_cost")

    def build_lifecycle_report(output_dir: Path, since: str = "", until: str = "") -> dict[str, Any]:
        assert Path(output_dir) == tmp_path
        return {
            "lifecycles": [
                {
                    "pack_id": "dated-in-window",
                    "agent": "fix-loop:gemini-4-neon",
                    "model": "gemini-4-neon",
                    "task_type": "cortex_dedupe",
                    "severity": "HIGH",
                    "resolved": True,
                    "success": True,
                    "initial_usd": 0.15,
                    "cleanup_usd": 0.05,
                    "started_at": "2026-12-25T00:00:00+00:00",
                },
                {
                    "pack_id": "undated",
                    "agent": "fix-loop:gemini-4-neon",
                    "model": "gemini-4-neon",
                    "task_type": "cortex_dedupe",
                    "severity": "HIGH",
                    "resolved": False,
                    "success": False,
                    "initial_usd": 1.00,
                    "cleanup_usd": 0.0,
                    "started_at": "",
                },
            ]
        }

    setattr(fake_mod, "build_lifecycle_report", build_lifecycle_report)
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", fake_mod)
    import auditor

    monkeypatch.setattr(auditor, "lifecycle_cost", fake_mod, raising=False)

    rep_bounded = rankings.compute_rankings(tmp_path, by="task_severity", since="2026-12-01", until="2026-12-31")
    (group_bounded,) = rep_bounded["groups"]
    assert group_bounded["ranked_models"][0]["n_total"] == 1

    rep_unbounded = rankings.compute_rankings(tmp_path, by="task_severity")
    (group_unbounded,) = rep_unbounded["groups"]
    assert group_unbounded["ranked_models"][0]["n_total"] == 2


def test_fallback_lifecycles_excludes_undated_rows_when_window_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When since or until is set, the fallback reader excludes undated initial and CI rows."""
    _write_jsonl(
        tmp_path / "pack_loop" / "2026-12-25.jsonl",
        [
            _session_row(
                "dated",
                agent="fix-loop:gemini-4-neon",
                model="gemini-4-neon",
                severity="HIGH",
                kind="cortex_dedupe",
                cost_usd=0.15,
                resolved=True,
                started_at="2026-12-25T00:00:00+00:00",
            ),
            _session_row(
                "undated",
                agent="fix-loop:gemini-4-neon",
                model="gemini-4-neon",
                severity="HIGH",
                kind="cortex_dedupe",
                cost_usd=1.00,
                resolved=False,
                started_at="",
            ),
        ],
    )
    _write_jsonl(
        tmp_path / "pack_loop" / "ci-2026-12-25.jsonl",
        [
            _ci_row("dated", cost_usd=0.05, started_at="2026-12-25T01:00:00+00:00", model="gemini-4-neon"),
            _ci_row("dated", cost_usd=0.50, started_at="", model="gemini-4-neon"),
        ],
    )
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)

    rep_bounded = rankings.compute_rankings(tmp_path, by="task_severity", since="2026-12-01", until="2026-12-31")
    assert rep_bounded["source"] == "pack_loop_fallback"
    (group_bounded,) = rep_bounded["groups"]
    bounded_row = group_bounded["ranked_models"][0]
    assert bounded_row["n_total"] == 1
    assert bounded_row["cleanup_usd"] == pytest.approx(0.05)

    rep_unbounded = rankings.compute_rankings(tmp_path, by="task_severity")
    assert rep_unbounded["source"] == "pack_loop_fallback"
    (group_unbounded,) = rep_unbounded["groups"]
    unbounded_row = group_unbounded["ranked_models"][0]
    assert unbounded_row["n_total"] == 2
    assert unbounded_row["cleanup_usd"] == pytest.approx(0.55)


def test_autonomy_and_trust_modules_never_import_rankings_or_eval_bot() -> None:
    """Spend never moves rank: autonomy and trust modules must never import rankings or eval_bot."""
    auditor_dir = REPO_ROOT / "auditor"
    for name in ("autonomy.py", "trust_metrics.py", "trust_policy.py", "trust_status.py"):
        path = auditor_dir / name  # one that was moved fails here: name its new place, or it goes unchecked
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.endswith(("rankings", "eval_bot")), f"{name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = {a.name for a in node.names}
                assert not mod.endswith(("rankings", "eval_bot")), f"{name} imports from {mod}"
                assert not (names & {"rankings", "eval_bot"}), f"{name} imports {names}"


# ── Eval Bot: proposals, Weismann barrier & dry-run pricing ──────────────────


def test_eval_bot_generates_all_proposal_kinds_and_persists_atomically(tmp_path: Path) -> None:
    output_dir = tmp_path / "reports"
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True)

    # Synthetic germline config/routing.yaml (read-only input to eval_bot)
    routing_yaml = config_dir / "routing.yaml"
    original_routing_text = (
        "routes:\n"
        "  bug_security:\n"
        "    LOW:\n"
        "      regular_share:\n"
        "        - {model: claude-sonnet-5-6, share_pct: 80}\n"
        "      standby:\n"
        "        - {model: gpt-5.6-luna, share_pct: 20}\n"
        "  architecture:\n"
        "    HIGH:\n"
        "      regular_share:\n"
        "        - {model: claude-opus-5-6, share_pct: 100}\n"
        "      standby: []\n"
    )
    routing_yaml.write_text(original_routing_text, encoding="utf-8")

    sessions: list[dict[str, Any]] = []
    ci_rows: list[dict[str, Any]] = []
    for i in range(32):
        # Standby challenger gpt-5.6-luna: cheap ($0.02/resolved), 93.75% resolve, 0 harms
        sessions.append(
            _session_row(
                f"luna-{i}",
                agent="fix-loop:gpt-5.6-luna",
                model="gpt-5.6-luna",
                severity="LOW",
                kind="bughunt",
                cost_usd=0.01875,
                resolved=i < 30,
            )
        )
        # Regular incumbent claude-sonnet-5-6: expensive ($0.40 total = $0.15 initial + $0.25 CI cleanup => 62.5% cleanup!)
        pid_inc = f"sonnet-{i}"
        sessions.append(
            _session_row(
                pid_inc,
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                severity="LOW",
                kind="bughunt",
                cost_usd=0.15,
                resolved=i < 30,
            )
        )
        ci_rows.append(_ci_row(pid_inc, cost_usd=0.25))

    _write_jsonl(output_dir / "pack_loop" / "2026-12-25.jsonl", sessions)
    _write_jsonl(output_dir / "pack_loop" / "ci-2026-12-25.jsonl", ci_rows)
    _write_autonomy(
        output_dir,
        {
            "fix-loop:gpt-5.6-luna/LOW": {"agent": "fix-loop:gpt-5.6-luna", "tier": "LOW", "rank": "pr", "harms": 0},
        },
    )
    _write_circuit(
        output_dir,
        {
            "circuits": {
                "grok-4.7": {
                    "model": "grok-4.7",
                    "task_type": "bug_security",
                    "severity": "MEDIUM",
                    "state": "tripped",
                    "reason": "repeated timeout failures",
                    "consecutive_failures": 6,
                }
            }
        },
    )

    result = eval_bot.run_eval_bot(output_dir, config_dir=config_dir)
    assert result["weismann_compliant"] is True
    assert result["dry_run"] is False
    assert result["cost_estimate"]["estimated_usd"] == 0.0

    # Germline routing.yaml was NEVER modified.
    assert routing_yaml.read_text(encoding="utf-8") == original_routing_text

    # eval_proposals.json was persisted atomically under output_dir and is readable via load_proposals.
    proposals_file = output_dir / eval_bot.PROPOSALS_FILENAME
    assert proposals_file.is_file()
    loaded = eval_bot.load_proposals(output_dir)
    assert loaded["proposal_count"] == result["proposal_count"]

    by_kind = {p["kind"]: p for p in result["proposals"]}
    assert set(by_kind).issubset(set(eval_bot.PROPOSAL_KINDS))
    assert "promote_to_regular_share" in by_kind
    assert "rebalance_regular_share" in by_kind
    assert "investigate_circuit_trip" in by_kind
    assert "seed_proving_ground" in by_kind

    promote = by_kind["promote_to_regular_share"]
    assert promote["proposal_id"].startswith("ep-")
    assert promote["target_file"] == "config/routing.yaml"
    assert promote["weismann_compliant"] is True
    assert promote["proposed_yaml_snippet"].startswith("tasks:")
    assert "agent: fix-loop:gpt-5.6-luna" in promote["proposed_yaml_snippet"]
    assert "gpt-5.6-luna" in promote["proposed_yaml_snippet"]
    assert promote["evidence"]["challenger"]["n_total"] == 32

    rebalance = by_kind["rebalance_regular_share"]
    assert rebalance["evidence"]["high_cleanup_overhead"] is True
    assert rebalance["evidence"]["cost_ratio"] >= 2.0
    assert rebalance["proposed_yaml_snippet"].startswith("tasks:")
    assert "agent:" in rebalance["proposed_yaml_snippet"]
    assert "claude-sonnet-5-6" in rebalance["summary"]

    circuit = by_kind["investigate_circuit_trip"]
    assert circuit["evidence"]["model"] == "grok-4.7"
    assert circuit["proposed_yaml_snippet"].startswith("tasks:")
    assert "agent:" in circuit["proposed_yaml_snippet"]
    assert "repeated timeout" in circuit["rationale"]

    seed = by_kind["seed_proving_ground"]
    assert seed["task_type"] == "architecture"
    assert seed["severity"] == "HIGH"
    assert seed["proposed_yaml_snippet"].startswith("tasks:")
    assert "agent:" in seed["proposed_yaml_snippet"]
    assert seed["evidence"]["active_standby_count"] == 0
    assert seed["evidence"]["candidate_unit_price_usd"] < seed["evidence"]["regular_min_unit_price_usd"]

    # Deterministic proposal_id across repeated runs.
    result_again = eval_bot.run_eval_bot(output_dir, config_dir=config_dir, dry_run=True)
    assert [p["proposal_id"] for p in result_again["proposals"]] == [p["proposal_id"] for p in result["proposals"]]


def test_eval_bot_weismann_barrier_refuses_config_and_yaml_paths(tmp_path: Path) -> None:
    """Strict Weismann Barrier: eval_bot refuses any write into config/ or any YAML file."""
    output_dir = tmp_path / "reports"
    output_dir.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    # 1. Refuses repo config/routing.yaml
    with pytest.raises(eval_bot.WeismannBarrierError):
        eval_bot.run_eval_bot(output_dir, proposals_path=REPO_ROOT / "config" / "routing.yaml")

    # 2. Refuses custom config_dir even with .json suffix
    with pytest.raises(eval_bot.WeismannBarrierError):
        eval_bot.run_eval_bot(output_dir, config_dir=config_dir, proposals_path=config_dir / "eval_proposals.json")

    # 3. Refuses YAML output even inside output_dir
    with pytest.raises(eval_bot.WeismannBarrierError):
        eval_bot.run_eval_bot(output_dir, proposals_path=output_dir / "routing.yaml")

    # 4. Refuses a config/ subdirectory inside output_dir
    with pytest.raises(eval_bot.WeismannBarrierError):
        eval_bot.run_eval_bot(output_dir, proposals_path=output_dir / "config" / "eval_proposals.json")

    # 5. Refuses path escaping output_dir
    with pytest.raises(eval_bot.WeismannBarrierError):
        eval_bot.run_eval_bot(output_dir, proposals_path=tmp_path / "outside.json")


def test_eval_bot_dry_run_and_pricing_estimator(tmp_path: Path) -> None:
    """dry_run=True writes nothing and accurately prices both deterministic ($0) and LLM synthesis modes."""
    det = eval_bot.estimate_eval_cost(use_llm=False)
    assert det["mode"] == "deterministic"
    assert det["estimated_usd"] == 0.0

    # Verify exact USD calculation against model_registry.REGISTRY.prices
    in_rate, out_rate = model_registry.REGISTRY.prices["claude-sonnet-5-6"]
    llm = eval_bot.estimate_eval_cost(
        use_llm=True,
        model="claude-sonnet-5-6",
        input_tokens=10_000,
        output_tokens=2_000,
    )
    expected_usd = round((10_000 * in_rate + 2_000 * out_rate) / 1_000_000.0, 6)
    assert llm["mode"] == "llm_synthesis"
    assert llm["estimated_usd"] == pytest.approx(expected_usd)
    assert llm["estimated_usd"] > 0.0

    with pytest.raises(ValueError, match="unknown model"):
        eval_bot.estimate_eval_cost(use_llm=True, model="nonexistent-model-xyz")

    with pytest.raises(ValueError, match=">= 0"):
        eval_bot.estimate_eval_cost(use_llm=True, input_tokens=-1)

    # Dry run writes nothing to disk, even with fallback to real repo config/models.yaml + comparisons.yaml.
    output_dir = tmp_path / "dry_reports"
    output_dir.mkdir()
    res = eval_bot.run_eval_bot(output_dir, dry_run=True, use_llm=True, llm_model="claude-sonnet-5-6")
    assert res["dry_run"] is True
    assert res["cost_estimate"]["estimated_usd"] > 0.0
    assert not (output_dir / eval_bot.PROPOSALS_FILENAME).exists()
    assert eval_bot.load_proposals(output_dir)["proposal_count"] == 0


def test_eval_bot_blocks_promotion_on_harm_or_accuracy_loss_and_never_mutates_autonomy(tmp_path: Path) -> None:
    """Challengers with harm events or significant accuracy drop are not promoted; autonomy.json is read-only."""
    output_dir = tmp_path / "reports"
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True)
    (config_dir / "routing.yaml").write_text(
        "routes:\n"
        "  bug_security:\n"
        "    MEDIUM:\n"
        "      regular_share:\n"
        "        - {model: claude-sonnet-5-6, share_pct: 80}\n"
        "      standby:\n"
        "        - {model: harmed-challenger, share_pct: 10}\n"
        "        - {model: sloppy-challenger, share_pct: 10}\n",
        encoding="utf-8",
    )

    sessions: list[dict[str, Any]] = []
    for i in range(30):
        sessions.append(
            _session_row(
                f"inc-{i}",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                severity="MEDIUM",
                cost_usd=0.20,
                resolved=i < 27,  # 90%
            )
        )
        sessions.append(
            _session_row(
                f"harm-{i}",
                agent="fix-loop:harmed-challenger",
                model="harmed-challenger",
                severity="MEDIUM",
                cost_usd=0.02,
                resolved=i < 28,  # 93%, cheap, but has 1 harm event!
            )
        )
        sessions.append(
            _session_row(
                f"sloppy-{i}",
                agent="fix-loop:sloppy-challenger",
                model="sloppy-challenger",
                severity="MEDIUM",
                cost_usd=0.02,
                resolved=i < 18,  # 60% vs 90% incumbent => >5pt accuracy drop!
            )
        )
    _write_jsonl(output_dir / "pack_loop" / "2026-12-25.jsonl", sessions)
    autonomy_path = output_dir / "autonomy.json"
    autonomy_raw = json.dumps(
        {
            "units": {
                "fix-loop:harmed-challenger/MEDIUM": {
                    "agent": "fix-loop:harmed-challenger",
                    "tier": "MEDIUM",
                    "rank": "report",
                    "harm_events": 1,
                }
            }
        }
    )
    autonomy_path.write_text(autonomy_raw, encoding="utf-8")

    res = eval_bot.run_eval_bot(output_dir, config_dir=config_dir)
    promotions = [p for p in res["proposals"] if p["kind"] == "promote_to_regular_share"]
    assert promotions == []
    # autonomy.json was read-only and never mutated.
    assert autonomy_path.read_text(encoding="utf-8") == autonomy_raw


def test_a_refused_session_charged_for_no_answer_is_not_ranked(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)  # the standalone reader
    log = tmp_path / "pack_loop" / "2026-12-24.jsonl"
    worked = _session_row("p1", agent="fix-loop:grok-4.7", model="xai/grok-4.7")
    lost = {**_session_row("p2", agent="fix-loop:grok-4.7", model="xai/grok-4.7", resolved=False), "refused": True}

    def ranked(*rows: dict[str, Any]) -> Any:
        _write_jsonl(log, list(rows))
        got = rankings.compute_rankings(tmp_path)
        assert got["source"] == "pack_loop_fallback"
        return got["summary"]["total_records"], got["summary"]["total_lifecycle_usd"], got["groups"]

    assert ranked(worked, {**lost, "unanswered": True}) == ranked(worked) != ranked(worked, lost)


def test_fallback_ignores_non_session_jsonl_files(tmp_path: Path) -> None:
    """Only dated YYYY-MM-DD.jsonl and ci-YYYY-MM-DD.jsonl logs are ingested; auxiliary jsonl files are ignored."""
    _write_jsonl(
        tmp_path / "pack_loop" / "2026-12-25.jsonl",
        [
            _session_row(
                "real-1",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                severity="MEDIUM",
                cost_usd=0.20,
                resolved=True,
            )
        ],
    )
    # Auxiliary pack_loop jsonl logs must not be ingested as phantom sessions.
    _write_jsonl(
        tmp_path / "pack_loop" / "error_signatures.jsonl",
        [{"model": "phantom-err", "agent": "phantom-err", "cost_usd": 99.0, "status_after": "open"}],
    )
    _write_jsonl(
        tmp_path / "pack_loop" / "pr_states.jsonl",
        [{"model": "phantom-pr", "agent": "phantom-pr", "cost_usd": 50.0, "status_after": "open"}],
    )
    _write_jsonl(
        tmp_path / "pack_loop" / "review_findings.jsonl",
        [{"model": "phantom-rev", "agent": "phantom-rev", "cost_usd": 10.0, "status_after": "open"}],
    )

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    assert rep["summary"]["total_records"] == 1
    assert [m["model"] for m in rep["groups"][0]["ranked_models"]] == ["claude-sonnet-5-6"]


def test_plan_billed_estimates_stay_separate_from_backed_api_usd(tmp_path: Path) -> None:
    """billing == 'plan' estimates live in plan_usd_estimate/n_plan and never pollute backed usd_per_resolved."""
    rows: list[dict[str, Any]] = []
    # 20 API-backed resolved sessions at $0.10 each ($2.00 total -> $0.10/resolved)
    for i in range(20):
        rows.append(
            {
                **_session_row(
                    f"api-{i}",
                    agent="claude-code:claude-sonnet-5.6",
                    model="claude-sonnet-5-6",
                    severity="LOW",
                    cost_usd=0.10,
                    resolved=True,
                ),
                "billing": "api",
            }
        )
    # 10 plan-billed resolved sessions with $0.50 plan estimates each ($5.00 est)
    for i in range(10):
        rows.append(
            {
                **_session_row(
                    f"plan-{i}",
                    agent="claude-code:claude-sonnet-5.6",
                    model="claude-sonnet-5-6",
                    severity="LOW",
                    cost_usd=0.50,
                    resolved=True,
                ),
                "billing": "plan",
            }
        )
    # 5 purely plan-billed sessions for another model
    for i in range(5):
        rows.append(
            {
                **_session_row(
                    f"plan-only-{i}",
                    agent="claude-code:claude-opus-5.6",
                    model="claude-opus-5-6",
                    severity="LOW",
                    cost_usd=1.20,
                    resolved=True,
                ),
                "billing": "plan",
            }
        )
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    by_mod = {m["model"]: m for m in rep["groups"][0]["ranked_models"]}

    sonnet = by_mod["claude-sonnet-5-6"]
    assert sonnet["n_total"] == 30
    assert sonnet["n_resolved"] == 30
    assert sonnet["n_plan"] == 10
    assert sonnet["initial_usd"] == pytest.approx(2.0)
    assert sonnet["total_lifecycle_usd"] == pytest.approx(2.0)
    assert sonnet["plan_usd_estimate"] == pytest.approx(5.0)
    assert sonnet["usd_per_resolved"] == pytest.approx(0.10)  # $2.00 / 20 API-backed resolves

    opus = by_mod["claude-opus-5-6"]
    assert opus["n_total"] == 5
    assert opus["n_resolved"] == 5
    assert opus["n_plan"] == 5
    assert opus["total_lifecycle_usd"] == pytest.approx(0.0)
    assert opus["plan_usd_estimate"] == pytest.approx(6.0)
    assert opus["usd_per_resolved"] is None
    assert rep["summary"]["total_lifecycle_usd"] == pytest.approx(2.0)
    assert rep["summary"]["total_plan_usd_estimate"] == pytest.approx(11.0)


@pytest.mark.parametrize("standalone", [False, True])
def test_a_severity_filter_scopes_the_accuracy_floor_and_autonomy_of_a_task_group(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, standalone: bool) -> None:
    """A by="task" group has no severity of its own: under ``severity=`` it is judged by that tier's floor and rank."""
    rows = [
        {**_session_row(f"pack-floor-{i}", agent="fix-loop:floor-model", model="floor-model", severity="HIGH"),
         "kind": "security", "severity": "HIGH", "outcome": "resolved"}  # the flat keys the standalone reader takes
        for i in range(5)
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    units = [{"agent": "fix-loop:floor-model", "tier": tier, "rank": rank}
             for tier, rank in (("HIGH", "pr"), ("LOW", "merge"))]
    # the standalone reader takes a list of units, the main one a mapping by "agent/TIER"
    _write_autonomy(tmp_path, units if standalone else {f"{u['agent']}/{u['tier']}": u for u in units})
    if standalone:  # get_rankings with no auditor.rankings to import
        monkeypatch.setitem(sys.modules, "auditor.rankings", None)
    compute = governance_surfaces.get_rankings

    by_cell = compute(tmp_path, by="task_severity", severity="HIGH")["groups"][0]["ranked_models"][0]
    by_task = compute(tmp_path, by="task", severity="HIGH")["groups"][0]["ranked_models"][0]

    assert by_task["accuracy_floor"] == by_cell["accuracy_floor"] == accuracy_bar.floor_for("HIGH")
    assert by_task["autonomy_rank"] == by_cell["autonomy_rank"] == "pr"


def test_autonomy_lookup_normalizes_requested_severity_for_tier_scan() -> None:
    units = {
        "first": {"agent": "agent-a", "tier": "S1", "rank": "merge"},
        "second": {"agent": "agent-a", "tier": "S2", "rank": "report"},
    }

    lookup = getattr(rankings, "_" + "lookup_autonomy")
    assert lookup(units, agent="agent-a", model="", severity="s1") == ("merge", 0)


def test_autonomy_rank_uses_slash_key_and_real_rank_order(tmp_path: Path) -> None:
    """Real autonomy.json keys use agent/tier and RANKS = ('report', 'pr', 'merge')."""
    rows = [
        _session_row("a-low", agent="fix-loop:gpt-5.6-luna", model="gpt-5.6-luna", severity="LOW", cost_usd=0.02),
        _session_row("a-med", agent="fix-loop:gpt-5.6-luna", model="gpt-5.6-luna", severity="MEDIUM", cost_usd=0.05),
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    _write_autonomy(
        tmp_path,
        {
            "fix-loop:gpt-5.6-luna/LOW": {"agent": "fix-loop:gpt-5.6-luna", "tier": "LOW", "rank": "merge", "harms": 0},
            "fix-loop:gpt-5.6-luna/MEDIUM": {
                "agent": "fix-loop:gpt-5.6-luna",
                "tier": "MEDIUM",
                "rank": "pr",
                "harms": 0,
            },
        },
    )

    rep_cell = rankings.compute_rankings(tmp_path, by="task_severity")
    cell_ranks = {g["severity"]: g["ranked_models"][0]["autonomy_rank"] for g in rep_cell["groups"]}
    assert cell_ranks == {"LOW": "merge", "MEDIUM": "pr"}

    # Pooled across tiers (by="task"): selects the most conservative real rank ("pr" < "merge").
    rep_task = rankings.compute_rankings(tmp_path, by="task")
    assert rep_task["groups"][0]["ranked_models"][0]["autonomy_rank"] == "pr"


def test_autonomy_lookup_does_not_attribute_prefix_matching_identifiers(tmp_path: Path) -> None:
    """Pooled autonomy lookup must not sweep in other identities that share a slash or pipe prefix."""
    rows = [
        _session_row("p-openai", agent="openai", model="gpt-3.5", severity="LOW", cost_usd=0.05),
        _session_row("p-org", agent="org/agent", model="other", severity="LOW", cost_usd=0.05),
        _session_row("p-gpt4", agent="other-agent", model="openai/gpt-4", severity="LOW", cost_usd=0.05),
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    _write_autonomy(
        tmp_path,
        {
            "openai/LOW": {"rank": "merge", "harm_events": 0},
            "openai/MEDIUM": {"agent": "openai", "tier": "MEDIUM", "rank": "pr", "harm_events": 1},
            "openai/gpt-4/S1": {"rank": "report", "harm_events": 5},
            "openai/gpt-4/LOW": {"agent": "openai/gpt-4", "tier": "LOW", "rank": "report", "harm_events": 2},
            "openai|gpt-4|S1": {"rank": "report", "harm_events": 4},
            "openai/gpt-4": {"rank": "report", "harm_events": 3},
            "openai/S1": {"agent": "openai/gpt-4", "tier": "S1", "rank": "report", "harm_events": 6},
            "org/agent/HIGH": {"rank": "merge", "harm_events": 0},
            "org/agent|S1": {"rank": "pr", "harm_events": 2},
            "org/agent/sub/LOW": {"rank": "report", "harm_events": 9},
        },
    )

    rep = rankings.compute_rankings(tmp_path, by="task")
    by_agent = {m["agent"]: (m["autonomy_rank"], m["harm_events"]) for m in rep["groups"][0]["ranked_models"]}
    assert by_agent["openai"] == ("pr", 1)
    assert by_agent["org/agent"] == ("pr", 2)
    assert by_agent["other-agent"] == ("report", 16)


def test_autonomy_lookup_respects_declared_agent_and_tier_on_direct_and_shared_model_units() -> None:
    """Direct tier lookups reject conflicting declared ids/tiers, and declared agent takes precedence over model."""
    lookup = getattr(rankings, "_" + "lookup_autonomy")
    units = {
        "openai/S1": {"agent": "openai/gpt-4", "tier": "S1", "rank": "report", "harm_events": 6},
        "openai/MEDIUM": {"agent": "openai", "tier": "MEDIUM", "rank": "pr", "harm_events": 1},
        "openai/LOW": {"agent": "openai", "tier": "HIGH", "rank": "report", "harm_events": 4},
        "agent-a/LOW": {"agent": "agent-a", "model": "shared-model", "tier": "LOW", "rank": "report", "harm_events": 5},
        "agent-b/LOW": {"agent": "agent-b", "model": "shared-model", "tier": "LOW", "rank": "merge", "harm_events": 0},
        "solo/LOW": {"model": "solo-model", "tier": "LOW", "rank": "pr", "harm_events": 2},
    }

    # Direct key "openai/S1" belongs to agent "openai/gpt-4", not "openai".
    assert lookup(units, agent="openai", model="gpt-3.5", severity="S1") == ("report", 5)
    # Direct key "openai/LOW" declares tier HIGH, not LOW, so it must not match as tier LOW.
    assert lookup(units, agent="openai", model="gpt-3.5", severity="LOW") == ("report", 5)
    # Pooled lookup for agent-b must not pull in agent-a just because both share "shared-model".
    assert lookup(units, agent="agent-b", model="shared-model", severity=None) == ("merge", 0)
    # Tier scan must not pull in agent-a for a missing tier on agent-c with the same model.
    assert lookup(units, agent="agent-c", model="shared-model", severity="LOW") == ("unknown", 0)
    # A unit that declares only model (no agent) still matches by model.
    assert lookup(units, agent="any-agent", model="solo-model", severity="LOW") == ("pr", 2)
    assert lookup(units, agent="any-agent", model="solo-model", severity=None) == ("pr", 2)


def test_autonomy_lookup_prefers_agent_tier_match_over_model_fallback() -> None:
    """Tier-specific lookup must resolve the agent's own unit before falling back to a model-only unit."""
    lookup = getattr(rankings, "_" + "lookup_autonomy")

    # Canonical model-only key must not shadow a non-canonical agent key for the same tier.
    units_canonical_model = {
        "shared-model/LOW": {"model": "shared-model", "tier": "LOW", "rank": "merge", "harm_events": 0},
        "my-agent|low": {"agent": "my-agent", "model": "shared-model", "tier": "LOW", "rank": "report", "harm_events": 4},
    }
    assert lookup(units_canonical_model, agent="my-agent", model="shared-model", severity="LOW") == ("report", 4)

    # Insertion order in the tier scan must not let a model-only unit shadow an agent-specific unit.
    units_noncanonical = {
        "u1": {"model": "shared-model", "tier": "LOW", "rank": "merge", "harm_events": 0},
        "u2": {"agent": "my-agent", "model": "shared-model", "tier": "LOW", "rank": "report", "harm_events": 4},
    }
    assert lookup(units_noncanonical, agent="my-agent", model="shared-model", severity="LOW") == ("report", 4)

    # A direct key under the agent name that actually declares the model id must not shadow the agent's own unit.
    units_mismatched_direct = {
        "my-agent/LOW": {"agent": "my-model", "tier": "LOW", "rank": "merge", "harm_events": 0},
        "my-agent|low": {"agent": "my-agent", "tier": "LOW", "rank": "report", "harm_events": 5},
    }
    assert lookup(units_mismatched_direct, agent="my-agent", model="my-model", severity="LOW") == ("report", 5)


def test_rankings_coerces_overflowing_integer_cost_to_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Extremely large JSON integer costs must not crash the public rankings entry point."""
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)
    _write_jsonl(
        tmp_path / "pack_loop" / "2026-12-24.jsonl",
        [_session_row("overflow", agent="agent", model="model", cost_usd=int("9" * 400))],
    )

    report = rankings.compute_rankings(tmp_path)

    assert report["summary"]["total_lifecycle_usd"] == pytest.approx(0.0)


def test_structured_first_classify_task_type_ignores_title_substrings() -> None:
    """Free-text title words like 'lifecycle' or 'extraction' must not override structured classification."""
    assert (
        rankings.classify_task_type(kind="bughunt", title="Session lifecycle leak on timeout") == "bug_security"
    )
    assert rankings.classify_task_type(title="Session lifecycle leak on timeout") == "bug_security"
    assert rankings.classify_task_type(kind="module_cycle", title="anything") == "module_cycle"
    assert rankings.classify_task_type(finding_class="private_import", title="anything") == "module_cycle"
    assert rankings.classify_task_type(kind="extraction", title="shared helper") == "cortex_dedupe"
    assert rankings.classify_task_type(finding_class="cortex_copy", title="helper") == "cortex_dedupe"
    assert rankings.classify_task_type(kind="architecture", title="boundary") == "architecture"


def test_eval_bot_excludes_regular_share_incumbent_from_standby_and_promotion(tmp_path: Path) -> None:
    """A model listed in both a sample comparison and a >=20% standing share is incumbent-only, never proposed for promotion."""
    output_dir = tmp_path / "reports"
    config_dir = tmp_path / "cfg"
    config_dir.mkdir(parents=True)
    (config_dir / "models.yaml").write_text(
        "pack_loop_tiers:\n  HIGH: claude-opus-5-6\n  MEDIUM: claude-sonnet-5-6\n  LOW: claude-haiku-5-5\n",
        encoding="utf-8",
    )
    (config_dir / "comparisons.yaml").write_text(
        "comparisons:\n"
        "  - name: low-openrouter-1\n"
        "    tier: LOW\n"
        "    sample: samples/low-openrouter-1.json\n"
        "    arms:\n"
        "      - {agent: 'claude-code:claude-haiku-5.5', model: claude-haiku-5-5}\n"
        "      - {agent: 'fix-loop:gpt-5.6-luna', model: openrouter/openai/gpt-5.6-luna}\n"
        "  - name: low-luna-1\n"
        "    tier: LOW\n"
        "    arms:\n"
        "      - {agent: 'fix-loop:gpt-5.6-luna', model: openrouter/openai/gpt-5.6-luna, share_pct: 75}\n"
        "      - {agent: 'claude-code:claude-haiku-5.5', model: claude-haiku-5-5, share_pct: 15}\n",
        encoding="utf-8",
    )

    rows: list[dict[str, Any]] = []
    for i in range(30):
        rows.append(
            _session_row(
                f"luna-{i}",
                agent="fix-loop:gpt-5.6-luna",
                model="gpt-5.6-luna",
                severity="LOW",
                cost_usd=0.01,
                resolved=True,
            )
        )
        rows.append(
            _session_row(
                f"haiku-{i}",
                agent="claude-code:claude-haiku-5.5",
                model="claude-haiku-5-5",
                severity="LOW",
                cost_usd=0.04,
                resolved=True,
            )
        )
    _write_jsonl(output_dir / "pack_loop" / "2026-12-25.jsonl", rows)

    res = eval_bot.run_eval_bot(output_dir, config_dir=config_dir, dry_run=True)
    promoted_models = [
        p["evidence"]["challenger"]["model"]
        for p in res["proposals"]
        if p["kind"] == "promote_to_regular_share"
    ]
    assert "gpt-5.6-luna" not in promoted_models


def test_rankings_real_lifecycle_cost_integration(tmp_path: Path) -> None:
    """Real cross-module integration: rankings delegates to auditor.lifecycle_cost.join_lifecycle_records without mocks."""
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", [
        _session_row("lc-api-1", agent="fix-loop:gpt-5.6-luna", model="gpt-5.6-luna", severity="LOW", cost_usd=0.05),
        {**_session_row("lc-plan-1", agent="fix-loop:gpt-5.6-luna", model="gpt-5.6-luna", severity="LOW", cost_usd=0.50), "billing": "plan"},
    ])
    _write_jsonl(tmp_path / "pack_loop" / "ci-2026-12-25.jsonl", [
        {**_ci_row("lc-api-1", cost_usd=0.10), "state": "conflict", "bot": "conflict_resolution_bot"},
        {**_ci_row("lc-api-1", cost_usd=0.05), "action": "review", "state": "review"},
    ])
    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    assert rep["source"] == "lifecycle_cost"
    row = rep["groups"][0]["ranked_models"][0]
    assert (row["n_total"], row["n_resolved"], row["n_plan"]) == (2, 2, 1)
    assert (row["initial_usd"], row["cleanup_usd"], row["total_lifecycle_usd"], row["plan_usd_estimate"]) == (
        pytest.approx(0.05), pytest.approx(0.15), pytest.approx(0.20), pytest.approx(0.50),
    )


def test_rankings_falls_back_when_sample_comparisons_loader_raises_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A ValueError from load_sample_comparisons falls back instead of crashing rankings."""
    bad_yaml = tmp_path / "comparisons.yaml"
    bad_yaml.write_text(f"comparisons:\n  - name: demo\n    sample: {'1' * 5000}\n", encoding="utf-8")
    monkeypatch.setenv("AI_AUDIT_COMPARISONS_CONFIG", str(bad_yaml))
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", [
        _session_row("lc-fb-1", agent="fix-loop:gpt-5.6-luna", model="gpt-5.6-luna", severity="LOW", cost_usd=0.05),
    ])

    with caplog.at_level(logging.WARNING, logger="auditor.rankings"):
        rep = rankings.compute_rankings(tmp_path, by="task_severity")

    assert rep["source"] == "pack_loop_fallback"
    assert rep["summary"]["total_records"] == 1
    assert "using fallback" in caplog.text


def test_empty_harm_list_does_not_hide_later_harm_sources(tmp_path: Path) -> None:
    """An empty list on an earlier harm key is absent, not a zero that hides later sources.

    ``compute_rankings`` reads ``autonomy.json`` and reports the matched unit's harm
    count. A unit may carry an empty canonical list (``harm_events`` / ``harms`` /
    ``harm_count``) next to a populated fallback; the empty list must not win.
    A non-empty earlier list still outranks a later count.
    """
    _write_jsonl(
        tmp_path / "pack_loop" / "2026-12-25.jsonl",
        [
            _session_row(
                "empty-int",
                agent="fix-loop:empty-int",
                model="empty-int",
                severity="LOW",
            ),
            _session_row(
                "empty-prs",
                agent="fix-loop:empty-prs",
                model="empty-prs",
                severity="LOW",
            ),
            _session_row(
                "list-wins",
                agent="fix-loop:list-wins",
                model="list-wins",
                severity="LOW",
            ),
        ],
    )
    _write_autonomy(
        tmp_path,
        {
            "fix-loop:empty-int/LOW": {
                "agent": "fix-loop:empty-int",
                "tier": "LOW",
                "rank": "pr",
                "harm_events": [],
                "harms": 3,
            },
            "fix-loop:empty-prs/LOW": {
                "agent": "fix-loop:empty-prs",
                "tier": "LOW",
                "rank": "report",
                "harm_events": [],
                "harms": [],
                "harm_count": [],
                "harm_prs": ["https://example/pull/1", "https://example/pull/2"],
            },
            "fix-loop:list-wins/LOW": {
                "agent": "fix-loop:list-wins",
                "tier": "LOW",
                "rank": "merge",
                "harm_events": ["evt-1"],
                "harms": 9,
            },
        },
    )

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    by_model = {m["model"]: m for m in rep["groups"][0]["ranked_models"]}
    assert by_model["empty-int"]["harm_events"] == 3
    assert by_model["empty-prs"]["harm_events"] == 2
    assert by_model["list-wins"]["harm_events"] == 1


# ── The accuracy bar (auditor/accuracy_bar.py) ───────────────────────────────


def _cell(prefix: str, agent: str, severity: str, n: int, resolved: int, usd: float) -> list[dict[str, Any]]:
    return [_session_row(f"{prefix}-{i}", agent=agent, model=agent.split(":", 1)[1], severity=severity, cost_usd=usd,
                         resolved=i < resolved) for i in range(n)]


def _routing(tmp_path: Path, cells: dict[str, list[str]]) -> Path:
    config = tmp_path / "germline"
    config.mkdir()
    (config / "routing.yaml").write_text(json.dumps({"tasks": {"bug_security": {
        sev: {"regular_share": [{"model": m} for m in models], "standby": [{"model": "parked"}]}
        for sev, models in cells.items()}}}), encoding="utf-8")
    return config


@pytest.mark.parametrize("standalone", [False, True])
def test_accuracy_is_proven_by_the_bottom_of_the_interval(tmp_path: Path, standalone: bool) -> None:
    """15 of 32 reaches a 50% floor only with the top of its interval: it isn't proven, however cheap it is."""
    rows = _cell("cheap", "fix-loop:cheap", "MEDIUM", 32, 15, 0.17) + _cell("good", "fix-loop:good", "MEDIUM", 160, 112, 0.66)
    # the standalone reader takes a row's own severity and outcome
    rows = [{**r, "severity": "MEDIUM", "outcome": r["status_after"]} for r in rows]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    compute = getattr(governance_surfaces, "_" + "fallback_compute_rankings") if standalone else rankings.compute_rankings
    (group,) = compute(tmp_path)["groups"]
    assert [(m["model"], m["accuracy_proven"]) for m in group["ranked_models"]] == [("good", True), ("cheap", False)]
    assert group["recommended_primary"]["model"] == "good"
    assert group["recommended_standby"]["model"] == "cheap"  # not ruled out: standby is where it is measured


@pytest.mark.parametrize("standalone", [False, True])
def test_one_lucky_pack_does_not_outrank_a_hundred_when_no_model_is_proven(tmp_path: Path, standalone: bool) -> None:
    rows = _cell("known", "fix-loop:known", "HIGH", 100, 58, 1.0) + _cell("fluke", "fix-loop:fluke", "HIGH", 1, 1, 0.5)
    rows = [{**r, "severity": "HIGH", "outcome": r["status_after"]} for r in rows]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    compute = getattr(governance_surfaces, "_" + "fallback_compute_rankings") if standalone else rankings.compute_rankings
    (group,) = compute(tmp_path)["groups"]
    assert [(m["model"], m["accuracy_proven"]) for m in group["ranked_models"]] == [("known", False), ("fluke", False)]
    assert group["recommended_primary"] is None


def test_the_floor_depends_on_the_tier(tmp_path: Path) -> None:
    """65 of 100 has a 95% interval from about 55%: enough for MEDIUM and HIGH, not for LOW."""
    rows = [r for sev in ("LOW", "MEDIUM", "HIGH") for r in _cell(sev, "fix-loop:m", sev, 100, 65, 0.1)]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    groups = rankings.compute_rankings(tmp_path)["groups"]
    assert {g["severity"]: g["ranked_models"][0]["accuracy_proven"] for g in groups} == {
        "LOW": False, "MEDIUM": True, "HIGH": True}


def test_no_share_moves_to_a_cheaper_model_that_is_clearly_less_accurate(tmp_path: Path) -> None:
    """Both proven, the challenger 10 times cheaper, but 20 points less accurate."""
    config = _routing(tmp_path, {"MEDIUM": ["good", "cheap"]})
    out = tmp_path / "out"
    rows = _cell("cheap", "fix-loop:cheap", "MEDIUM", 200, 140, 0.05) + _cell("good", "fix-loop:good", "MEDIUM", 200, 180, 0.5)
    _write_jsonl(out / "pack_loop" / "2026-12-25.jsonl", rows)
    found = eval_bot.run_eval_bot(out, config_dir=config)["proposals"]
    assert [p for p in found if p["kind"] in ("rebalance_regular_share", "promote_to_regular_share")] == []


def test_the_cheapest_model_keeps_its_share_whatever_part_of_its_cost_is_ci(tmp_path: Path) -> None:
    config = _routing(tmp_path, {"LOW": ["cheap", "dear"]})
    out = tmp_path / "out"
    _write_jsonl(out / "pack_loop" / "2026-12-25.jsonl",
                 _cell("cheap", "fix-loop:cheap", "LOW", 40, 36, 0.01) + _cell("dear", "fix-loop:dear", "LOW", 40, 36, 0.5))
    _write_jsonl(out / "pack_loop" / "ci-2026-12-25.jsonl", [_ci_row(f"cheap-{i}", cost_usd=0.02) for i in range(40)])
    found = [p for p in eval_bot.run_eval_bot(out, config_dir=config)["proposals"] if p["kind"] == "rebalance_regular_share"]
    assert [p["evidence"]["incumbent"]["model"] for p in found] == ["dear"]


def test_a_failed_pack_is_priced_with_its_escalation(tmp_path: Path) -> None:
    """Per resolve the challenger is cheaper ($0.00056 v $0.00062). Its extra failures, finished at HIGH for $1, make it
    the dearer one a pack."""
    config = _routing(tmp_path, {"LOW": ["steady"], "HIGH": ["senior"]})
    out = tmp_path / "out"
    low = _cell("chal", "fix-loop:chal", "LOW", 100, 90, 0.05) + _cell("steady", "fix-loop:steady", "LOW", 100, 94, 0.058)

    def promoted(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        _write_jsonl(out / "pack_loop" / "2026-12-25.jsonl", rows)
        return [p for p in eval_bot.run_eval_bot(out, config_dir=config)["proposals"]
                if p["kind"] == "promote_to_regular_share"]

    (unpriced,) = promoted(low)  # no proven HIGH model, so no escalation price, and the proposal says so
    assert unpriced["evidence"]["challenger"]["model"] == "chal" and unpriced["evidence"]["escalation_usd"] is None
    assert "Escalations are not priced in" in unpriced["rationale"]
    assert "With failed packs escalated" not in unpriced["rationale"]
    assert promoted(low + _cell("senior", "fix-loop:senior", "HIGH", 40, 40, 1.0)) == []


def test_a_correct_verdict_is_not_priced_as_a_failure(tmp_path: Path) -> None:
    """The challenger closes 14 of 100 packs as wontfix and fails none, so nothing it was given goes on to HIGH."""
    config = _routing(tmp_path, {"LOW": ["steady"], "HIGH": ["senior"]})
    out = tmp_path / "out"
    chal = [{**r, "status_after": "wontfix"} if r["status_after"] == "open" else r
            for r in _cell("chal", "fix-loop:chal", "LOW", 100, 86, 0.05)]
    _write_jsonl(out / "pack_loop" / "2026-12-25.jsonl",
                 chal + _cell("steady", "fix-loop:steady", "LOW", 100, 90, 0.07)
                 + _cell("senior", "fix-loop:senior", "HIGH", 40, 40, 1.0))
    (found,) = [p for p in eval_bot.run_eval_bot(out, config_dir=config)["proposals"]
                if p["kind"] == "promote_to_regular_share"]
    assert found["evidence"]["challenger"]["usd_to_finish"] == pytest.approx(0.05)
    assert found["evidence"]["incumbent"]["usd_to_finish"] == pytest.approx(0.17)


def test_a_try_is_priced_over_the_packs_that_were_billed(tmp_path: Path) -> None:
    """40 packs at $1 a try resolve 20, and 40 on a plan resolve 40: a try costs $1, and a quarter of the packs fail."""
    config = _routing(tmp_path, {"LOW": ["mixed"], "HIGH": ["senior"]})
    out = tmp_path / "out"
    plan = [{**r, "billing": "plan"} for r in _cell("plan", "fix-loop:mixed", "LOW", 40, 40, 1.0)]
    _write_jsonl(out / "pack_loop" / "2026-12-25.jsonl",
                 plan + _cell("api", "fix-loop:mixed", "LOW", 40, 20, 1.0) + _cell("chal", "fix-loop:chal", "LOW", 40, 36, 0.01)
                 + _cell("senior", "fix-loop:senior", "HIGH", 40, 40, 1.0))
    (found,) = [p for p in eval_bot.run_eval_bot(out, config_dir=config)["proposals"]
                if p["kind"] == "promote_to_regular_share"]
    assert found["evidence"]["incumbent"]["usd_to_finish"] == pytest.approx(1.25)
    assert found["evidence"]["escalation_usd"] == pytest.approx(1.0)


def test_a_pack_another_model_resolved_is_no_resolve_of_the_one_that_failed_it(tmp_path: Path) -> None:
    rows = _cell("p", "fix-loop:first", "LOW", 40, 40, 0.01)
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    _write_jsonl(tmp_path / "validated_changes.jsonl", [
        {"agent": agent, "at": "2026-12-26T01:00:00+00:00", "packs": [{"id": f"p-{i}"}]}
        for i in range(30) for agent in (["fix-loop:second"] if i < 20 else ["fix-loop:first"])])  # 30-39: no record
    (group,) = rankings.compute_rankings(tmp_path)["groups"]
    (row,) = group["ranked_models"]
    assert (row["n_total"], row["n_resolved"], row["n_success"], row["accuracy_proven"]) == (40, 20, 20, False)


@pytest.mark.parametrize("named_by", ["index_pr", "server_credit", "nothing"])
def test_fallback_credits_a_packs_index_status_only_to_the_attempt_that_resolved_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named_by: str
) -> None:
    """Two models opened a PR for one pack and it resolved later: only the one whose PR or run resolved it is credited."""
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)
    won = "https://github.com/smk762/demo/pull/302"
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-24.jsonl", [
        _session_row("shared-1", agent=f"fix-loop:{model}", model=model, resolved=False, status_after="unverified",
                     result_line="RESULT: unverified", pr_url=url, started_at=f"2026-12-24T0{hour}:00:00+00:00")
        for hour, model, url in ((1, "lost", "https://github.com/smk762/demo/pull/301"), (2, "won", won))])
    entry = {"id": "shared-1", "status": "resolved", "draft_pr_url": won if named_by == "index_pr" else ""}
    (tmp_path / "agent_packs").mkdir()
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [entry]}), encoding="utf-8")
    if named_by == "server_credit":
        _write_jsonl(tmp_path / "validated_changes.jsonl", [
            {"agent": "fix-loop:won", "at": "2026-12-25T01:00:00+00:00", "packs": [{"id": "shared-1"}]}])

    rep = rankings.compute_rankings(tmp_path)
    assert rep["source"] == "pack_loop_fallback"
    (group,) = rep["groups"]
    credited = {m["model"]: (m["n_resolved"], m["n_success"]) for m in group["ranked_models"]}
    won_counts = (0, 0) if named_by == "nothing" else (1, 1)
    assert credited == {"lost": (0, 0), "won": won_counts}


def test_fallback_ci_cleanup_not_misattributed_when_pack_has_multiple_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a pack was tried by multiple models, pack_id-only CI rows must not be charged to the latest model."""
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)
    pr_a = "https://github.com/smk762/demo/pull/101"
    sessions = [
        _session_row(
            "multi-1",
            agent="fix-loop:model-a",
            model="model-a",
            severity="MEDIUM",
            cost_usd=0.10,
            resolved=False,
            started_at="2026-12-24T01:00:00+00:00",
            pr_url=pr_a,
        ),
        {
            **_session_row(
                "multi-1",
                agent="fix-loop:model-b",
                model="model-b",
                severity="MEDIUM",
                cost_usd=0.10,
                resolved=False,
                started_at="2026-12-24T02:00:00+00:00",
            ),
            "pr_url": "",
        },
        {
            **_session_row(
                "single-1",
                agent="fix-loop:model-a",
                model="model-a",
                severity="MEDIUM",
                cost_usd=0.10,
                resolved=True,
                started_at="2026-12-24T01:30:00+00:00",
            ),
            "pr_url": "",
        },
        {
            **_session_row(
                "single-1",
                agent="fix-loop:model-a",
                model="model-a",
                severity="MEDIUM",
                cost_usd=0.05,
                resolved=True,
                started_at="2026-12-24T01:45:00+00:00",
            ),
            "pr_url": "",
        },
    ]
    ci_rows = [
        # Ambiguous pack_id-only row on multi-model pack: must remain unattributed.
        {
            **_ci_row("multi-1", cost_usd=0.50, started_at="2026-12-24T03:00:00+00:00", model="model-b"),
            "url": "",
        },
        # Unambiguous via matching pr_url: charged to model-a.
        _ci_row("multi-1", pr_url=pr_a, cost_usd=0.25, started_at="2026-12-24T03:05:00+00:00", model="model-a"),
        # Unambiguous single-model pack (even with a retry): charged to model-a.
        {
            **_ci_row("single-1", cost_usd=0.30, started_at="2026-12-24T03:10:00+00:00", model="model-a"),
            "url": "",
        },
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-24.jsonl", sessions)
    _write_jsonl(tmp_path / "pack_loop" / "ci-2026-12-24.jsonl", ci_rows)

    rep = rankings.compute_rankings(tmp_path, by="task_severity")
    assert rep["source"] == "pack_loop_fallback"
    (group,) = rep["groups"]
    by_model = {m["model"]: m for m in group["ranked_models"]}
    assert by_model["model-a"]["initial_usd"] == pytest.approx(0.20)
    assert by_model["model-a"]["cleanup_usd"] == pytest.approx(0.60)
    assert by_model["model-b"]["initial_usd"] == pytest.approx(0.10)
    assert by_model["model-b"]["cleanup_usd"] == pytest.approx(0.0)


def test_fallback_ci_cleanup_respects_window_and_conflicting_pr_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Out-of-window models still mark a pack ambiguous, and conflicting pr_url rows are not charged."""
    monkeypatch.setitem(sys.modules, "auditor.lifecycle_cost", None)
    old_sessions = [
        {
            **_session_row(
                "window-multi",
                agent="fix-loop:model-a",
                model="model-a",
                severity="MEDIUM",
                cost_usd=0.10,
                resolved=False,
                started_at="2026-12-01T01:00:00+00:00",
            ),
            "pr_url": "",
        },
        {
            **_session_row(
                "old-only",
                agent="fix-loop:model-a",
                model="model-a",
                severity="MEDIUM",
                cost_usd=0.20,
                resolved=False,
                started_at="2026-12-01T02:00:00+00:00",
            ),
            "pr_url": "",
        },
    ]
    new_sessions = [
        {
            **_session_row(
                "window-multi",
                agent="fix-loop:model-b",
                model="model-b",
                severity="MEDIUM",
                cost_usd=0.10,
                resolved=False,
                started_at="2026-12-24T01:00:00+00:00",
            ),
            "pr_url": "",
        },
        _session_row(
            "conflict-pr",
            agent="fix-loop:model-b",
            model="model-b",
            severity="MEDIUM",
            cost_usd=0.15,
            resolved=False,
            started_at="2026-12-24T01:15:00+00:00",
            pr_url="https://github.com/smk762/demo/pull/201",
        ),
    ]
    ci_rows = [
        # Pack was tried by model-a before `since`, so pack_id-only CI row is ambiguous.
        {
            **_ci_row("window-multi", cost_usd=0.40, started_at="2026-12-24T02:00:00+00:00", model="model-b"),
            "url": "",
        },
        # Single in-window lifecycle has pull/201; CI row for pull/999 must not be charged to it.
        _ci_row(
            "conflict-pr",
            pr_url="https://github.com/smk762/demo/pull/999",
            cost_usd=0.60,
            started_at="2026-12-24T02:05:00+00:00",
            model="model-b",
        ),
        # Pack only exists outside the window: must not raise KeyError or create a lifecycle.
        {
            **_ci_row("old-only", cost_usd=0.30, started_at="2026-12-24T02:10:00+00:00", model="model-a"),
            "url": "",
        },
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-01.jsonl", old_sessions)
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-24.jsonl", new_sessions)
    _write_jsonl(tmp_path / "pack_loop" / "ci-2026-12-24.jsonl", ci_rows)

    rep = rankings.compute_rankings(tmp_path, by="task_severity", since="2026-12-20")
    assert rep["source"] == "pack_loop_fallback"
    assert rep["summary"]["total_records"] == 2
    (group,) = rep["groups"]
    (row,) = group["ranked_models"]
    assert row["model"] == "model-b"
    assert row["initial_usd"] == pytest.approx(0.25)
    assert row["cleanup_usd"] == pytest.approx(0.0)
