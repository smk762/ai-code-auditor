"""Tests for the in-family PR lifecycle cost ledger (auditor/lifecycle_cost.py, #2263)."""
from __future__ import annotations

import ast
import json
import tempfile
from pathlib import Path
from typing import Any

import pytest

from auditor import lifecycle_cost as lc
from auditor import rankings


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _write_index(output_dir: Path, packs: list[dict[str, Any]]) -> None:
    path = output_dir / "agent_packs" / "INDEX.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"packs": packs}), encoding="utf-8")


def _loop_row(
    pack_id: str,
    *,
    repo: str = "ai-code-auditor",
    kind: str = "bughunt",
    finding_class: str = "logic_error",
    severity: str = "MEDIUM",
    agent: str = "fix-loop:gpt-5.6-luna",
    model: str = "openrouter/openai/gpt-5.6-luna",
    billing: str = "api",
    cost_usd: float = 0.02,
    turns: int = 8,
    started: bool = True,
    started_at: str = "2026-12-25T01:00:00+00:00",
    status_after: str = "resolved",
    pr_url: str = "",
    comparison: str = "",
    deal: dict[str, Any] | None = None,
    preflight: str = "",
) -> dict[str, Any]:
    return {
        "pick": {
            "id": pack_id,
            "repo": repo,
            "severity": severity,
            "score": 5.0,
            "status": "open",
            "checkout": tempfile.mkdtemp(prefix=f"{repo}-"),
            "kind": kind,
            "finding_class": finding_class,
            "title": f"Finding for {pack_id}",
        },
        "started_at": started_at,
        "ended_at": started_at,
        "model": model,
        "agent": agent,
        "comparison": comparison,
        "deal": deal if deal is not None else {},
        "billing": billing,
        "started": started,
        "cost_usd": cost_usd,
        "turns": turns,
        "status_after": status_after,
        "pr_url": pr_url,
        "preflight": preflight,
        "session_id": f"sess-{pack_id}-{started_at}",
    }


def _ci_row(
    *,
    url: str = "",
    pack_id: str = "",
    repo: str = "ai-code-auditor",
    state: str = "red",
    action: str = "fix",
    bot: str = "red_ci_bot",
    agent: str = "fix-loop:gpt-5.6-luna",
    model: str = "openrouter/openai/gpt-5.6-luna",
    billing: str = "api",
    cost_usd: float = 0.05,
    turns: int = 6,
    started_at: str = "2026-12-25T02:00:00+00:00",
    refused: bool = False,
    limited: bool = False,
    box_refused: bool = False,
) -> dict[str, Any]:
    return {
        "url": url,
        "pack_id": pack_id,
        "repo": repo,
        "state": state,
        "action": action,
        "bot": bot,
        "agent": agent,
        "model": model,
        "billing": billing,
        "cost_usd": cost_usd,
        "turns": turns,
        "started_at": started_at,
        "refused": refused,
        "limited": limited,
        "box_refused": box_refused,
        "session_id": f"ci-{state}-{pack_id}-{started_at}",
    }


def test_loop_fixture_uses_private_unique_checkout_paths() -> None:
    first = _loop_row("pack-one")["pick"]["checkout"]
    second = _loop_row("pack-one")["pick"]["checkout"]

    assert first != second
    assert Path(first).parent == Path(tempfile.gettempdir())
    assert Path(first).name.startswith("ai-code-auditor-")


# ── Constants & classifiers ──────────────────────────────────────────────────


@pytest.mark.parametrize("started_at", [float("nan"), float("inf"), float("-inf"), 10**100, True, False])
def test_lifecycle_join_ignores_invalid_numeric_timestamps(started_at: Any) -> None:
    row = _loop_row("pack-invalid-timestamp", started_at=started_at)
    assert len(lc.join_lifecycle_records([row], [])) == 1


def test_lifecycle_join_discards_non_finite_cost_amounts() -> None:
    pack_id = "pack-non-finite-cost"
    loop_runs = [_loop_row(pack_id, cost_usd="1e400", pr_url="https://example.test/pull/1")]
    ci_runs = [
        _ci_row(
            url="https://example.test/pull/1",
            pack_id=pack_id,
            cost_usd="Infinity",
        )
    ]

    (record,) = lc.join_lifecycle_records(loop_runs, ci_runs)

    assert record.initial_cost_usd == 0.0
    assert record.ci_fix_cost_usd == 0.0
    assert record.total_cost_usd == 0.0


def test_lifecycle_join_ignores_non_finite_turn_counts() -> None:
    pack_id = "pack-non-finite-turns"
    # json.loads accepts `Infinity`, so a recorded turns count can be a float infinity. The row is a plain session:
    # nothing else in it says it was skipped, so reading its turns is what decides.
    loop_runs = [_loop_row(pack_id, cost_usd=0.0, turns=float("inf"))]
    ci_runs = [_ci_row(pack_id=pack_id, cost_usd=0.0, turns=float("inf"))]

    records = lc.join_lifecycle_records(loop_runs, ci_runs)

    assert [record.pack_id for record in records] == [pack_id]


def test_lifecycle_join_survives_a_turn_count_past_what_a_number_holds() -> None:
    # The refusal check reads the same turn count: a corrupt one must not cost the row its place in the ledger.
    pack_id = "pack-huge-turns"
    row = {**_loop_row(pack_id, cost_usd=0.0, turns=10**400), "is_error": True}

    records = lc.join_lifecycle_records([row], [])

    assert [record.pack_id for record in records] == [pack_id]


def test_canonical_constants() -> None:
    assert lc.TASK_TYPES == ("bug_security", "architecture", "module_cycle", "cortex_dedupe")
    assert lc.SEVERITY_TIERS == ("LOW", "MEDIUM", "HIGH")
    assert lc.POOLS == ("trial", "standby", "regular_share", "pinned")


def test_join_ignores_ci_run_without_matching_lifecycle_record() -> None:
    records = lc.join_lifecycle_records(
        [_loop_row("pack-existing")],
        [_ci_row(pack_id="pack-missing", started_at="2026-12-25T02:00:00+00:00")],
    )
    assert [record.pack_id for record in records] == ["pack-existing"]


def test_pick_ci_target_returns_none_for_empty_candidates() -> None:
    records = lc.join_lifecycle_records(
        [],
        [_ci_row(
            pack_id="pack-missing",
            agent="fix-loop:gpt-5.6-luna",
            model="openrouter/openai/gpt-5.6-luna",
        )],
    )
    assert records == []


@pytest.mark.parametrize(
    ("kind", "finding_class", "expected"),
    [
        ("bughunt", "ssrf", "bug_security"),
        ("security", "fail_open", "bug_security"),
        ("nightly", "", "bug_security"),
        ("", "", "bug_security"),
        ("architecture", "", "architecture"),
        ("ARCHITECTURE", "logic_error", "architecture"),
        ("structure", "", "module_cycle"),
        ("module_cycle", "", "module_cycle"),
        ("private_import", "", "module_cycle"),
        ("architecture", "module_cycle", "module_cycle"),
        ("bughunt", "private_import", "module_cycle"),
        ("extraction", "", "cortex_dedupe"),
        ("bughunt", "cortex_copy", "cortex_dedupe"),
        ("architecture", "shared_helper", "cortex_dedupe"),
        ("nightly", "duplicate_logic", "cortex_dedupe"),
    ],
)
def test_classify_task_type_across_all_four_types(kind: str, finding_class: str, expected: str) -> None:
    assert lc.classify_task_type(kind=kind, finding_class=finding_class) == expected
    assert expected in lc.TASK_TYPES


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("LOW", "LOW"),
        ("low", "LOW"),
        ("INFO", "LOW"),
        ("info", "LOW"),
        ("MEDIUM", "MEDIUM"),
        ("medium", "MEDIUM"),
        ("HIGH", "HIGH"),
        ("CRITICAL", "HIGH"),
        ("critical", "HIGH"),
        ("", "HIGH"),
        ("UNKNOWN", "HIGH"),
    ],
)
def test_classify_severity_tier_aligned_with_risk(raw: str, expected: str) -> None:
    assert lc.classify_severity_tier(raw) == expected
    assert expected in lc.SEVERITY_TIERS


def test_infer_pool_explicit_and_historical_fallbacks(tmp_path: Path) -> None:
    # Explicit deal.pool takes precedence for every canonical pool.
    for pool in lc.POOLS:
        assert lc.infer_pool({"deal": {"pool": pool}, "comparison": "outside-medium"}) == pool

    # Invalid explicit pool falls back to comparison semantics.
    assert lc.infer_pool({"deal": {"pool": "invalid"}, "comparison": "low-openrouter-1"}) == "trial"

    # Auto-detection from repo config/comparisons.yaml: sample entries -> trial, share_pct entries -> regular_share.
    repo_samples = lc.load_sample_comparisons()
    assert {"low-cheap-4way-1", "low-flash-1", "low-openrouter-1"} <= repo_samples
    assert lc.infer_pool({"comparison": "low-openrouter-1"}) == "trial"
    assert lc.infer_pool({"comparison": "low-flash-1"}) == "trial"
    assert lc.infer_pool({"comparison": "low-luna-1"}) == "regular_share"
    assert lc.infer_pool({"comparison": "outside-medium"}) == "regular_share"
    assert lc.infer_pool({}) == "regular_share"

    # Custom comparisons.yaml via load_sample_comparisons(config_path=...).
    cfg = tmp_path / "comparisons.yaml"
    cfg.write_text(
        "comparisons:\n"
        "  - name: custom-trial-1\n"
        "    tier: LOW\n"
        "    sample: samples/custom-trial-1.json\n"
        "    arms: []\n"
        "  - name: custom-share-1\n"
        "    tier: LOW\n"
        "    arms: []\n",
        encoding="utf-8",
    )
    custom_samples = lc.load_sample_comparisons(cfg)
    assert custom_samples == frozenset({"custom-trial-1"})
    assert lc.infer_pool({"comparison": "custom-trial-1"}, sample_comparisons=custom_samples) == "trial"
    assert lc.infer_pool({"comparison": "custom-share-1"}, sample_comparisons=custom_samples) == "regular_share"


# ── Lifecycle joins, cleanup overhead, external review, plan billing ─────────

def test_join_initial_and_multiple_ci_sessions_catches_cheap_fixer_expensive_cleanup() -> None:
    pr1 = "https://github.com/smk762/ai-code-auditor/pull/2101"
    pr2 = "https://github.com/smk762/ai-code-auditor/pull/2102"
    loop_runs = [
        # Preflight-skipped and non-started $0 rows must be ignored.
        _loop_row("pack-skip-pre", preflight="already fixed on dev", started=False, cost_usd=0.0, turns=0),
        _loop_row("pack-skip-nostart", started=False, cost_usd=0.0, turns=0),
        # Cheap initial fixer ($0.01) that triggers red, conflict, test_missing, and in-family review.
        _loop_row(
            "pack-cheap-messy",
            kind="bughunt",
            finding_class="logic_error",
            severity="LOW",
            agent="fix-loop:gpt-5.6-luna",
            model="openrouter/openai/gpt-5.6-luna",
            cost_usd=0.01,
            pr_url=pr1,
            status_after="resolved",
            comparison="low-openrouter-1",
        ),
        # Second PR that only matches CI via pack_id fallback (initial row had blank pr_url) and resolves via INDEX.
        _loop_row(
            "pack-fallback-id",
            kind="bughunt",
            finding_class="logic_error",
            severity="LOW",
            agent="fix-loop:gpt-5.6-luna",
            model="openrouter/openai/gpt-5.6-luna",
            cost_usd=0.02,
            pr_url="",
            status_after="unverified",
            comparison="low-luna-1",
            started_at="2026-12-25T01:15:00+00:00",
        ),
    ]
    ci_runs = [
        # Refused $0 CI attempt should be skipped.
        _ci_row(url=pr1, pack_id="pack-cheap-messy", state="red", cost_usd=0.0, turns=0, refused=True),
        # Red CI fix (joined by pr_url).
        _ci_row(url=pr1, pack_id="pack-cheap-messy", state="red", bot="red_ci_bot", cost_usd=0.04),
        # Conflict resolution (joined by pr_url).
        _ci_row(
            url=pr1,
            pack_id="pack-cheap-messy",
            state="conflict",
            bot="conflict_resolution_bot",
            cost_usd=0.03,
            started_at="2026-12-25T03:00:00+00:00",
        ),
        # Missing-test fix (joined by pr_url, counted under ci_fix).
        _ci_row(
            url=pr1,
            pack_id="pack-cheap-messy",
            state="test_missing",
            bot="red_ci_bot",
            cost_usd=0.02,
            started_at="2026-12-25T04:00:00+00:00",
        ),
        # Fallback join by pack_id when initial session had no pr_url.
        _ci_row(
            url=pr2,
            pack_id="pack-fallback-id",
            state="red",
            bot="red_ci_bot",
            cost_usd=0.05,
            started_at="2026-12-25T05:00:00+00:00",
        ),
    ]
    index = {
        "pack-cheap-messy": {"id": "pack-cheap-messy", "status": "resolved", "severity": "LOW"},
        "pack-fallback-id": {"id": "pack-fallback-id", "status": "resolved", "severity": "LOW"},
    }

    records = lc.join_lifecycle_records(loop_runs, ci_runs, index=index)
    assert len(records) == 2
    by_id = {r.pack_id: r for r in records}

    messy = by_id["pack-cheap-messy"]
    assert messy.pool == "trial"
    assert messy.initial_sessions == 1
    assert messy.ci_fix_sessions == 2  # red + test_missing
    assert messy.conflict_sessions == 1
    assert messy.review_sessions == 0
    assert messy.initial_cost_usd == pytest.approx(0.01)
    assert messy.ci_fix_cost_usd == pytest.approx(0.06)
    assert messy.conflict_cost_usd == pytest.approx(0.03)
    assert messy.in_family_followup_usd == pytest.approx(0.09)
    assert messy.external_review_usd == pytest.approx(0.0)
    assert messy.total_cost_usd == pytest.approx(0.10)
    assert messy.outcome == "resolved"
    assert messy.to_dict()["total_cost_usd"] == pytest.approx(0.10)

    fallback = by_id["pack-fallback-id"]
    assert fallback.pr_url == pr2
    assert fallback.pool == "regular_share"
    assert fallback.ci_fix_sessions == 1
    assert fallback.ci_fix_cost_usd == pytest.approx(0.05)
    assert fallback.total_cost_usd == pytest.approx(0.07)
    assert fallback.outcome == "resolved"  # credited via INDEX.json awaiting-evidence resolution

    (cell,) = lc.summarize_cells(records)
    assert (cell.task_type, cell.severity_tier, cell.n_total, cell.n_resolved) == ("bug_security", "LOW", 2, 2)
    assert (cell.n_with_pr, cell.n_followup_prs, cell.followup_rate) == (2, 2, 1.0)
    assert cell.initial_usd == pytest.approx(0.03)
    assert cell.followup_usd == pytest.approx(0.14)
    assert cell.total_usd == pytest.approx(0.17)
    assert cell.mean_lifecycle_usd == pytest.approx(0.085)
    assert cell.usd_per_resolved == pytest.approx(0.085)
    assert cell.usd_per_success == pytest.approx(0.085)
    # 0.14 / 0.17 = 0.8235 -> catches cheap initial fixer with high cleanup overhead!
    assert cell.cleanup_overhead_ratio == pytest.approx(0.14 / 0.17, abs=1e-4)
    assert cell.to_dict()["cleanup_overhead_ratio"] == cell.cleanup_overhead_ratio


def test_separates_in_family_followup_external_review_and_plan_estimates() -> None:
    pr_api = "https://github.com/smk762/ai-code-auditor/pull/2201"
    pr_plan = "https://github.com/smk762/ai-code-auditor/pull/2202"
    loop_runs = [
        # API-billed Luna PR that gets in-family red fix, same-agent review, and external Opus review_bot oversight.
        _loop_row(
            "pack-api",
            agent="fix-loop:gpt-5.6-luna",
            model="openrouter/openai/gpt-5.6-luna",
            billing="api",
            cost_usd=0.02,
            pr_url=pr_api,
            status_after="resolved",
            severity="MEDIUM",
        ),
        # Plan-billed Opus PR whose cost must NEVER pollute backed API USD.
        _loop_row(
            "pack-plan",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="plan",
            cost_usd=1.80,
            pr_url=pr_plan,
            status_after="resolved",
            severity="HIGH",
            deal={"pool": "standby"},
        ),
    ]
    ci_runs = [
        # In-family commit follow-up by author agent (Luna).
        _ci_row(
            url=pr_api,
            pack_id="pack-api",
            state="red",
            bot="red_ci_bot",
            agent="fix-loop:gpt-5.6-luna",
            model="openrouter/openai/gpt-5.6-luna",
            billing="api",
            cost_usd=0.05,
        ),
        # External review oversight by Opus on Luna's PR.
        _ci_row(
            url=pr_api,
            pack_id="pack-api",
            state="review",
            action="review",
            bot="review_bot",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="api",
            cost_usd=0.35,
            started_at="2026-12-25T03:00:00+00:00",
        ),
        # Plan-billed follow-up on the plan PR -> must stay in plan_estimated_usd.
        _ci_row(
            url=pr_plan,
            pack_id="pack-plan",
            state="conflict",
            bot="conflict_resolution_bot",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="plan",
            cost_usd=0.70,
            started_at="2026-12-25T03:30:00+00:00",
        ),
        # Same-agent in-family review on the plan PR (plan-billed).
        _ci_row(
            url=pr_plan,
            pack_id="pack-plan",
            state="review",
            action="review",
            bot="review_bot",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="plan",
            cost_usd=0.40,
            started_at="2026-12-25T04:00:00+00:00",
        ),
    ]

    records = lc.join_lifecycle_records(loop_runs, ci_runs)
    by_id = {r.pack_id: r for r in records}

    api_rec = by_id["pack-api"]
    assert api_rec.initial_cost_usd == pytest.approx(0.02)
    assert api_rec.ci_fix_cost_usd == pytest.approx(0.05)
    assert api_rec.review_cost_usd == pytest.approx(0.35)
    assert api_rec.in_family_followup_usd == pytest.approx(0.05)
    assert api_rec.external_review_usd == pytest.approx(0.35)
    assert api_rec.total_cost_usd == pytest.approx(0.42)
    assert api_rec.plan_estimated_usd == pytest.approx(0.0)

    plan_rec = by_id["pack-plan"]
    assert plan_rec.pool == "standby"
    assert plan_rec.initial_cost_usd == 0.0
    assert plan_rec.conflict_cost_usd == 0.0
    assert plan_rec.review_cost_usd == 0.0
    assert plan_rec.in_family_followup_usd == 0.0
    assert plan_rec.external_review_usd == 0.0
    assert plan_rec.total_cost_usd == 0.0
    assert plan_rec.plan_estimated_usd == pytest.approx(2.90)
    assert plan_rec.conflict_sessions == 1
    assert plan_rec.review_sessions == 1

    cells = {c.agent: c for c in lc.summarize_cells(records)}
    opus_cell = cells["claude-code:claude-opus-5.6"]
    assert opus_cell.total_usd == 0.0
    assert opus_cell.plan_estimated_usd == pytest.approx(2.90)
    assert opus_cell.usd_per_resolved is None
    assert opus_cell.usd_per_success is None
    assert opus_cell.cleanup_overhead_ratio == 0.0


def test_outcomes_respect_index_reopens_and_stood_verdicts() -> None:
    loop_runs = [
        _loop_row("p-stood-wontfix", status_after="wontfix", cost_usd=0.10),
        _loop_row("p-reopened-wontfix", status_after="wontfix", cost_usd=0.20),
        _loop_row("p-reopened-resolved", status_after="resolved", cost_usd=0.30, pr_url="https://github.com/o/r/pull/1"),
        _loop_row("p-gave-up", status_after="open", cost_usd=0.40),
    ]
    index = {
        "p-stood-wontfix": {"id": "p-stood-wontfix", "status": "wontfix"},
        "p-reopened-wontfix": {"id": "p-reopened-wontfix", "status": "open"},
        "p-reopened-resolved": {"id": "p-reopened-resolved", "status": "open"},
        "p-gave-up": {"id": "p-gave-up", "status": "open"},
    }
    records = lc.join_lifecycle_records(loop_runs, [], index=index)
    by_id = {r.pack_id: r for r in records}
    assert by_id["p-stood-wontfix"].outcome == "correct_verdict"
    assert by_id["p-reopened-wontfix"].outcome == "nothing"
    assert by_id["p-reopened-resolved"].outcome == "nothing"
    assert by_id["p-gave-up"].outcome == "nothing"

    (cell,) = lc.summarize_cells(records)
    assert cell.n_resolved == 0
    assert cell.n_correct_verdict == 1
    assert cell.n_nothing == 3
    assert cell.resolve_rate == 0.0
    assert cell.success_rate == 0.25
    assert cell.usd_per_resolved is None
    assert cell.usd_per_success == pytest.approx(1.0)


def test_build_lifecycle_report_end_to_end_realistic_december_2026_jsonl(tmp_path: Path) -> None:
    loop_dir = tmp_path / "pack_loop"
    pr_cyc = "https://github.com/smk762/ai-code-auditor/pull/2250"
    pr_dedupe = "https://github.com/smk762/ai-code-auditor/pull/2251"
    pr_arch = "https://github.com/smk762/ai-code-auditor/pull/2252"

    _write_jsonl(
        loop_dir / "2026-12-24.jsonl",
        [
            # Outside `since` window below.
            _loop_row(
                "pack-early",
                started_at="2026-12-24T12:00:00+00:00",
                cost_usd=0.50,
                status_after="resolved",
            ),
        ],
    )
    _write_jsonl(
        loop_dir / "2026-12-25.jsonl",
        [
            _loop_row(
                "pack-cycle-1",
                kind="structure",
                finding_class="module_cycle",
                severity="HIGH",
                agent="fix-loop:gemini-4-neon",
                model="gemini/gemini-4-neon",
                cost_usd=0.45,
                pr_url=pr_cyc,
                status_after="resolved",
                comparison="outside-high",
                started_at="2026-12-25T01:00:00+00:00",
            ),
            _loop_row(
                "pack-dedupe-1",
                kind="extraction",
                finding_class="shared_helper",
                severity="MEDIUM",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                cost_usd=0.30,
                pr_url=pr_dedupe,
                status_after="resolved",
                deal={"pool": "pinned"},
                started_at="2026-12-25T02:00:00+00:00",
            ),
            _loop_row(
                "pack-arch-1",
                kind="architecture",
                finding_class="",
                severity="INFO",
                agent="claude-code:claude-haiku-5.5",
                model="claude-haiku-5-5",
                cost_usd=0.04,
                pr_url=pr_arch,
                status_after="wontfix",
                comparison="low-flash-1",
                started_at="2026-12-25T03:00:00+00:00",
            ),
        ],
    )
    # Include a corrupt JSON line to verify lenient reading skips only that line.
    with (loop_dir / "2026-12-25.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{corrupt-json-line\n")

    _write_jsonl(
        loop_dir / "ci-2026-12-25.jsonl",
        [
            _ci_row(
                url=pr_cyc,
                pack_id="pack-cycle-1",
                state="conflict",
                bot="conflict_resolution_bot",
                agent="fix-loop:gemini-4-neon",
                model="gemini/gemini-4-neon",
                cost_usd=0.15,
                started_at="2026-12-25T04:00:00+00:00",
            ),
            # Same-agent review session on pack-dedupe-1 (in-family, does not count as CI/conflict followup PR).
            _ci_row(
                url=pr_dedupe,
                pack_id="pack-dedupe-1",
                state="review",
                action="review",
                bot="review_bot",
                agent="claude-code:claude-sonnet-5.6",
                model="claude-sonnet-5-6",
                cost_usd=0.10,
                started_at="2026-12-25T05:00:00+00:00",
            ),
        ],
    )
    _write_index(
        tmp_path,
        [
            {"id": "pack-cycle-1", "status": "resolved", "severity": "HIGH", "kind": "structure", "finding_class": "module_cycle"},
            {"id": "pack-dedupe-1", "status": "resolved", "severity": "MEDIUM", "kind": "extraction", "finding_class": "shared_helper"},
            {"id": "pack-arch-1", "status": "wontfix", "severity": "INFO", "kind": "architecture"},
        ],
    )

    rep = lc.build_lifecycle_report(tmp_path, since="2026-12-25", until="2026-12-25")
    # Must be cleanly JSON-serializable.
    encoded = json.dumps(rep)
    assert encoded

    assert rep["records"]["total"] == 3
    assert rep["records"]["resolved"] == 2
    assert rep["records"]["correct_verdict"] == 1
    assert rep["records"]["nothing"] == 0
    assert rep["records"]["with_pr"] == 3
    assert rep["records"]["followup_prs"] == 1  # only pack-cycle-1 needed a conflict fix; pack-dedupe-1 only had review
    assert rep["records"]["initial_usd"] == pytest.approx(0.79)
    assert rep["records"]["followup_usd"] == pytest.approx(0.25)
    assert rep["records"]["total_usd"] == pytest.approx(1.04)
    assert rep["records"]["by_pool"] == {"trial": 1, "standby": 0, "regular_share": 1, "pinned": 1}

    assert set(rep["by_task_severity"]) == {
        "architecture:LOW",
        "module_cycle:HIGH",
        "cortex_dedupe:MEDIUM",
    }
    cyc_rollup = rep["by_task_severity"]["module_cycle:HIGH"]
    assert cyc_rollup["total_usd"] == pytest.approx(0.60)
    assert cyc_rollup["cleanup_overhead_ratio"] == pytest.approx(0.25)
    assert len(cyc_rollup["agents"]) == 1

    dedupe_rollup = rep["by_task_severity"]["cortex_dedupe:MEDIUM"]
    assert dedupe_rollup["followup_rate"] == 0.0  # review-only PR did not need CI/conflict fix
    assert dedupe_rollup["in_family_followup_usd"] == pytest.approx(0.10)
    assert dedupe_rollup["external_review_usd"] == 0.0

    # Empty output directory returns a clean empty report.
    empty = lc.build_lifecycle_report(tmp_path / "missing")
    assert empty["records"]["total"] == 0
    assert empty["cells"] == []
    assert empty["by_task_severity"] == {}


def test_trust_and_autonomy_modules_never_import_lifecycle_cost() -> None:
    """Lifecycle cost is read-only telemetry: autonomy and trust modules must never import it."""
    auditor_dir = Path(lc.__file__).resolve().parent
    for name in ("autonomy.py", "merge_trust.py", "trust_metrics.py"):
        tree = ast.parse((auditor_dir / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "lifecycle_cost" not in alias.name, f"{name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "lifecycle_cost" not in mod, f"{name} imports from {mod}"
                for alias in node.names:
                    assert alias.name != "lifecycle_cost", f"{name} imports lifecycle_cost"


def test_ci_join_prevents_cross_pr_pre_window_and_multi_pack_misattribution() -> None:
    pr1 = "https://github.com/smk762/ai-code-auditor/pull/3001"
    pr2 = "https://github.com/smk762/ai-code-auditor/pull/3002"
    shared_pr = "https://github.com/smk762/ai-code-auditor/pull/3003"
    loop_runs = [
        # Pack already linked to PR #2, started at 05:00.
        _loop_row(
            "pack-reopened",
            pr_url=pr2,
            cost_usd=0.10,
            started_at="2026-12-25T05:00:00+00:00",
        ),
        # Multi-pack PR: pack-a and pack-b share shared_pr.
        _loop_row(
            "pack-a",
            pr_url=shared_pr,
            cost_usd=0.05,
            started_at="2026-12-25T06:00:00+00:00",
        ),
        _loop_row(
            "pack-b",
            pr_url=shared_pr,
            cost_usd=0.06,
            started_at="2026-12-25T06:05:00+00:00",
        ),
    ]
    ci_runs = [
        # Cross-PR CI row for PR #1 naming pack-reopened: must NOT attach to PR #2's record.
        _ci_row(
            url=pr1,
            pack_id="pack-reopened",
            state="red",
            cost_usd=0.40,
            started_at="2026-12-25T06:30:00+00:00",
        ),
        # Pre-window CI row before `since`: must be skipped.
        _ci_row(
            url=pr2,
            pack_id="pack-reopened",
            state="red",
            cost_usd=0.50,
            started_at="2026-12-24T23:00:00+00:00",
        ),
        # Pre-record CI row inside window (04:00) but strictly before pack-reopened started (05:00): must not attach.
        _ci_row(
            url=pr2,
            pack_id="pack-reopened",
            state="conflict",
            cost_usd=0.60,
            started_at="2026-12-25T04:00:00+00:00",
        ),
        # Multi-pack PR CI row explicitly naming pack-a: must attribute to pack-a, not later pack-b.
        _ci_row(
            url=shared_pr,
            pack_id="pack-a",
            state="red",
            cost_usd=0.08,
            started_at="2026-12-25T07:00:00+00:00",
        ),
    ]

    records = lc.join_lifecycle_records(loop_runs, ci_runs, since="2026-12-25")
    by_id = {r.pack_id: r for r in records}

    assert by_id["pack-reopened"].ci_fix_sessions == 0
    assert by_id["pack-reopened"].conflict_sessions == 0
    assert by_id["pack-reopened"].total_cost_usd == pytest.approx(0.10)

    assert by_id["pack-a"].ci_fix_sessions == 1
    assert by_id["pack-a"].ci_fix_cost_usd == pytest.approx(0.08)
    assert by_id["pack-b"].ci_fix_sessions == 0
    assert by_id["pack-b"].ci_fix_cost_usd == 0.0


def test_plan_billed_pr_with_api_external_review_does_not_pollute_priced_unit_economics() -> None:
    pr_plan = "https://github.com/smk762/ai-code-auditor/pull/3100"
    loop_runs = [
        # Plan-billed initial session ($1.80 estimate), then retried on API ($0.10): must stay plan-tainted.
        _loop_row(
            "pack-plan-ext-rev",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="plan",
            cost_usd=1.80,
            pr_url=pr_plan,
            status_after="unverified",
            started_at="2026-12-25T01:00:00+00:00",
        ),
        _loop_row(
            "pack-plan-ext-rev",
            agent="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            billing="api",
            cost_usd=0.10,
            pr_url=pr_plan,
            status_after="resolved",
            started_at="2026-12-25T01:30:00+00:00",
        ),
    ]
    ci_runs = [
        # API-billed external review_bot session ($0.35) on the plan-billed PR.
        _ci_row(
            url=pr_plan,
            pack_id="pack-plan-ext-rev",
            state="review",
            action="review",
            bot="review_bot",
            agent="fix-loop:gemini-4-neon",
            model="gemini/gemini-4-neon",
            billing="api",
            cost_usd=0.35,
            started_at="2026-12-25T02:00:00+00:00",
        ),
    ]

    (rec,) = lc.join_lifecycle_records(loop_runs, ci_runs)
    assert rec.billing == "plan"
    assert rec.plan_estimated_usd == pytest.approx(1.80)
    assert rec.external_review_usd == pytest.approx(0.35)
    assert rec.total_cost_usd == pytest.approx(0.45)

    (cell,) = lc.summarize_cells([rec])
    assert cell.n_resolved == 1
    assert cell.plan_estimated_usd == pytest.approx(1.80)
    assert cell.external_review_usd == pytest.approx(0.35)
    # Must NOT claim $0.45/resolved because the $1.80 initial work was plan-billed.
    assert cell.mean_lifecycle_usd == 0.0
    assert cell.usd_per_resolved is None
    assert cell.usd_per_success is None


def test_preflight_rows_with_cost_or_turns_are_not_skipped(tmp_path: Path) -> None:
    loop_dir = tmp_path / "pack_loop"
    _write_jsonl(
        loop_dir / "2026-12-25.jsonl",
        [
            # True $0 / 0-turn preflight skip must still be excluded.
            _loop_row(
                "pack-preflight-free",
                preflight="already fixed on dev",
                cost_usd=0.0,
                turns=0,
                status_after="open",
            ),
            # Preflight row that recorded real spend must still be counted.
            _loop_row(
                "pack-preflight-cost",
                preflight="preflight model step failed",
                cost_usd=0.12,
                turns=0,
                status_after="open",
            ),
            # Preflight row that ran turns without recorded USD must still be counted.
            _loop_row(
                "pack-preflight-turns",
                preflight="preflight ran turns",
                cost_usd=0.0,
                turns=2,
                status_after="open",
            ),
        ],
    )

    rep = lc.build_lifecycle_report(tmp_path)

    assert rep["records"]["total"] == 2
    assert rep["records"]["initial_usd"] == pytest.approx(0.12)
    assert rep["records"]["total_usd"] == pytest.approx(0.12)


@pytest.mark.parametrize("fallback", [False, True])
def test_a_session_its_provider_turned_away_is_no_failure_of_the_model(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool) -> None:
    """A 402 or a 429 on the first turn: one turn, no token, no cost. The model never saw the pack."""
    http = "session ended on error: HTTPError: "
    paid = http + "402 Client Error: Payment Required for url: https://x/v1"
    busy = http + "429 Client Error: Too Many Requests for url: https://x/v1"
    away = {"is_error": True, "tokens": {}, "status_after": "open"}
    rows = [
        {**_loop_row("pack-ok", turns=8), "tokens": {"in": 10, "out": 5}},
        {**_loop_row("pack-old", cost_usd=0.0, turns=1), **away, "error": paid},  # before the loop kept the answer
        {**_loop_row("pack-credit", cost_usd=0.0, turns=1), **away, "error": paid, "refused": True, "outage": "no_credit"},
        {**_loop_row("pack-busy", cost_usd=0.0, turns=1), **away, "error": busy, "refused": True, "outage": "rate_limited"},
        # these worked: a failure, one of them refused only after it had begun, and one that spent nothing by its own fault
        {**_loop_row("pack-late", cost_usd=0.03, turns=4), **away, "error": busy, "refused": True,
         "outage": "rate_limited", "tokens": {"in": 9, "out": 2}},
        {**_loop_row("pack-silent", cost_usd=0.0, turns=1), **away, "error": "session ended on silent: no tool call"},
    ]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", rows)
    assert {r.pack_id for r in lc.join_lifecycle_records(rows, [])} == {"pack-ok", "pack-late", "pack-silent"}
    if fallback:  # the reader rankings uses when this join fails must agree
        def broken(*a: Any, **k: Any) -> Any:
            raise ValueError("no join")
        monkeypatch.setattr(lc, "join_lifecycle_records", broken)
    (group,) = rankings.compute_rankings(tmp_path)["groups"]
    (model,) = group["ranked_models"]
    assert (model["n_total"], model["n_resolved"]) == (3, 1)


@pytest.mark.parametrize("fallback", [False, True])
def test_a_session_never_answered_is_spend_but_no_attempt(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool) -> None:
    """Its tries are charged at their worst case, though the provider said nothing: a pack session and a CI fix."""
    lost = {"is_error": True, "tokens": {}, "unanswered": True}
    pr = "https://github.com/smk762/demo/pull/1"
    loop = [
        {**_loop_row("pack-a", cost_usd=0.5, turns=1, status_after="open"), **lost},  # then the same model worked it
        _loop_row("pack-a", cost_usd=0.02, started_at="2026-12-25T02:00:00+00:00", pr_url=pr),
        {**_loop_row("pack-b", cost_usd=0.7, turns=1, status_after="open"), **lost},
    ]
    ci = [{**_ci_row(url=pr, pack_id="pack-a", cost_usd=0.3, turns=1, started_at="2026-12-25T03:00:00+00:00"), **lost}]
    _write_jsonl(tmp_path / "pack_loop" / "2026-12-25.jsonl", loop)
    _write_jsonl(tmp_path / "pack_loop" / "ci-2026-12-25.jsonl", ci)

    report = lc.build_lifecycle_report(tmp_path)
    (cell,) = report["cells"]
    for got in (report["records"], cell, report["by_task_severity"]["bug_security:MEDIUM"]):
        assert (got["initial_usd"], got["followup_usd"], got["total_usd"]) == pytest.approx((1.22, 0.3, 1.52))
    assert (cell["n_total"], cell["n_resolved"], cell["n_nothing"], cell["n_followup_prs"]) == (1, 1, 0, 0)
    assert cell["usd_per_resolved"] == cell["mean_lifecycle_usd"] == pytest.approx(0.02)
    assert report["records"]["total"] == sum(report["records"]["by_pool"].values()) == 1

    if fallback:
        def broken(*a: Any, **k: Any) -> Any:
            raise ValueError("no join")
        monkeypatch.setattr(lc, "join_lifecycle_records", broken)
    (group,) = rankings.compute_rankings(tmp_path)["groups"]
    (model,) = group["ranked_models"]
    assert (model["n_total"], model["n_resolved"], model["usd_per_resolved"]) == (1, 1, pytest.approx(0.02))
