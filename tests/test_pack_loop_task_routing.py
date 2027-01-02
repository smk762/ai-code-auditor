"""Tests for Sub-Issue #2329: pack_loop task_routing integration, live standby circuit-breaker feedback,
and unattended examiner (red_ci_bot) ``test_missing`` execution."""
from __future__ import annotations

import functools
import json
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import (
    fix_loop,
    hash_deal,
    lifecycle_cost,
    model_outage,
    pack_loop,
    pr_labels,
    pr_lease,
    pr_progress,
    pr_scanner,
    task_routing,
    untrusted,
)

pytestmark = pytest.mark.usefixtures("crew_since_2026_12_19")

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
SLUG = "acme/demo"


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


def _pick(pid: str = "pack-1", severity: str = "MEDIUM", **kw: Any) -> pack_loop.Pick:
    defaults: dict[str, Any] = {
        "id": pid,
        "repo": "demo",
        "severity": severity,
        "score": 0.5,
        "status": "open",
        "checkout": "/x/demo",
        "title": "Off-by-one in pagination cursor",
        "kind": "nightly",
        "finding_class": "null_deref",
        "file_path": "/x/demo/pkg/paging.py",
    }
    defaults.update(kw)
    return pack_loop.Pick(**defaults)


def _routing_cfg() -> dict[str, Any]:
    return {
        "version": 1,
        "defaults": {
            "standby_pct": {"LOW": 15, "MEDIUM": 15, "HIGH": 10, "CRITICAL": 0},
            "circuit_breaker": {
                "max_consecutive_failures": 3,
                "min_sample_for_rate": 10,
                "min_resolve_rate": 0.25,
                "trip_on_harm": True,
            },
        },
        "tasks": {
            "bug_security": {
                "LOW": {
                    "salt": "bug-low-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna", "share_pct": 70},
                        {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5", "share_pct": 30},
                    ],
                    "standby": [
                        {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7", "weight": 1},
                    ],
                },
                "MEDIUM": {
                    "salt": "bug-med-v1",
                    "standby_pct": 20,
                    "regular_share": [
                        {"agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5-6", "share_pct": 60},
                        {"agent": "fix-loop:gemini-4-neon", "model": "gemini/gemini-4-neon", "share_pct": 40},
                    ],
                    "standby": [
                        {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7", "weight": 1},
                    ],
                },
                "HIGH": {
                    "salt": "bug-high-v1",
                    "standby_pct": 10,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 70},
                        {"agent": "fix-loop:gemini-4-carbon", "model": "gemini/gemini-4-carbon", "share_pct": 30},
                    ],
                    "standby": [
                        {"agent": "claude-code:claude-opus-5.5", "model": "claude-opus-5-5", "weight": 1},
                    ],
                },
                "CRITICAL": {
                    "salt": "bug-crit-v1",
                    "standby_pct": 0,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
            "module_cycle": {
                "MEDIUM": {
                    "salt": "cycle-med-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5-6", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
            "cortex_dedupe": {
                "LOW": {
                    "salt": "dedupe-low-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna", "share_pct": 100},
                    ],
                    "standby": [],
                },
            },
        },
        "trials": [
            {
                "name": "low-trial-1",
                "task_type": "bug_security",
                "tier": "LOW",
                "start": "2026-12-01",
                "stop": "2027-01-15",
                "pack_ids": ["pack-trial-a", "pack-trial-b"],
                "arms": [
                    {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5"},
                    {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna"},
                ],
            },
        ],
    }


def _find_item_in_band(salt: str, lo: int, hi: int, *, prefix: str = "pack-item") -> str:
    for i in range(50_000):
        cand = f"{prefix}-{i}"
        pt = hash_deal.hash_int(salt, cand) % hash_deal.BAND_POINTS
        if lo <= pt < hi:
            return cand
    raise AssertionError(f"could not find item for salt={salt!r} in [{lo}, {hi})")


# ── 1. Backwards-compatible task_routing integration ─────────────────────────


def test_default_route_stays_on_comparisons_and_mode_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(pack_loop.USE_TASK_ROUTING_ENV, raising=False)
    monkeypatch.delenv(pack_loop.ROUTING_MODE_ENV, raising=False)
    assert not pack_loop.use_task_routing()

    r = pack_loop.route(_pick("p", severity="MEDIUM"))
    assert r.model == pack_loop.SONNET
    assert "steps" in r.deal
    assert "routing_mode" not in r.deal

    # Explicit AI_AUDIT_ROUTING_MODE=comparisons overrides AI_AUDIT_USE_TASK_ROUTING=1
    monkeypatch.setenv(pack_loop.USE_TASK_ROUTING_ENV, "1")
    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, "comparisons")
    assert not pack_loop.use_task_routing()
    r2 = pack_loop.route(_pick("p", severity="MEDIUM"))
    assert r2.model == pack_loop.SONNET
    assert "routing_mode" not in r2.deal


def test_route_with_task_policy_pins_critical_security_and_unknown() -> None:
    cfg = _routing_cfg()
    cases = [
        _pick("pack-crit", severity="CRITICAL"),
        _pick("pack-sec-cls", severity="LOW", finding_class="path_traversal"),
        _pick("pack-sec-path", severity="MEDIUM", file_path="/x/demo/pkg/auth/session.py"),
        _pick("pack-sec-title", severity="LOW", title="Purge old user rows before copy"),
        _pick("pack-unknown", severity=""),
    ]
    for p in cases:
        r = pack_loop.route_with_task_policy(
            p, routing_cfg=cfg, public_repo=True, allow_outside_models=True, today=date(2026, 12, 20)
        )
        assert r.model == pack_loop.MODEL
        assert r.tier == "opus"
        assert r.deal["pool"] == "pinned"
        assert r.deal["standby_pct"] == 0.0
        assert r.deal["guarded"] is True
        assert r.deal["task_type"] in task_routing.TASK_TYPES
        assert lifecycle_cost.infer_pool({"deal": r.deal}) == "pinned"
        assert not pack_loop.may_move(p, r)
        assert pack_loop.exclusive(p, r)


def test_route_with_task_policy_deals_trial_standby_and_regular_share_and_infer_pool(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    day = date(2026, 12, 20)

    # Trial pool
    r_trial = pack_loop.route_with_task_policy(
        _pick("pack-trial-a", severity="LOW"),
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=True,
        allow_outside_models=True,
        today=day,
    )
    assert r_trial.tier == "trial"
    assert r_trial.comparison == "low-trial-1"
    assert r_trial.deal["pool"] == "trial"
    assert r_trial.deal["task_type"] == "bug_security"
    assert lifecycle_cost.infer_pool({"deal": r_trial.deal}) == "trial"

    # Standby pool (salt bug-med-v1, standby_pct=20 -> points < 2000)
    standby_id = _find_item_in_band("bug-med-v1", 0, 2000, prefix="pack-sb")
    r_standby = pack_loop.route_with_task_policy(
        _pick(standby_id, severity="MEDIUM"),
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=True,
        allow_outside_models=True,
        today=day,
    )
    assert r_standby.model == "xai/grok-4.7"
    assert r_standby.tier == "standby"
    assert r_standby.deal["pool"] == "standby"
    assert r_standby.deal["task_type"] == "bug_security"
    assert r_standby.deal["tier"] == "MEDIUM"
    assert lifecycle_cost.infer_pool({"deal": r_standby.deal}) == "standby"

    # Regular share pool (points >= 2000)
    reg_id = _find_item_in_band("bug-med-v1", 2000, 10000, prefix="pack-reg")
    r_reg = pack_loop.route_with_task_policy(
        _pick(reg_id, severity="MEDIUM"),
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=True,
        allow_outside_models=True,
        today=day,
    )
    assert r_reg.deal["pool"] == "regular_share"
    assert r_reg.deal["task_type"] == "bug_security"
    assert r_reg.model in {"claude-sonnet-5-6", "gemini/gemini-4-neon"}
    assert lifecycle_cost.infer_pool({"deal": r_reg.deal}) == "regular_share"


def test_route_with_task_policy_private_repo_blocks_public_only_and_fails_over(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    # cortex_dedupe/LOW only has openrouter/openai/gpt-5.6-luna (PUBLIC_ONLY): on a private repo it must fail over
    # to a non-PUBLIC_ONLY approved regular-share model.
    p = _pick("pack-priv-1", severity="LOW", kind="extraction", finding_class="cortex_copy")
    r = pack_loop.route_with_task_policy(
        p,
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=False,
        allow_outside_models=True,
        today=date(2026, 12, 20),
    )
    assert not task_routing.is_public_only_model(r.model)
    assert r.deal["pool"] == "regular_share"
    assert r.deal["task_type"] == "cortex_dedupe"
    assert r.deal["fallback_from"] == "openrouter/openai/gpt-5.6-luna"


def test_route_with_task_policy_loads_repo_config_routing_yaml() -> None:
    """Repo's real config/routing.yaml (with standby share_pct and trials omitting task_type) loads cleanly."""
    p = _pick("pack-real-cfg-1", severity="MEDIUM", kind="architecture")
    r = pack_loop.route_with_task_policy(
        p,
        public_repo=True,
        allow_outside_models=True,
        today=date(2026, 12, 26),
    )
    assert r.deal["task_type"] == "architecture"
    assert r.deal["pool"] in {"trial", "standby", "regular_share"}
    assert lifecycle_cost.infer_pool({"deal": r.deal}) == r.deal["pool"]

    # Genuinely invalid config still raises RoutingConfigError.
    bad = _routing_cfg()
    bad["version"] = 99
    with pytest.raises(task_routing.RoutingConfigError, match="version"):
        pack_loop.route_with_task_policy(p, routing_cfg=bad, public_repo=True, allow_outside_models=True)


def test_route_env_flag_delegates_to_task_routing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(pack_loop.USE_TASK_ROUTING_ENV, "1")
    monkeypatch.delenv(pack_loop.ROUTING_MODE_ENV, raising=False)
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda _repo: False)
    monkeypatch.setattr("auditor.model_scope.public", lambda _repo: True)
    r = pack_loop.route(_pick("pack-env-1", severity="MEDIUM"), output_dir=tmp_path)
    assert r.deal.get("routing_mode") == "task_routing"
    assert r.deal.get("pool") in {"trial", "standby", "regular_share"}
    assert r.model.startswith("claude-")


def test_string_tripped_flag_does_not_trip_persisted_circuit(tmp_path: Path) -> None:
    (tmp_path / task_routing.CIRCUIT_STATE_NAME).write_text(
        json.dumps({"bug_security:MEDIUM:fix-loop:grok-4.7": {"tripped": "false"}}), encoding="utf-8"
    )

    state = task_routing.get_circuit_state(
        tmp_path, task_type="bug_security", tier="MEDIUM", agent="fix-loop:grok-4.7"
    )
    assert state.tripped is False
    assert state.status == "closed"


def test_route_with_task_policy_respects_tripped_circuit_breaker(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    day = date(2026, 12, 20)
    standby_id = _find_item_in_band("bug-med-v1", 0, 2000, prefix="pack-cb")
    p = _pick(standby_id, severity="MEDIUM")

    before = pack_loop.route_with_task_policy(
        p, routing_cfg=cfg, output_dir=tmp_path, public_repo=True, allow_outside_models=True, today=day
    )
    assert before.deal["pool"] == "standby"
    assert before.model == "xai/grok-4.7"

    # Trip grok-4.7 in (bug_security, MEDIUM)
    task_routing.evaluate_and_trip(
        tmp_path,
        task_type="bug_security",
        tier="MEDIUM",
        agent="fix-loop:grok-4.7",
        consecutive_failures=3,
        n_completed=3,
        n_resolved=0,
    )

    after = pack_loop.route_with_task_policy(
        p, routing_cfg=cfg, output_dir=tmp_path, public_repo=True, allow_outside_models=True, today=day
    )
    assert after.deal["pool"] == "regular_share"
    assert after.deal.get("standby_rollback") is True
    assert after.model != "xai/grok-4.7"


# ── 2. Live circuit-breaker feedback hook (record_routing_outcome) ───────────


def _standby_outcome(
    pid: str,
    *,
    started_at: str,
    status_after: str = "open",
    is_error: bool = False,
    pr_url: str = "",
    pool: str = "standby",
    agent: str = "fix-loop:grok-4.7",
    model: str = "xai/grok-4.7",
    task_type: str = "bug_security",
    tier: str = "MEDIUM",
    preflight: str = "",
    limited: bool = False,
) -> pack_loop.Outcome:
    return pack_loop.Outcome(
        pick=_pick(pid, severity=tier),
        started_at=started_at,
        ended_at=started_at,
        model=model,
        agent=agent,
        tier=pool,
        deal={"pool": pool, "task_type": task_type, "tier": tier, "agent": agent},
        cost_usd=0.2,
        started=True,
        status_after=status_after,
        is_error=is_error,
        pr_url=pr_url,
        preflight=preflight,
        limited=limited,
    )


def test_record_routing_outcome_ignores_non_standby_and_non_attempts(tmp_path: Path) -> None:
    reg = _standby_outcome("p-reg", started_at="2026-12-20T01:00:00+00:00", pool="regular_share", is_error=True)
    assert pack_loop.record_routing_outcome(tmp_path, reg) is None

    preflight = _standby_outcome("p-pre", started_at="2026-12-20T01:01:00+00:00", preflight="gone on dev")
    assert pack_loop.record_routing_outcome(tmp_path, preflight) is None

    limited = _standby_outcome("p-lim", started_at="2026-12-20T01:02:00+00:00", limited=True)
    assert pack_loop.record_routing_outcome(tmp_path, limited) is None
    assert not (tmp_path / task_routing.CIRCUIT_STATE_NAME).exists()


def test_record_routing_outcome_trips_on_consecutive_failures_and_is_downward_only(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    base = datetime.now(UTC) - timedelta(hours=2)
    s1 = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome("p1", started_at=base.isoformat(timespec="seconds"), is_error=True),
        routing_cfg=cfg,
    )
    assert s1 is not None and not s1.tripped

    s2 = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome(
            "p2", started_at=(base + timedelta(minutes=5)).isoformat(timespec="seconds"), status_after="open"
        ),
        routing_cfg=cfg,
    )
    assert s2 is not None and not s2.tripped

    s3 = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome(
            "p3", started_at=(base + timedelta(minutes=10)).isoformat(timespec="seconds"), is_error=True
        ),
        routing_cfg=cfg,
    )
    assert s3 is not None and s3.tripped
    assert "consecutive_failures=3" in s3.reason
    assert task_routing.is_circuit_tripped(
        tmp_path, task_type="bug_security", tier="MEDIUM", agent="fix-loop:grok-4.7"
    )

    # Downward-only invariant: subsequent resolved sessions NEVER auto-untrip the breaker.
    for i in range(5):
        s_ok = pack_loop.record_routing_outcome(
            tmp_path,
            _standby_outcome(
                f"p-ok-{i}",
                started_at=(base + timedelta(hours=1, minutes=i)).isoformat(timespec="seconds"),
                status_after="resolved",
            ),
            routing_cfg=cfg,
        )
        assert s_ok is not None and s_ok.tripped

    # After human reset, pre-reset failures are not re-counted against new observations.
    task_routing.human_reset_breaker(
        tmp_path,
        task_type="bug_security",
        tier="MEDIUM",
        agent="fix-loop:grok-4.7",
        actor_reason="updated standby prompt and verified locally",
    )
    future_ts = (datetime.now(UTC) + timedelta(minutes=5)).isoformat(timespec="seconds")
    after_reset = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome("p-post-1", started_at=future_ts, is_error=True),
        routing_cfg=cfg,
    )
    assert after_reset is not None and not after_reset.tripped
    assert after_reset.metrics["consecutive_failures"] == 1
    # the resolved rows above would hold the streak at 1 by themselves: only the count shows the reset drops them
    assert after_reset.metrics["n_completed"] == 1


def test_record_routing_outcome_trips_on_low_resolve_rate_from_daily_log(tmp_path: Path) -> None:
    report_dir = tmp_path / pack_loop.REPORT_DIR
    report_dir.mkdir(parents=True)
    # 9 prior standby sessions in daily log: 2 resolved, 7 open (not consecutive at end) -> 2/10 = 20% < 25%.
    prior_rows = []
    for i in range(9):
        resolved = i in (3, 7)
        prior_rows.append(
            {
                "pick": {"id": f"p-old-{i}", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
                "started_at": f"2026-12-20T01:{i:02d}:00+00:00",
                "ended_at": f"2026-12-20T01:{i:02d}:30+00:00",
                "model": "xai/grok-4.7",
                "agent": "fix-loop:grok-4.7",
                "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
                "started": True,
                "cost_usd": 0.2,
                "status_after": "resolved" if resolved else "open",
                "is_error": False,
                "pr_url": "",
            }
        )
    (report_dir / "2026-12-20.jsonl").write_text(
        "\n".join(json.dumps(r) for r in prior_rows) + "\n", encoding="utf-8"
    )

    state = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome("p-10", started_at="2026-12-20T01:20:00+00:00", status_after="open"),
        routing_cfg=_routing_cfg(),
    )
    assert state is not None and state.tripped
    assert "resolve_rate=2/10" in state.reason


def test_pack_loop_run_trips_standby_circuit_breaker_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    co = tmp_path / "demo"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("", encoding="utf-8")

    # Pick 4 pack IDs that all hash into standby (0..1999) for bug-med-v1.
    sb_ids: list[str] = []
    for i in range(50_000):
        cand = f"pack-live-{i}"
        if hash_deal.hash_int("bug-med-v1", cand) % hash_deal.BAND_POINTS < 2000:
            sb_ids.append(cand)
            if len(sb_ids) == 4:
                break

    (out / "agent_packs").mkdir(parents=True)
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps(
            {
                "packs": [
                    {
                        "id": pid,
                        "repo": "demo",
                        "kind": "nightly",
                        "status": "open",
                        "severity": "MEDIUM",
                        "score": 0.9 - idx * 0.1,
                        "title": "Off-by-one in pagination cursor",
                        "file_path": f"/x/demo/pkg/m{idx}.py",
                    }
                    for idx, pid in enumerate(sb_ids)
                ]
            }
        ),
        encoding="utf-8",
    )

    cfg = _routing_cfg()
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"demo": co})
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda _repo: True)
    monkeypatch.setattr("auditor.model_scope.public", lambda _repo: True)

    seen_models: list[tuple[str, str, str]] = []

    def worker(pick: pack_loop.Pick, *, routing_cfg: Any = None, **_kw: Any) -> pack_loop.Outcome:
        r = pack_loop.route(pick, routing_cfg=routing_cfg, output_dir=out)
        seen_models.append((pick.id, r.model, str(r.deal.get("pool") or "")))
        return pack_loop.Outcome(
            pick=pick,
            started_at=f"2026-12-20T01:0{len(seen_models)}:00+00:00",
            ended_at=f"2026-12-20T01:0{len(seen_models)}:30+00:00",
            model=r.model,
            agent=str(r.deal.get("agent") or pack_loop.session_agent(r.model)),
            tier=r.tier,
            deal=r.deal,
            started=True,
            cost_usd=0.25,
            status_after="open" if r.deal.get("pool") == "standby" else "resolved",
            is_error=r.deal.get("pool") == "standby",
        )

    pack_loop.run(
        out,
        api=pack_loop.Api("http://audit.local", "tok"),
        binary="claude",
        limit=4,
        budget_usd=50.0,
        per_pack_usd=5.0,
        provider_budgets={"xai": 50.0, "gemini": 50.0},
        max_misses=10,
        ci=lambda *_a, **_k: [],
        holds=lambda _pid, _st: "",
        sync=lambda _repo: "",
        worker=worker,
        routing_cfg=cfg,
    )

    # First 3 ran in standby on xai/grok-4.7 and failed -> tripped circuit breaker -> 4th rolled back to regular_share!
    assert [(m, pool) for _, m, pool in seen_models[:3]] == [("xai/grok-4.7", "standby")] * 3
    assert seen_models[3][2] == "regular_share"
    assert seen_models[3][1] != "xai/grok-4.7"
    assert task_routing.is_circuit_tripped(
        out, task_type="bug_security", tier="MEDIUM", agent="fix-loop:grok-4.7"
    )


# ── 3. Unattended examiner (red_ci_bot) test_missing execution ───────────────


GREEN_TEST_MISSING = {
    "state": "OPEN",
    "headRefName": "fix/pack-loop-1",
    "headRefOid": "a" * 40,
    "isDraft": False,
    "body": "Fixes pack-1",
    "labels": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_MISSING}],
    "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
}

DRAFT_EVIDENCE_TEST_MISSING = {
    **GREEN_TEST_MISSING,
    "isDraft": True,
    "body": "Draft: evidence\n\nWaiting for regression test.",
}

RED_VIEW = {
    "state": "OPEN",
    "headRefName": "fix/pack-loop-2",
    "headRefOid": "b" * 40,
    "isDraft": False,
    "body": "",
    "labels": [],
    "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}],
}


def test_pr_progress_maps_test_missing_to_ci_fix_in_progress_and_preserves_evidence_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(pr_progress.subprocess, "run", lambda cmd, **_kw: calls.append(tuple(cmd[1:])))

    assert pr_progress.progress_label_for("test_missing") == pr_labels.PROGRESS_FOR["red"] == "ci-fix-in-progress"

    # Ready PR with test_missing gets ci-fix-in-progress + drafted, then restored on finish.
    marked = {
        **GREEN_TEST_MISSING,
        "isDraft": True,
        "labels": [*GREEN_TEST_MISSING["labels"], {"name": "ci-fix-in-progress"}],
    }
    with pr_progress.working(_url(1), Path("."), "test_missing", GREEN_TEST_MISSING, lambda _u: marked):
        assert any("labels[]=ci-fix-in-progress" in c for c in calls)
        assert ("pr", "ready", "--undo", _url(1)) in calls
    assert ("pr", "ready", _url(1)) in calls
    assert any("DELETE" in c and c[-1].endswith("/ci-fix-in-progress") for c in calls)

    # Draft: evidence PR is NEVER marked ready blindly by pr_progress.working or finish.
    calls.clear()
    with pr_progress.working(
        _url(2), Path("."), "test_missing", DRAFT_EVIDENCE_TEST_MISSING, lambda _u: DRAFT_EVIDENCE_TEST_MISSING
    ):
        pass
    assert calls == []
    pr_progress.finish(_url(2), Path("."), lambda _u: DRAFT_EVIDENCE_TEST_MISSING)
    assert calls == []


def test_pack_loop_pr_state_and_test_missing_prompt_and_fix_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pack_loop.pr_state(tmp_path, _url(1), GREEN_TEST_MISSING) == "test_missing"
    assert pack_loop.pr_state(tmp_path, _url(2), DRAFT_EVIDENCE_TEST_MISSING) == "test_missing"

    # Draft: sensitive stays non-test_missing; conflict and red take priority over test_missing.
    sens_draft = {**DRAFT_EVIDENCE_TEST_MISSING, "body": "Draft: sensitive"}
    assert pack_loop.pr_state(tmp_path, _url(3), sens_draft) == "green"
    conflict_tm = {**GREEN_TEST_MISSING, "mergeable": "CONFLICTING"}
    assert pack_loop.pr_state(tmp_path, _url(4), conflict_tm) == "conflict"
    red_tm = {**RED_VIEW, "labels": GREEN_TEST_MISSING["labels"]}
    assert pack_loop.pr_state(tmp_path, _url(5), red_tm) == "red"

    # Prompt mentions regression test failing on origin/dev, validate_patch, head branch push, no second PR,
    # and includes untrusted.NOTE.
    prompt = pack_loop.test_missing_prompt(
        repo="demo", branch="fix/pack-loop-1", pr_url=_url(1), pack_id="pack-1", attempt=1, max_fixes=3
    )
    assert "origin/dev" in prompt
    assert "/audit/validate_patch" in prompt
    assert "fix/pack-loop-1" in prompt
    assert "NEVER open a" in prompt
    assert "OUT=$(mktemp)" in prompt
    assert "vp-pack-1.json" not in prompt
    assert untrusted.NOTE in prompt

    # Rejects unsafe shell/path values in branch, repo, pack_id, and pr_url.
    with pytest.raises(ValueError):
        pack_loop.test_missing_prompt(
            repo="demo", branch="fix/bad;rm -rf /", pr_url=_url(1), pack_id="pack-1", attempt=1, max_fixes=3
        )
    with pytest.raises(ValueError):
        pack_loop.test_missing_prompt(
            repo="demo;id", branch="fix/pack-loop-1", pr_url=_url(1), pack_id="pack-1", attempt=1, max_fixes=3
        )
    with pytest.raises(ValueError):
        pack_loop.test_missing_prompt(
            repo="demo", branch="fix/pack-loop-1", pr_url=_url(1), pack_id="../pack-1", attempt=1, max_fixes=3
        )
    with pytest.raises(ValueError):
        pack_loop.test_missing_prompt(
            repo="demo", branch="fix/pack-loop-1", pr_url="https://github.com/o/r/pull/1;id",
            pack_id="pack-1", attempt=1, max_fixes=3,
        )

    # fix_pr on state == "test_missing" does NOT call failure_detail and passes the test_missing prompt.
    captured: dict[str, Any] = {}
    monkeypatch.setattr(pack_loop, "branch_worktree", lambda _co, _br, **_k: tmp_path)
    monkeypatch.setattr(
        pack_loop,
        "failure_detail",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("failure_detail must not run for test_missing")),
    )

    def fake_run_session(binary: str, prompt_text: str, cwd: Path, *, budget_usd: float, model: str, note: str, **_k: Any) -> dict[str, Any]:
        captured.update(prompt=prompt_text, model=model, note=note, budget_usd=budget_usd)
        return {"total_cost_usd": 0.4, "num_turns": 3, "result": "RESULT: pushed added regression test"}

    monkeypatch.setattr(pack_loop, "run_session", fake_run_session)
    monkeypatch.setattr(pack_loop, "session_metrics", lambda _p: ({}, []))
    monkeypatch.setattr("auditor.agent_box.wanted", lambda: False)

    r = pack_loop.CiResult(url=_url(1), pack_id="pack-1", repo="demo", state="test_missing")
    entry = {"pack_id": "pack-1", "repo": "demo", "checkout": str(tmp_path), "branch": "fix/pack-loop-1", "fixes": 1}
    res = pack_loop.fix_pr(
        r, entry, GREEN_TEST_MISSING, binary="claude", budget_usd=2.0, model="claude-haiku-5-5", max_fixes=3, output_dir=tmp_path
    )
    assert res.action == "fix"
    assert res.error == ""
    assert res.result_line == "RESULT: pushed added regression test"
    assert captured["note"] == "test-missing:pack-1"
    assert "test-missing" in captured["prompt"] and "/audit/validate_patch" in captured["prompt"]


def test_red_ci_bot_selects_red_and_test_missing_and_exhausts_at_max_ci_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    monkeypatch.setattr("auditor.merge_trust.github_slug", lambda repo: SLUG if repo == "demo" else "")

    prs = {
        _url(1): {
            "pack_id": "p-1",
            "repo": "demo",
            "checkout": "/x/demo",
            "branch": "fix/pack-loop-1",
            "model": "claude-haiku-5-5",
            "fixes": 0,
            "state": "",
            "needs_human": False,
        },
        _url(2): {
            "pack_id": "p-2",
            "repo": "demo",
            "checkout": "/x/demo",
            "branch": "fix/pack-loop-2",
            "model": "claude-sonnet-5-6",
            "fixes": 0,
            "state": "",
            "needs_human": False,
        },
        _url(3): {
            "pack_id": "p-3",
            "repo": "demo",
            "checkout": "/x/demo",
            "branch": "fix/pack-loop-3",
            "model": "claude-haiku-5-5",
            "fixes": pack_loop.MAX_CI_FIXES,
            "state": "",
            "needs_human": False,
        },
    }
    (out / "pack_loop" / "prs.json").write_text(json.dumps(prs), encoding="utf-8")

    who = pr_scanner.Bot("red_ci_bot", "red", max_sessions=2)
    assert who.state == "red"
    assert who.states == ("red", "test_missing")
    assert pr_scanner.STATES_FOR["red_ci_bot"] == ("red", "test_missing")

    views = {
        _url(1): GREEN_TEST_MISSING,
        _url(2): RED_VIEW,
        _url(3): {**DRAFT_EVIDENCE_TEST_MISSING, "headRefName": "fix/pack-loop-3"},
    }

    ran: list[tuple[str, str, str]] = []

    def fixer(r: pack_loop.CiResult, p: dict[str, Any], v: dict[str, Any], *, model: str, **_kw: Any) -> pack_loop.CiResult:
        ran.append((r.url, r.state, model))
        r.action = "fix"
        r.result_line = "RESULT: pushed"
        return r

    labelled: list[tuple[str, str]] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why, **_k: labelled.append((url, why)))

    # Pass 1: PR #1 (test_missing) and PR #2 (red) both run on their own author models!
    rep1 = pr_scanner.scan(
        out,
        who,
        binary="claude",
        day_usd=10.0,
        per_session_usd=3.0,
        view=lambda u: views[u],
        ci=functools.partial(pack_loop.ci_pass, fixer=fixer, sync=lambda _repo: ""),
        spent=lambda _n: 0.0,
        month=lambda: 100.0,
        preflight=lambda _b: "ok",
        now=NOW,
    )
    assert rep1.looked_at == 3
    assert ran == [(_url(1), "test_missing", "claude-haiku-5-5"), (_url(2), "red", "claude-sonnet-5-6")]
    saved = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert saved[_url(1)]["fixes"] == 1
    assert saved[_url(2)]["fixes"] == 1

    # Pass 2: PR #3 already has fixes == MAX_CI_FIXES -> ci_pass hands it to needs-human (fix-attempts-exhausted)!
    res3 = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda: 10.0,
        view=lambda u: views[u],
        fixer=fixer,
        urls=[_url(3)],
        states_only=list(who.states),
        sync=lambda _repo: "",
    )
    assert [r.action for r in res3] == ["needs_human"]
    assert labelled and labelled[0][0] == _url(3)
    assert "evidence test is still missing" in labelled[0][1]
    saved_after = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert saved_after[_url(3)]["needs_human"] is True

    # A leased test_missing PR is passed over without starting a second session.
    pr_lease.claim(out, _url(1), "claude-code:claude-haiku-5.5", now=max(NOW, datetime.now(UTC)))
    rep_leased = pr_scanner.scan(
        out,
        who,
        binary="claude",
        day_usd=10.0,
        per_session_usd=3.0,
        view=lambda u: views[u],
        ci=functools.partial(pack_loop.ci_pass, fixer=fixer, sync=lambda _repo: ""),
        spent=lambda _n: 0.0,
        month=lambda: 100.0,
        preflight=lambda _b: "ok",
        now=NOW + timedelta(hours=2),
    )
    assert _url(1) in rep_leased.leased


# ── 4. Pre-merge review regression tests (outside test_missing, ts ordering, hand_over/exclusive) ──


def _init_pr_repo(tmp_path: Path) -> tuple[Path, str]:
    """Create a bare origin + checkout with an origin/dev commit and a PR branch commit."""
    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    origin = tmp_path / "origin.git"
    co = tmp_path / "demo"
    git(tmp_path, "init", "-q", "--bare", "-b", "dev", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(co))
    git(co, "config", "user.email", "t@t")
    git(co, "config", "user.name", "t")
    (co / "pkg").mkdir()
    (co / "pkg" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (co / "tests").mkdir()
    (co / "tests" / "test_calc.py").write_text("def test_placeholder() -> None:\n    assert True\n", encoding="utf-8")
    git(co, "add", "-A")
    git(co, "commit", "-q", "-m", "base on dev")
    git(co, "push", "-q", "origin", "HEAD:dev")

    branch = "fix/pack-loop-1"
    git(co, "checkout", "-q", "-b", branch)
    # Intentionally unformatted production fix (extra blank lines / spacing) so wt.tidy would touch it on red CI.
    (co / "pkg" / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a+b\n\n\n", encoding="utf-8")
    git(co, "add", "-A")
    git(co, "commit", "-q", "-m", "fix add bug")
    git(co, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    git(co, "fetch", "-q", "origin")
    return co, branch


def test_outside_model_test_missing_skips_tidy_shortcircuit_and_uses_dedicated_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    co, branch = _init_pr_repo(tmp_path)
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)

    monkeypatch.setenv("XAI_API_KEY", "test-key")
    monkeypatch.setattr("auditor.model_scope.check", lambda *_a, **_k: None)
    monkeypatch.setattr("auditor.agent_tokens.session_token", lambda _a: "tok-test")
    monkeypatch.setattr(fix_loop.Worktree, "tidy", lambda self, *_a, **_k: ["pkg/calc.py"])

    seen_payloads: list[dict[str, Any]] = []
    turns = iter([
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_diff", "arguments": json.dumps({"path": "pkg/calc.py"})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10},
        },
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_2",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({
                                "path": "tests/test_calc.py",
                                "content": (
                                    "from pkg.calc import add\n\n"
                                    "def test_placeholder() -> None:\n    assert True\n\n"
                                    "def test_add_regression() -> None:\n    assert add(2, 3) == 5\n"
                                ),
                            }),
                        },
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 60, "completion_tokens": 20},
        },
        {
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": "call_3",
                        "type": "function",
                        "function": {"name": "done", "arguments": json.dumps({"summary": "Add add() regression test"})},
                    }],
                },
                "finish_reason": "tool_calls",
            }],
            "usage": {"prompt_tokens": 70, "completion_tokens": 15},
        },
    ])

    class _FakeResp:
        def __init__(self, body: dict[str, Any]) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._body

    def fake_post(url: str, **kw: Any) -> _FakeResp:
        payload = kw["json"]
        seen_payloads.append({"messages": list(payload["messages"]), "tools": list(payload.get("tools") or [])})
        return _FakeResp(next(turns))

    res = fix_loop.run_ci_fix(
        repo="demo",
        pack_id="pack-1",
        worktree=co,
        branch=branch,
        pr_url=_url(1),
        state="test_missing",
        detail="Draft: evidence\n\nWaiting for regression test.",
        model="xai/grok-4.7",
        agent="fix-loop:grok-4.7",
        lane="pr_scanner",
        budget_usd=2.0,
        output_dir=out,
        post=fake_post,
        push=False,
    )

    assert res["result"].startswith("RESULT: pushed ")
    assert len(seen_payloads) == 3
    first_msgs = seen_payloads[0]["messages"]
    # Dedicated TEST_MISSING_SYSTEM (no bash/curl/git shell instructions).
    assert "test-missing" in first_msgs[0]["content"]
    assert "/audit/validate_patch" not in first_msgs[0]["content"]
    # Trusted user instructions outside untrusted-repo-data; PR metadata fenced inside it.
    user_text = first_msgs[1]["content"]
    before_fence = user_text.split("```untrusted-repo-data", 1)[0]
    assert "labelled test-missing" in before_fence
    # the changed-files block comes first: take the fence that follows the context heading
    fenced = user_text.split("PR and pack context:", 1)[1].split("```untrusted-repo-data", 1)[1].split("\n```", 1)[0]
    assert "Waiting for regression test." in fenced
    assert user_text.count("Waiting for regression test.") == 1
    assert "read_diff" in {t["function"]["name"] for t in seen_payloads[0]["tools"]}
    # Commit subject uses regression-test prefix, not "fix CI".
    subject = subprocess.run(
        ["git", "-C", str(co), "log", "-1", "--format=%s"], check=True, capture_output=True, text=True
    ).stdout.strip()
    assert subject.startswith("add regression test [")

    # Also verify pack_loop.fix_pr with outside=True passes only untrusted PR body metadata, never shell prompt.
    captured_fix: dict[str, Any] = {}
    monkeypatch.setattr(pack_loop, "branch_worktree", lambda _co, _br, **_k: co)
    monkeypatch.setattr(
        fix_loop,
        "run_ci_fix",
        lambda **kw: captured_fix.update(kw) or {"result": "RESULT: pushed ok", "total_cost_usd": 0.1, "num_turns": 1},
    )
    r = pack_loop.CiResult(url=_url(1), pack_id="pack-1", repo="demo", state="test_missing")
    entry = {"pack_id": "pack-1", "repo": "demo", "checkout": str(co), "branch": branch, "fixes": 1}
    pack_loop.fix_pr(
        r, entry, DRAFT_EVIDENCE_TEST_MISSING, binary="claude", budget_usd=2.0, model="xai/grok-4.7",
        max_fixes=3, output_dir=out,
    )
    assert captured_fix["state"] == "test_missing"
    assert "/audit/validate_patch" not in captured_fix["detail"]
    assert "Waiting for regression test." in captured_fix["detail"]


def test_record_routing_outcome_chronological_sorting_and_undated_pre_reset_filtering(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    report_dir = tmp_path / pack_loop.REPORT_DIR
    report_dir.mkdir(parents=True)

    base = datetime.now(UTC) - timedelta(hours=2)
    newer_ok_start = (base + timedelta(minutes=20)).isoformat(timespec="seconds")
    newer_ok_end = (base + timedelta(minutes=20, seconds=30)).isoformat(timespec="seconds")
    log_day = base.strftime("%Y-%m-%d")

    # Write a daily log containing a LATER resolved session (+20m) and an undated legacy failure.
    rows = [
        {
            "pick": {"id": "p-undated", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
            "started_at": "",
            "ended_at": "",
            "model": "xai/grok-4.7",
            "agent": "fix-loop:grok-4.7",
            "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
            "started": True,
            "cost_usd": 0.2,
            "status_after": "open",
            "is_error": True,
        },
        {
            "pick": {"id": "p-newer-ok", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
            "started_at": newer_ok_start,
            "ended_at": newer_ok_end,
            "model": "xai/grok-4.7",
            "agent": "fix-loop:grok-4.7",
            "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
            "started": True,
            "cost_usd": 0.2,
            "status_after": "resolved",
            "is_error": False,
        },
    ]
    (report_dir / f"{log_day}.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # Out-of-order older failures (+5m, +10m, +15m) arrive after +20m is already in the daily log:
    # chronologically the latest observation is STILL +20m (resolved), so consecutive_failures must be 0!
    for idx, mins in enumerate((5, 10, 15)):
        ts = (base + timedelta(minutes=mins)).isoformat(timespec="seconds")
        st = pack_loop.record_routing_outcome(
            tmp_path, _standby_outcome(f"p-early-{idx}", started_at=ts, is_error=True), routing_cfg=cfg
        )
        assert st is not None and not st.tripped
        assert st.metrics["consecutive_failures"] == 0

    # Undated incoming observation gets a current UTC timestamp automatically when persisted.
    undated_in = _standby_outcome("p-now", started_at="", is_error=True)
    st_now = pack_loop.record_routing_outcome(tmp_path, undated_in, routing_cfg=cfg)
    assert st_now is not None and st_now.metrics["consecutive_failures"] == 1
    persisted = [
        json.loads(line)
        for line in (report_dir / pack_loop.STANDBY_HISTORY_NAME).read_text(encoding="utf-8").splitlines()
    ]
    assert persisted[-1]["pack_id"] == "p-now"
    assert persisted[-1]["ts"]  # populated with valid UTC ISO timestamp

    # After human_reset_breaker, the undated legacy failure in the daily log MUST NOT survive filtering!
    task_routing.human_reset_breaker(
        tmp_path,
        task_type="bug_security",
        tier="MEDIUM",
        agent="fix-loop:grok-4.7",
        actor_reason="resetting after fixing standby prompt",
    )
    future_ts = (datetime.now(UTC) + timedelta(minutes=10)).isoformat(timespec="seconds")
    st_after = pack_loop.record_routing_outcome(
        tmp_path, _standby_outcome("p-post", started_at=future_ts, is_error=True), routing_cfg=cfg
    )
    assert st_after is not None and not st_after.tripped
    assert st_after.metrics["n_completed"] == 1
    assert st_after.metrics["consecutive_failures"] == 1


def test_a_reset_while_an_outcome_is_recorded_is_not_undone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _routing_cfg()
    failures = [_standby_outcome(f"p-{i}", started_at=f"2026-12-20T01:0{i}:00+00:00", is_error=True) for i in range(4)]
    before = [pack_loop.record_routing_outcome(tmp_path, o, routing_cfg=cfg) for o in failures[:3]][-1]
    assert before is not None and before.tripped
    real = task_routing.get_circuit_state

    def read_then_reset(out: Path, **unit: str) -> task_routing.CircuitState:
        state = real(out, **unit)
        task_routing.human_reset_breaker(out, **unit, actor_reason="the provider's outage is over")
        return state

    with monkeypatch.context() as m:
        m.setattr(task_routing, "get_circuit_state", read_then_reset)
        after = pack_loop.record_routing_outcome(tmp_path, failures[3], routing_cfg=cfg)
    assert after is not None and not after.tripped and len(after.reset_history) == 1


def test_exclusive_first_and_outage_hand_over_honor_task_routing_and_circuit_breakers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _routing_cfg()
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda _repo: True)
    monkeypatch.setattr("auditor.model_scope.public", lambda _repo: True)

    # 1. exclusive_first under routing_cfg: module_cycle/MEDIUM has only Claude Sonnet (exclusive),
    # whereas bug_security/MEDIUM has Claude + Gemini + Grok (shared).
    shared_id = _find_item_in_band("bug-med-v1", 2000, 10000, prefix="pack-sh")
    p_shared = _pick(shared_id, severity="MEDIUM", kind="nightly", finding_class="null_deref")
    # Pick a shared pack that hashes to Claude Sonnet so it competes in Claude's MEDIUM slots.
    for i in range(500):
        cand = _pick(f"pack-cl-sh-{i}", severity="MEDIUM", kind="nightly", finding_class="null_deref")
        r_cand = pack_loop.route(cand, routing_cfg=cfg, output_dir=tmp_path)
        if r_cand.model == "claude-sonnet-5-6" and r_cand.deal["pool"] == "regular_share":
            p_shared = cand
            break
    p_excl = _pick("pack-cycle-1", severity="MEDIUM", kind="module_cycle", finding_class="module_cycle")

    r_shared = pack_loop.route(p_shared, routing_cfg=cfg, output_dir=tmp_path)
    r_excl = pack_loop.route(p_excl, routing_cfg=cfg, output_dir=tmp_path)
    assert not pack_loop.exclusive(p_shared, r_shared, routing_cfg=cfg, output_dir=tmp_path)
    assert pack_loop.exclusive(p_excl, r_excl, routing_cfg=cfg, output_dir=tmp_path)

    ordered = pack_loop.exclusive_first([p_shared, p_excl], routing_cfg=cfg, output_dir=tmp_path)
    assert [p.id for p in ordered] == [p_excl.id, p_shared.id]

    # 2. Outage hand_over in pack_loop.run() under routing_cfg:
    # Trip grok-4.7 in (bug_security, MEDIUM), then simulate xai or gemini going down with NO_CREDIT ->
    # hand_over must fail over via task_routing to Claude (never the tripped grok-4.7!).
    out = tmp_path / "run_out"
    co = tmp_path / "demo"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("", encoding="utf-8")

    task_routing.evaluate_and_trip(
        out,
        task_type="bug_security",
        tier="MEDIUM",
        agent="fix-loop:grok-4.7",
        consecutive_failures=3,
        n_completed=3,
        n_resolved=0,
    )

    # Find 2 packs in bug_security/MEDIUM that route to gemini/gemini-4-neon.
    gem_ids: list[str] = []
    for i in range(5000):
        cand_id = f"pack-gem-{i}"
        r = pack_loop.route(_pick(cand_id, severity="MEDIUM"), routing_cfg=cfg, output_dir=out)
        if r.model == "gemini/gemini-4-neon":
            gem_ids.append(cand_id)
            if len(gem_ids) == 2:
                break
    assert len(gem_ids) == 2

    (out / "agent_packs").mkdir(parents=True)
    (out / "agent_packs" / "INDEX.json").write_text(
        json.dumps(
            {
                "packs": [
                    {
                        "id": pid,
                        "repo": "demo",
                        "kind": "nightly",
                        "status": "open",
                        "severity": "MEDIUM",
                        "score": 0.9 - idx * 0.1,
                        "title": "Off-by-one in pagination cursor",
                        "file_path": f"/x/demo/pkg/g{idx}.py",
                    }
                    for idx, pid in enumerate(gem_ids)
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"demo": co})

    ran_sessions: list[tuple[str, str, bool]] = []

    def worker(pick: pack_loop.Pick, *, handed: pack_loop.Route | None = None, routing_cfg: Any = None, **_kw: Any) -> pack_loop.Outcome:
        r = handed or pack_loop.route(pick, routing_cfg=routing_cfg, output_dir=out)
        ran_sessions.append((pick.id, r.model, bool(handed)))
        if r.model == "gemini/gemini-4-neon":
            return pack_loop.Outcome(
                pick=pick,
                started_at="2026-12-20T01:00:00+00:00",
                ended_at="2026-12-20T01:00:05+00:00",
                model=r.model,
                agent=pack_loop.session_agent(r.model),
                tier=r.tier,
                deal=r.deal,
                started=True,
                cost_usd=0.0,
                is_error=True,
                refused=True,
                outage=model_outage.NO_CREDIT,
                status_after="open",
            )
        return pack_loop.Outcome(
            pick=pick,
            started_at="2026-12-20T01:05:00+00:00",
            ended_at="2026-12-20T01:05:30+00:00",
            model=r.model,
            agent=pack_loop.session_agent(r.model),
            tier=r.tier,
            deal=r.deal,
            handed=r.handed,
            started=True,
            cost_usd=0.5,
            status_after="resolved",
        )

    rep = pack_loop.run(
        out,
        api=pack_loop.Api("http://audit.local", "tok"),
        binary="claude",
        limit=5,
        budget_usd=50.0,
        per_pack_usd=5.0,
        provider_budgets={"gemini": 50.0, "xai": 50.0, "openrouter": 50.0},
        ci=lambda *_a, **_k: [],
        holds=lambda _pid, _st: "",
        sync=lambda _repo: "",
        worker=worker,
        routing_cfg=cfg,
    )

    # First gemini session gets NO_CREDIT -> both packs handed over via task_routing to claude-sonnet-5-6
    # (never tripped xai/grok-4.7!).
    handed_runs = [(pid, m) for pid, m, is_handed in ran_sessions if is_handed]
    assert len(handed_runs) == 2
    assert all(m == "claude-sonnet-5-6" for _, m in handed_runs)
    assert any(o.handed.get("from") == "gemini/gemini-4-neon" for o in rep.outcomes)


def test_task_routing_gives_a_low_pack_one_outside_model_failed_to_another_but_not_the_same() -> None:
    cfg = _routing_cfg()
    luna = "openrouter/openai/gpt-5.6-luna"

    def models(severity: str, **kw: Any) -> set[str]:
        return {pack_loop.route_with_task_policy(
            _pick(f"p{i}", severity, **kw),
            routing_cfg=cfg, public_repo=True, allow_outside_models=True).model for i in range(80)}

    assert luna in models("LOW", outside_failed=1, outside_agents=("fix-loop:grok-4.7",))
    assert "xai/grok-4.7" not in models("LOW", outside_failed=1, outside_agents=("fix-loop:grok-4.7",))
    for kw in ({"outside_agents": ("fix-loop:gemini-4-neon", "fix-loop:grok-4.7")}, {}):
        assert all(m.startswith("claude-") for m in models("LOW", outside_failed=2, **kw))
    assert all(m.startswith("claude-") for m in models("MEDIUM", outside_failed=1, outside_agents=("fix-loop:grok-4.7",)))


def test_pack_escalation_never_lowers_a_higher_severity_tier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from auditor import pre_escalation

    cfg = _routing_cfg()
    # Record a MEDIUM floor escalation (e.g. from an earlier LOW session on haiku) for a pack that is now HIGH.
    pre_escalation.record_pack_escalation(
        tmp_path,
        pre_escalation.PackEscalation(
            pack_id="pack-promoted-high",
            escalated_from_agent="claude-code:claude-haiku-5.5",
            escalated_from_model="claude-haiku-5-5",
            closed_pr_url=_url(99),
            reason="exhausted CI fix retries at LOW",
            min_severity="MEDIUM",
            escalated_at="2026-12-20T00:00:00+00:00",
        ),
    )

    p_high = _pick("pack-promoted-high", severity="HIGH", kind="nightly", finding_class="null_deref")
    r_tr = pack_loop.route_with_task_policy(
        p_high,
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=True,
        allow_outside_models=True,
        today=date(2026, 12, 20),
    )
    assert r_tr.deal["tier"] == "HIGH"
    assert r_tr.model in {"claude-opus-5-6", "gemini/gemini-4-carbon", "claude-opus-5-5"}

    # Comparisons route() must also preserve HIGH instead of downgrading to MEDIUM (SONNET).
    monkeypatch.delenv(pack_loop.USE_TASK_ROUTING_ENV, raising=False)
    monkeypatch.delenv(pack_loop.ROUTING_MODE_ENV, raising=False)
    r_comp = pack_loop.route(p_high, output_dir=tmp_path)
    assert r_comp.deal["tier"] == "HIGH"
    assert r_comp.model != pack_loop.SONNET


def test_fallback_cell_models_apply_scope_breaker_and_hold_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _routing_cfg()
    monkeypatch.setattr("auditor.model_scope.public", lambda _repo: False)
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda _repo: False)

    # module_cycle only defines MEDIUM in _routing_cfg(), so LOW hits the missing-cell fallback,
    # and an unknown severity hits the unmapped-tier fallback.
    p_missing_cell = _pick("pack-mc-low", severity="LOW", kind="module_cycle", finding_class="module_cycle")
    r_low = pack_loop.Route(
        pack_loop.MODEL, "regular_share", "LOW", deal={"tier": "LOW", "routing_mode": "task_routing"}
    )
    p_unmapped = _pick("pack-unmapped", severity="UNMAPPED_SEV", kind="nightly", finding_class="null_deref")
    r_unmapped = pack_loop.Route(
        pack_loop.MODEL, "regular_share", "HIGH", deal={"tier": "HIGH", "routing_mode": "task_routing"}
    )

    # When MODEL is eligible, fallback keeps MODEL (1 provider -> exclusive == True).
    assert pack_loop.exclusive(p_missing_cell, r_low, routing_cfg=cfg, output_dir=tmp_path)
    assert pack_loop.exclusive(p_unmapped, r_unmapped, routing_cfg=cfg, output_dir=tmp_path)

    # Hold callback, outside opt-in, public-only scope, and tripped circuit breakers must all filter the fallback.
    assert not pack_loop.exclusive(
        p_missing_cell,
        r_low,
        hold=lambda m, _p: ("held", "blocked") if m == pack_loop.MODEL else ("", ""),
        routing_cfg=cfg,
        output_dir=tmp_path,
    )

    task_routing.evaluate_and_trip(
        tmp_path,
        task_type="module_cycle",
        tier="LOW",
        agent=pack_loop.AGENT,
        consecutive_failures=3,
        n_completed=3,
        n_resolved=0,
    )
    assert not pack_loop.exclusive(p_missing_cell, r_low, routing_cfg=cfg, output_dir=tmp_path)

    # Outside / public-only MODEL on a private, non-opted-in repo must also be filtered out on both fallback paths.
    monkeypatch.setattr(pack_loop, "MODEL", "openrouter/openai/gpt-5.6-luna")
    assert not pack_loop.exclusive(p_unmapped, r_unmapped, routing_cfg=cfg, output_dir=tmp_path)


def test_record_routing_outcome_upserts_over_stale_daily_log_row(tmp_path: Path) -> None:
    cfg = _routing_cfg()
    report_dir = tmp_path / pack_loop.REPORT_DIR
    report_dir.mkdir(parents=True)

    # Seed 2 earlier failures plus a 3rd row in the daily log recorded in a stale pre-failure state
    # (status_after="resolved", is_error=False) sharing the same (started_at, pack_id, agent) dedupe key.
    daily_rows = [
        {
            "pick": {"id": "p-fail-1", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
            "started_at": "2026-12-20T01:00:00+00:00",
            "ended_at": "2026-12-20T01:00:30+00:00",
            "model": "xai/grok-4.7",
            "agent": "fix-loop:grok-4.7",
            "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
            "started": True,
            "cost_usd": 0.2,
            "status_after": "open",
            "is_error": True,
        },
        {
            "pick": {"id": "p-fail-2", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
            "started_at": "2026-12-20T01:05:00+00:00",
            "ended_at": "2026-12-20T01:05:30+00:00",
            "model": "xai/grok-4.7",
            "agent": "fix-loop:grok-4.7",
            "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
            "started": True,
            "cost_usd": 0.2,
            "status_after": "open",
            "is_error": True,
        },
        {
            "pick": {"id": "p-same-attempt", "repo": "demo", "severity": "MEDIUM", "kind": "nightly"},
            "started_at": "2026-12-20T01:10:00+00:00",
            "ended_at": "2026-12-20T01:10:05+00:00",
            "model": "xai/grok-4.7",
            "agent": "fix-loop:grok-4.7",
            "deal": {"pool": "standby", "task_type": "bug_security", "tier": "MEDIUM", "agent": "fix-loop:grok-4.7"},
            "started": True,
            "cost_usd": 0.2,
            "status_after": "resolved",
            "is_error": False,
            "pr_url": _url(11),
        },
    ]
    (report_dir / "2026-12-20.jsonl").write_text(
        "\n".join(json.dumps(r) for r in daily_rows) + "\n", encoding="utf-8"
    )

    # Now pass the authoritative failed finish for p-same-attempt (same started_at + pack_id + agent):
    # it must override the stale daily-log row and trip consecutive_failures == 3!
    st = pack_loop.record_routing_outcome(
        tmp_path,
        _standby_outcome("p-same-attempt", started_at="2026-12-20T01:10:00+00:00", status_after="open", is_error=True),
        routing_cfg=cfg,
    )
    assert st is not None and st.tripped
    assert st.metrics["consecutive_failures"] == 3
    assert st.metrics["n_completed"] == 3
    assert st.metrics["n_resolved"] == 0
