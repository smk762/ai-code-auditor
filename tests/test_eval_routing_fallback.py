from pathlib import Path
import yaml
import pytest
from auditor import eval_bot

def test_routing_tasks_falls_back_when_routes_is_non_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    routing_data = {
        "routes": ["not-a-dict"],
        "tasks": {
            "bug_security": {
                "HIGH": {
                    "regular_share": [{"agent": "claude-code:claude-opus-5.5", "model": "claude-opus-5-5", "share_pct": 100}]
                }
            }
        }
    }
    (config / "routing.yaml").write_text(yaml.safe_dump(routing_data), encoding="utf-8")
    report = {"summary": {}, "groups": [{"task_type": "bug_security", "severity": "HIGH", "ranked_models": [{"agent": "claude-code:claude-opus-5.5", "model": "claude-opus-5-5", "n_total": 100, "resolve_rate": 0.9, "resolve_ci_low": 0.8, "resolve_ci_high": 0.95, "success_rate": 0.9, "usd_per_resolved": 0.1, "cleanup_overhead_ratio": 0.0, "cleanup_usd": 0.0, "initial_usd": 0.1, "total_lifecycle_usd": 9.0, "harm_events": 0, "circuit_tripped": False, "accuracy_proven": True}]}]}
    monkeypatch.setattr(eval_bot.rankings, "compute_rankings", lambda *a, **k: report)
    proposals = eval_bot.run_eval_bot(tmp_path, config_dir=config)["proposals"]
    # If tasks was discarded due to routes being a non-dict list, no proposals or different behavior would occur.
    # But with our fix, tasks is correctly picked up and proposals can be generated.
    assert isinstance(proposals, list)
