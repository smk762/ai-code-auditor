"""Tests for combined pre-escalation tier-up (Option A) and read-only senior counsel + final in-family retry (Option B)."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from auditor import (
    agent_pack,
    awaiting_evidence as ae,
    pack_loop,
    pr_labels,
    pre_escalation,
    task_routing,
    untrusted,
)

SLUG = "acme/demo"
PACK_LOW = "pack-demo-0123456789"
PACK_LOW_2 = "pack-demo-abcdef0123"
BASE_SHA = "b" * 40
HEAD_SHA = "a" * 40


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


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
                        {"agent": "fix-loop:gpt-5.6-luna", "model": "openrouter/openai/gpt-5.6-luna", "share_pct": 80},
                        {"agent": "claude-code:claude-haiku-5.5", "model": "claude-haiku-5-5", "share_pct": 20},
                    ],
                    "standby": [
                        {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7", "weight": 1},
                    ],
                },
                "MEDIUM": {
                    "salt": "bug-med-v1",
                    "standby_pct": 15,
                    "regular_share": [
                        {"agent": "claude-code:claude-sonnet-5.6", "model": "claude-sonnet-5-6", "share_pct": 50},
                        {"agent": "fix-loop:gemini-4-hydrogen", "model": "gemini/gemini-4-hydrogen", "share_pct": 50},
                    ],
                    "standby": [
                        {"agent": "claude-code:claude-sonnet-5.5", "model": "claude-sonnet-5-5", "weight": 1},
                    ],
                },
                "HIGH": {
                    "salt": "bug-high-v1",
                    "standby_pct": 10,
                    "regular_share": [
                        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 65},
                        {"agent": "fix-loop:gemini-4-carbon", "model": "gemini/gemini-4-carbon", "share_pct": 25},
                        {"agent": "fix-loop:gemini-4-neon", "model": "gemini/gemini-4-neon", "share_pct": 10},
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
        },
        "pinned": {
            "chancellor": {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "effort": "high"},
        },
    }


def _seed_pack(out: Path, pack_id: str, *, status: str = "in_progress") -> None:
    """Write a minimal valid pack YAML + INDEX.json so agent_pack.update_pack_status can reset it to open."""
    packs_dir = out / "agent_packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    pack = agent_pack.AgentCodingPack.from_dict(
        {
            "id": pack_id,
            "repo": {"name": "demo"},
            "kind": "nightly",
            "status": status,
            "severity": "LOW",
            "narrative": {"title": "Off-by-one in pagination cursor"},
        },
        fallback_id=pack_id,
    )
    agent_pack.write_pack(pack, out)
    (packs_dir / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": pack_id, "repo": "demo", "kind": "nightly", "status": status, "severity": "LOW"}]}),
        encoding="utf-8",
    )


def _red_view(*, labels: list[str] | None = None, head: str = HEAD_SHA) -> dict[str, Any]:
    return {
        "state": "OPEN",
        "headRefName": "fix/pack-loop-1",
        "headRefOid": head,
        "isDraft": False,
        "body": "Fixes pack",
        "labels": [{"name": lb} for lb in (labels or [])],
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "FAILURE"}],
    }


# ── 1. Frontier classification & prompt construction ─────────────────────────


def test_is_frontier_agent_classifies_high_vs_lower_tiers() -> None:
    cfg = task_routing.parse_routing_config(_routing_cfg())

    # Frontier models (HIGH regular_share + standby)
    for ident in (
        "claude-code:claude-opus-5.6",
        "claude-opus-5-6",
        "claude-code:claude-opus-5.5",
        "claude-opus-5-5",
        "fix-loop:gemini-4-carbon",
        "gemini/gemini-4-carbon",
        "fix-loop:gemini-4-neon",
        "gemini/gemini-4-neon",
    ):
        assert pre_escalation.is_frontier_agent(ident, cfg), ident
        # Also works directly against repo config/routing.yaml
        assert pre_escalation.is_frontier_agent(ident), ident

    # Lower-tier models
    for ident in (
        "fix-loop:gpt-5.6-luna",
        "openrouter/openai/gpt-5.6-luna",
        "claude-code:claude-haiku-5.5",
        "claude-haiku-5-5",
        "fix-loop:gemini-3.5-flash-lite",
        "fix-loop:particle-1",
        "fix-loop:deepseek-v4.1-flash",
        "fix-loop:gemini-3.8-flash",
        "claude-code:claude-sonnet-5.5",
        "claude-code:claude-sonnet-5.6",
        "fix-loop:gemini-4-hydrogen",
        "fix-loop:gemini-helium",
        "fix-loop:grok-4.7",
        "",
    ):
        assert not pre_escalation.is_frontier_agent(ident, cfg), ident
        assert not pre_escalation.is_frontier_agent(ident), ident

    # Static fallback when routing_cfg path is missing
    missing = Path("/nonexistent/routing.yaml")
    assert pre_escalation.is_frontier_agent("claude-opus-5-6", missing)
    assert pre_escalation.is_frontier_agent("gemini/gemini-4-carbon", missing)
    assert not pre_escalation.is_frontier_agent("claude-haiku-5-5", missing)


def test_senior_prompt_fences_untrusted_data_and_caps_lengths() -> None:
    prompt = pre_escalation.build_senior_prompt(
        pr_url=_url(1),
        state="red",
        reason="still red after 3 fix attempts",
        pack_ids=[PACK_LOW],
        diff_excerpt="+" + ("x" * 12_000),
        failure_detail="E " + ("y" * 8_000),
    )
    assert untrusted.NOTE in prompt
    assert "```untrusted-repo-data" in prompt
    assert "retry_in_family" in prompt and "escalate_human" in prompt
    # Capped well under raw 20,000 chars
    assert len(prompt) < 15_000


# ── 2. Option A: Lower-tier PR exhausts MAX_CI_FIXES -> tier-up, no needs-human ─


@pytest.mark.parametrize(
    ("model", "author"),
    [
        ("openrouter/openai/gpt-5.6-luna", "fix-loop:gpt-5.6-luna"),
        ("claude-haiku-5-5", "claude-code:claude-haiku-5.5"),
    ],
)
def test_pack_loop_option_a_closes_lower_tier_pr_escalates_pack_and_skips_needs_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, author: str
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="in_progress")

    pr_entry = {
        "pack_id": PACK_LOW,
        "repo": "demo",
        "checkout": str(tmp_path),
        "branch": "fix/pack-loop-1",
        "model": model,
        "author": author,
        "fixes": pack_loop.MAX_CI_FIXES,
        "state": "red",
        "needs_human": False,
    }
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(1): pr_entry}), encoding="utf-8")

    closed: list[tuple[str, str]] = []
    labelled: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, *_a, **_k: labelled.append(url))

    def fake_close(url: str, _cwd: Path, body: str) -> bool:
        closed.append((url, body))
        return True

    def never_consult(*_a: Any) -> Any:
        raise AssertionError("Option B senior counsel must not run when Option A handles tier-up")

    res = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(),
        fixer=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("should not run fixer on tier_up")),
        close_pr=fake_close,
        senior_llm_fn=never_consult,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )

    assert [r.action for r in res] == ["tier_up"]
    assert labelled == []  # NO needs-human!
    assert len(closed) == 1 and closed[0][0] == _url(1)
    assert "HIGH" in closed[0][1] and PACK_LOW in closed[0][1]

    # prs.json marks PR closed and needs_human False
    saved_prs = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert saved_prs[_url(1)]["state"] == "closed"
    assert saved_prs[_url(1)]["needs_human"] is False

    # pack_escalations.json records min_severity=HIGH and escalated_from
    esc = pre_escalation.get_pack_escalation(out, PACK_LOW)
    assert esc is not None
    assert esc.min_severity == "HIGH"
    assert esc.escalated_from_agent == author
    assert esc.escalated_from_model == model
    assert esc.closed_pr_url == _url(1)

    # Local pack status reset back to open
    reloaded = agent_pack.load_pack(out, PACK_LOW)
    assert reloaded is not None and reloaded["status"] == "open"


# ── 3. Re-routing an escalated LOW pack via task_routing & pack_loop ─────────


def test_escalated_low_pack_routes_strictly_to_high_frontier_models(tmp_path: Path) -> None:
    cfg = task_routing.parse_routing_config(_routing_cfg())
    pre_escalation.record_pack_escalation(
        tmp_path,
        pre_escalation.PackEscalation(
            pack_id=PACK_LOW,
            escalated_from_agent="fix-loop:gpt-5.6-luna",
            escalated_from_model="openrouter/openai/gpt-5.6-luna",
            closed_pr_url=_url(1),
            reason="still red after 3 fix attempts",
            min_severity="HIGH",
        ),
    )

    frontier = {"claude-opus-5-6", "claude-opus-5-5", "gemini/gemini-4-carbon", "gemini/gemini-4-neon"}

    # 1. task_routing.route_pack (alias for route_task) promotes LOW -> HIGH and excludes escalated_from
    tr = task_routing.route_pack(
        cfg,
        item_id=PACK_LOW,
        task_type="bug_security",
        tier="LOW",
        raw_severity="LOW",
        public_repo=True,
        allow_outside_models=True,
        output_dir=tmp_path,
        today=date(2026, 12, 26),
    )
    assert tr.tier == "HIGH"
    assert tr.model in frontier
    assert tr.deal["escalated_from_agent"] == "fix-loop:gpt-5.6-luna"
    assert tr.deal["escalated_min_severity"] == "HIGH"

    # 2. pack_loop.route_with_task_policy promotes LOW -> HIGH frontier
    pick = pack_loop.Pick(
        id=PACK_LOW,
        repo="demo",
        severity="LOW",
        score=0.5,
        status="open",
        checkout="/x/demo",
        title="Off-by-one in pagination cursor",
        kind="nightly",
        finding_class="null_deref",
    )
    r = pack_loop.route_with_task_policy(
        pick,
        routing_cfg=cfg,
        output_dir=tmp_path,
        public_repo=True,
        allow_outside_models=True,
        today=date(2026, 12, 26),
    )
    assert r.deal["tier"] == "HIGH"
    assert r.model in frontier

    # 3. Legacy pack_loop.route with output_dir promotes LOW -> HIGH (never Haiku)
    r_legacy = pack_loop.route(pick, output_dir=tmp_path)
    assert r_legacy.deal["tier"] == "HIGH"
    assert r_legacy.model != pack_loop.HAIKU


# ── 4. Option B: Frontier / already-escalated / sensitive PRs skip Option A ──


@pytest.mark.parametrize("case", ["frontier", "already_escalated", "touches_harness"])
def test_option_a_skipped_for_frontier_already_escalated_and_sensitive_prs_then_option_b_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    if case == "already_escalated":
        pre_escalation.record_pack_escalation(
            out,
            pre_escalation.PackEscalation(
                pack_id=PACK_LOW,
                escalated_from_agent="fix-loop:gpt-5.6-luna",
                escalated_from_model="openrouter/openai/gpt-5.6-luna",
                closed_pr_url=_url(99),
                reason="first escalation",
            ),
        )

    is_frontier = case == "frontier"
    model = "claude-opus-5-6" if is_frontier else "claude-haiku-5-5"
    author = "claude-code:claude-opus-5.6" if is_frontier else "claude-code:claude-haiku-5.5"
    labels = [pr_labels.TOUCHES_HARNESS] if case == "touches_harness" else []

    pr_entry = {
        "pack_id": PACK_LOW,
        "repo": "demo",
        "checkout": str(tmp_path),
        "branch": "fix/pack-loop-2",
        "model": model,
        "author": author,
        "fixes": pack_loop.MAX_CI_FIXES,
        "state": "red",
        "needs_human": False,
    }
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(2): pr_entry}), encoding="utf-8")

    closed: list[str] = []
    comments: list[str] = []
    labelled: list[tuple[str, str]] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why, **_k: labelled.append((url, why)))

    consult_calls: list[str] = []

    def senior_retry(senior_model: str, prompt: str) -> tuple[str, float]:
        consult_calls.append(senior_model)
        return (
            json.dumps({
                "verdict": "retry_in_family",
                "diagnosis": "Test fixture misses UTC timezone offset on mock timestamp.",
                "fix_hint": "Pass tzinfo=UTC in tests/test_paging.py line 42.",
            }),
            0.04,
        )

    fixer_calls: list[tuple[str, str, int]] = []

    def fake_fixer(r: pack_loop.CiResult, p: dict[str, Any], _v: dict[str, Any], *, model: str, **_kw: Any) -> pack_loop.CiResult:
        fixer_calls.append((r.url, model, int(p["fixes"])))
        r.action = "fix"
        r.result_line = "RESULT: pushed applied senior hint"
        return r

    # Pass 1: Option A is skipped (never closes PR), Option B grants +1 in-family bonus retry immediately!
    res1 = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(labels=labels),
        fixer=fake_fixer,
        close_pr=lambda u, _co, _b: closed.append(u) or True,
        post_comment=lambda _u, _co, body: comments.append(body) or True,
        senior_llm_fn=senior_retry,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )

    assert closed == []  # Option A never closed frontier, already-escalated, or sensitive PR
    assert labelled == []  # needs-human withheld!
    assert consult_calls == ["claude-opus-5-6"]
    assert len(comments) == 1 and pre_escalation.SENIOR_COUNSEL_MARKER in comments[0]
    assert "Test fixture misses UTC timezone offset" in comments[0]
    assert fixer_calls == [(_url(2), model, pack_loop.MAX_CI_FIXES + 1)]
    assert [r.action for r in res1] == ["fix"]

    # Pass 2: Bonus retry STILL failed (fixes == MAX_CI_FIXES + 1) -> escalates to needs-human WITHOUT a 2nd consult!
    res2 = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(labels=labels),
        fixer=fake_fixer,
        close_pr=lambda u, _co, _b: closed.append(u) or True,
        post_comment=lambda _u, _co, body: comments.append(body) or True,
        senior_llm_fn=senior_retry,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )

    assert consult_calls == ["claude-opus-5-6"]  # strictly capped at 1 consult per PR!
    assert [r.action for r in res2] == ["needs_human"]
    assert len(labelled) == 1 and labelled[0][0] == _url(2)
    assert "Test fixture misses UTC timezone offset" in labelled[0][1]
    saved_prs = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert saved_prs[_url(2)]["needs_human"] is True


def test_option_b_escalate_human_and_llm_unavailable_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)

    prs = {
        _url(10): {
            "pack_id": PACK_LOW,
            "repo": "demo",
            "checkout": str(tmp_path),
            "branch": "fix/pack-loop-10",
            "model": "claude-opus-5-6",
            "author": "claude-code:claude-opus-5.6",
            "fixes": pack_loop.MAX_CI_FIXES,
            "state": "red",
            "needs_human": False,
        },
        _url(11): {
            "pack_id": PACK_LOW_2,
            "repo": "demo",
            "checkout": str(tmp_path),
            "branch": "fix/pack-loop-11",
            "model": "claude-opus-5-6",
            "author": "claude-code:claude-opus-5.6",
            "fixes": pack_loop.MAX_CI_FIXES,
            "state": "red",
            "needs_human": False,
        },
    }
    (out / "pack_loop" / "prs.json").write_text(json.dumps(prs), encoding="utf-8")

    labelled: dict[str, str] = {}
    monkeypatch.setattr(pack_loop, "needs_human", lambda url, _cwd, why, **_k: labelled.setdefault(url, why))

    # PR #10: senior says escalate_human -> immediate needs-human with diagnosis attached.
    res10 = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(),
        urls=[_url(10)],
        senior_llm_fn=lambda _m, _p: {
            "verdict": "escalate_human",
            "diagnosis": "Requires rotating an expired GitHub App secret in org settings.",
            "fix_hint": "",
        },
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )
    assert [r.action for r in res10] == ["needs_human"]
    assert "Requires rotating an expired GitHub App secret" in labelled[_url(10)]

    # PR #11: senior LLM raises -> graceful degradation directly to needs-human without crashing.
    def failing_llm(_m: str, _p: str) -> Any:
        raise RuntimeError("anthropic 503 overloaded")

    res11 = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(),
        urls=[_url(11)],
        senior_llm_fn=failing_llm,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )
    assert [r.action for r in res11] == ["needs_human"]
    assert "still red after 3 fix attempts" in labelled[_url(11)]


# ── 5. awaiting_evidence.process integration (Option A & Option B) ───────────


class _ClosableHub:
    def __init__(self, prs: list[dict[str, Any]], *, diff: str = "diff --git a/x.py b/x.py\n+x = 1\n") -> None:
        self.prs = prs
        self.diff = diff
        self.comments: list[tuple[int, str]] = []
        self.label_calls: list[tuple[int, list[str], list[str]]] = []
        self.ready: list[str] = []
        self.closed: list[tuple[str, int]] = []

    def open_prs(self, owner: str, label: str, *, query: str = "") -> list[dict[str, Any]]:
        return [p for p in self.prs if label in p.get("labels", ())]

    def compare(self, slug: str, base: str, head: str) -> tuple[str, str]:
        return BASE_SHA, self.diff

    def comment(self, slug: str, number: int, body: str) -> None:
        self.comments.append((number, body))

    def labels(self, slug: str, number: int, *, add: list[str], remove: list[str]) -> None:
        self.label_calls.append((number, add, remove))

    def mark_ready(self, node_id: str) -> None:
        self.ready.append(node_id)

    def close_pr(self, slug: str, number: int) -> None:
        self.closed.append((slug, number))


def _ae_pr(
    number: int,
    *,
    author: str,
    pack_id: str = PACK_LOW,
    labels: tuple[str, ...] = (ae.LABEL,),
) -> dict[str, Any]:
    return {
        "url": _url(number),
        "number": number,
        "node_id": f"PR_{number}",
        "draft": True,
        "body": "Draft: evidence",
        "head": HEAD_SHA,
        "base_branch": "dev",
        "repo": "demo",
        "slug": SLUG,
        "labels": list(labels),
        "messages": [f"Fix finding\n\nPack: {pack_id}\nAgent: {author}\n"],
    }


@pytest.mark.parametrize("failure_mode", ["failed", "no_patch"])
def test_awaiting_evidence_option_a_lower_tier_closes_and_escalates(
    tmp_path: Path, failure_mode: str
) -> None:
    _seed_pack(tmp_path, PACK_LOW, status="in_progress")
    pr = _ae_pr(20, author="fix-loop:gpt-5.6-luna")
    hub = _ClosableHub([pr], diff="" if failure_mode == "no_patch" else "diff --git a/x.py b/x.py\n+x = 1\n")

    def post(_body: dict[str, Any]) -> dict[str, Any]:
        return {"passed": False, "patch_applied": True, "failure_summary": ["FAILED tests/test_x.py::test_a"]}

    out = ae.process(
        pr,
        hub,
        post,
        {},
        output_dir=tmp_path,
        routing_cfg=_routing_cfg(),
    )

    assert out.result == "tier_up"
    assert hub.closed == [(SLUG, 20)]
    assert hub.label_calls == []  # NO needs-human, NO sweeper-unblock-failed!
    assert len(hub.comments) == 1 and "HIGH" in hub.comments[0][1]
    esc = pre_escalation.get_pack_escalation(tmp_path, PACK_LOW)
    assert esc is not None and esc.min_severity == "HIGH"
    reloaded = agent_pack.load_pack(tmp_path, PACK_LOW)
    assert reloaded is not None and reloaded["status"] == "open"


def test_awaiting_evidence_option_b_frontier_retry_in_family_and_escalate_human(tmp_path: Path) -> None:
    failed_resp = {"passed": False, "patch_applied": True, "failure_summary": ["AssertionError: expected 2 got 1"]}

    # 1. Frontier PR with verdict == retry_in_family -> adds test-failing, omits needs-human & sweeper-unblock-failed
    pr1 = _ae_pr(21, author="claude-code:claude-opus-5.6", pack_id=PACK_LOW)
    hub1 = _ClosableHub([pr1])
    o1 = ae.process(
        pr1,
        hub1,
        lambda _b: failed_resp,
        {},
        output_dir=tmp_path,
        routing_cfg=_routing_cfg(),
        senior_llm_fn=lambda _m, _p: {
            "verdict": "retry_in_family",
            "diagnosis": "Boundary check uses < instead of <= in cursor slice.",
            "fix_hint": "Change `idx < limit` to `idx <= limit` in pkg/paging.py.",
        },
    )
    assert o1.result == "retry_in_family"
    assert hub1.closed == []
    assert hub1.label_calls == [(21, [pr_labels.TEST_FAILING], [])]
    assert len(hub1.comments) == 1 and pre_escalation.SENIOR_COUNSEL_MARKER in hub1.comments[0][1]
    assert "Boundary check uses < instead of <=" in hub1.comments[0][1]

    # 2. Frontier PR with verdict == escalate_human -> applies needs-human + test-failing + sweeper-unblock-failed
    pr2 = _ae_pr(22, author="claude-code:claude-opus-5.6", pack_id=PACK_LOW_2)
    hub2 = _ClosableHub([pr2])
    o2 = ae.process(
        pr2,
        hub2,
        lambda _b: failed_resp,
        {},
        output_dir=tmp_path,
        routing_cfg=_routing_cfg(),
        senior_llm_fn=lambda _m, _p: {
            "verdict": "escalate_human",
            "diagnosis": "Schema migration conflicts with production column constraint.",
            "fix_hint": "",
        },
    )
    assert o2.result == "failed"
    assert hub2.closed == []
    assert hub2.label_calls == [(22, [ae.NEEDS_HUMAN, pr_labels.TEST_FAILING, ae.SWEEP_FAILED], [])]
    assert len(hub2.comments) == 1
    assert "Schema migration conflicts with production column constraint." in hub2.comments[0][1]
