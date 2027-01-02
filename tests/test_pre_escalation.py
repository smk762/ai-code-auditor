"""Tests for combined pre-escalation tier-up (Option A) and read-only senior counsel + final in-family retry (Option B)."""
from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import (
    agent_pack,
    awaiting_evidence as ae,
    fix_loop,
    pack_loop,
    pr_labels,
    pr_scanner,
    pre_escalation,
    standing_agents,
    task_routing,
    unblock,
    untrusted,
)

SLUG = "acme/demo"
PACK_LOW = "pack-demo-0123456789"
PACK_LOW_2 = "pack-demo-abcdef0123"
BASE_SHA = "b" * 40
HEAD_SHA = "a" * 40


@pytest.fixture(autouse=True)
def _demo_is_mirrored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``demo`` mirror is of ``SLUG``, as config/repo_mirrors.yaml would say."""
    monkeypatch.setattr("auditor.merge_poll.list_poll_targets", lambda *_a: [("demo", SLUG)])


def _url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


def _pack_failed_attempts(out: Path, pack_id: str) -> int:
    """The failed validate_patch attempts the pack on disk records, so select() is gated by the seeded attempts."""
    data = agent_pack.load_pack(out, pack_id) or {}
    gone = (data.get("verification") or {}).get("attempts") or []
    return sum(1 for a in gone if isinstance(a, dict) and a.get("outcome") != "resolved")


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


def _red_view(*, labels: list[str] | None = None, head: str = HEAD_SHA, state: str = "OPEN") -> dict[str, Any]:
    return {
        "state": state,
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
    for ident in ("claude-code:claude-opus-5.6", "claude-opus-5-5", "gemini/gemini-4-carbon", "claude-fable-5-2"):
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


def test_a_model_on_trial_at_high_is_not_frontier() -> None:
    """Holding a small HIGH share beside its MEDIUM one must not stop a pack it fails from going one tier up."""
    raw = _routing_cfg()
    grok = {"agent": "fix-loop:grok-4.7", "model": "xai/grok-4.7"}
    cells = raw["tasks"]["bug_security"]
    cells["HIGH"]["regular_share"] = [
        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 90}, {**grok, "share_pct": 10}]
    cells["MEDIUM"]["regular_share"] = [
        {"agent": "claude-code:claude-opus-5.6", "model": "claude-opus-5-6", "share_pct": 90}, {**grok, "share_pct": 10}]
    for cfg in (raw, task_routing.parse_routing_config(raw)):
        assert not pre_escalation.is_frontier_agent("fix-loop:grok-4.7", cfg)
    cells["HIGH"]["regular_share"][0]["share_pct"], cells["HIGH"]["regular_share"][1]["share_pct"] = 89, 11
    cells["MEDIUM"]["regular_share"][0]["share_pct"] = 88
    for cfg in (raw, task_routing.parse_routing_config(raw)):
        assert pre_escalation.is_frontier_agent("fix-loop:grok-4.7", cfg)
        assert pre_escalation.is_frontier_agent("claude-opus-5-6", cfg)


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
        view=lambda _u: _red_view(state="CLOSED" if closed else "OPEN"),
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
        self.state = "open"

    def open_prs(self, owner: str, label: str, *, query: str = "") -> list[dict[str, Any]]:
        return [p for p in self.prs if label in p.get("labels", ())]

    def compare(self, slug: str, base: str, head: str) -> tuple[str, str]:
        return BASE_SHA, self.diff

    def comment(self, slug: str, number: int, body: str) -> None:
        self.comments.append((number, body))

    def labels(self, slug: str, number: int, *, add: list[str], remove: list[str]) -> None:
        self.label_calls.append((number, add, remove))

    def drop_label(self, slug: str, number: int, name: str) -> bool:
        return False

    def mark_ready(self, node_id: str) -> None:
        self.ready.append(node_id)

    def close_pr(self, slug: str, number: int) -> None:
        self.closed.append((slug, number))
        if self.state == "open":  # GitHub accepts the call on a merged PR and changes nothing
            self.state = "closed"

    def pr_state(self, slug: str, number: int) -> str:
        return self.state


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
        if failure_mode == "no_patch":
            return {"passed": False, "patch_applied": False, "failure_summary": []}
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


# ── 6. B1: awaiting_evidence retry_in_family -> green-CI Draft: evidence PR picked up ─


def test_b1_test_failing_green_ci_draft_evidence_pr_selected_by_unblock_pack_loop_and_red_ci_bot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    pr_url = _url(31)

    # 1. awaiting_evidence grants retry_in_family on a frontier Draft: evidence PR -> applies test-failing, NO needs-human.
    ae_pr = _ae_pr(31, author="claude-code:claude-opus-5.6", pack_id=PACK_LOW)
    hub = _ClosableHub([ae_pr])
    outcome = ae.process(
        ae_pr,
        hub,
        lambda _b: {"passed": False, "patch_applied": True, "failure_summary": ["FAILED tests/test_cursor.py::test_edge"]},
        {},
        output_dir=out,
        routing_cfg=_routing_cfg(),
        senior_llm_fn=lambda _m, _p: {
            "verdict": "retry_in_family",
            "diagnosis": "Cursor test misses empty-page boundary.",
            "fix_hint": "Assert cursor is None when items is empty.",
        },
    )
    assert outcome.result == "retry_in_family"
    assert "FAILED tests/test_cursor.py::test_edge" in outcome.detail
    assert "senior counsel granted 1 in-family retry" in outcome.detail
    assert hub.label_calls == [(31, [pr_labels.TEST_FAILING], [])]

    # Record awaiting_evidence.json outcome and prs.json entry as the real pipeline does.
    (out / "awaiting_evidence.json").write_text(
        json.dumps({"outcomes": [{"url": pr_url, "result": "retry_in_family", "detail": "FAILED tests/test_cursor.py::test_edge"}]}),
        encoding="utf-8",
    )
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            pr_url: {
                "pack_id": PACK_LOW,
                "repo": "demo",
                "checkout": str(tmp_path),
                "branch": "fix/pack-loop-31",
                "model": "claude-opus-5-6",
                "author": "claude-code:claude-opus-5.6",
                "fixes": 0,
                "state": "draft",
                "needs_human": False,
            }
        }),
        encoding="utf-8",
    )

    # All GitHub CI checks are GREEN, PR is Draft: evidence, carrying needs-evidence + test-failing (NO needs-human).
    green_draft_view: dict[str, Any] = {
        "state": "OPEN",
        "headRefName": "fix/pack-loop-31",
        "headRefOid": HEAD_SHA,
        "isDraft": True,
        "body": "Draft: evidence",
        "labels": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_FAILING}],
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }

    # 2. Both unblock.state_of and pack_loop.pr_state classify it as "red" (NOT "draft" or "green").
    assert unblock.state_of(green_draft_view) == "red"
    assert pack_loop.pr_state(out, pr_url, green_draft_view) == "red"

    # Non-evidence draft (e.g., Draft: sensitive) or needs-human stays excluded (not "red").
    sensitive_draft = {**green_draft_view, "body": "Draft: sensitive"}
    assert unblock.state_of(sensitive_draft) == "draft"
    assert pack_loop.pr_state(out, pr_url, sensitive_draft) == "green"
    human_view = {**green_draft_view, "labels": [*green_draft_view["labels"], {"name": pr_labels.NEEDS_HUMAN}]}
    assert unblock.state_of(human_view) == "needs_human"
    assert pack_loop.pr_state(out, pr_url, human_view) == "green"

    # 3. red_ci_bot (pr_scanner.scan) selects this PR and invokes ci_pass with it!
    dispatched_urls: list[str] = []

    def fake_ci(_out: Path, **kw: Any) -> list[pack_loop.CiResult]:
        dispatched_urls.extend(kw.get("urls") or [])
        return [pack_loop.CiResult(url=u, pack_id=PACK_LOW, repo="demo", state="red", action="fix") for u in (kw.get("urls") or [])]

    monkeypatch.setattr(pr_scanner, "write_status", lambda *_a, **_k: None)
    monkeypatch.setattr(pr_scanner, "record_pass", lambda *_a, **_k: None)
    bot = pr_scanner.Bot(name="red_ci_bot", state="red", enabled=True, retry=timedelta(0), max_sessions=2)
    rep = pr_scanner.scan(
        out,
        bot,
        now=standing_agents.get(bot.agent_id).started,  # it stops when its term ends: a day inside it, not today
        binary="claude",
        day_usd=10.0,
        per_session_usd=3.0,
        view=lambda _u: green_draft_view,
        ci=fake_ci,
        spent=lambda _now: 0.0,
        month=lambda: 50.0,
        preflight=lambda _b: "",
    )
    assert rep.todo == [pr_url]
    assert dispatched_urls == [pr_url]


# ── 7. B2: Escalation honored by default routing, select(), and prs.json ─────


def test_b2_select_honors_pack_escalation_severity_and_pre_escalation_failed_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # comparisons routing, so the MAX_FAILED_ATTEMPTS cap (not one try per model) is what drops the pack below
    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, "comparisons")
    monkeypatch.delenv(pack_loop.USE_TASK_ROUTING_ENV, raising=False)
    out = tmp_path / "out"
    repo_dir = tmp_path / "demo"
    repo_dir.mkdir(parents=True)
    (repo_dir / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    # Seed a LOW pack with 3 pre-escalation failed validate_patch attempts by the lower-tier agent.
    pre_escalation_failed_attempts = 3
    packs_dir = out / "agent_packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    pack = agent_pack.AgentCodingPack.from_dict(
        {
            "id": PACK_LOW,
            "repo": {"name": "demo"},
            "kind": "nightly",
            "status": "open",
            "severity": "LOW",
            "narrative": {"title": "Off-by-one in pagination cursor"},
            "verification": {
                "attempts": [
                    {"outcome": "failed", "agent": "fix-loop:gpt-5.6-luna", "at": f"2026-12-25T1{i}:00:00Z"}
                    for i in range(pre_escalation_failed_attempts)
                ]
            },
        },
        fallback_id=PACK_LOW,
    )
    agent_pack.write_pack(pack, out)
    (packs_dir / "INDEX.json").write_text(
        json.dumps({"packs": [{"id": PACK_LOW, "repo": "demo", "kind": "nightly", "status": "open", "severity": "LOW"}]}),
        encoding="utf-8",
    )

    # The counter reads the failures seeded above, so LOW is the only gate before escalation.
    picks_before, skipped_before = pack_loop.select(
        out,
        severities=["LOW"],
        checkout_map={"demo": repo_dir},
        failed_attempts=_pack_failed_attempts,
    )
    assert picks_before == []
    assert any(s["id"] == PACK_LOW and "failed validate_patch" in s["why"] for s in skipped_before)

    # After Option A tier-up escalation recorded at 2026-12-26T00:00:00Z:
    pre_escalation.record_pack_escalation(
        out,
        pre_escalation.PackEscalation(
            pack_id=PACK_LOW,
            escalated_from_agent="fix-loop:gpt-5.6-luna",
            escalated_from_model="openrouter/openai/gpt-5.6-luna",
            closed_pr_url=_url(40),
            reason="still red after 3 fix attempts",
            min_severity="HIGH",
            escalated_at="2026-12-26T00:00:00Z",
        ),
    )

    picks_after, skipped_after = pack_loop.select(
        out,
        severities=["HIGH"],
        checkout_map={"demo": repo_dir},
        failed_attempts=_pack_failed_attempts,
    )
    assert len(picks_after) == 1
    assert picks_after[0].id == PACK_LOW
    assert picks_after[0].severity == "HIGH"
    assert skipped_after == []

    # Once post-escalation frontier attempts ALSO reach MAX_FAILED_ATTEMPTS, select() drops the pack again: the drop
    # comes from attempts counted out of the pack after the escalation, not from a stub.
    pack_post = agent_pack.AgentCodingPack.from_dict(
        {
            "id": PACK_LOW,
            "repo": {"name": "demo"},
            "kind": "nightly",
            "status": "open",
            "severity": "LOW",
            "narrative": {"title": "Off-by-one in pagination cursor"},
            "verification": {
                "attempts": [
                    # the fix loop's own failures before the escalation: never counted as post-escalation ones
                    {"outcome": "failed", "agent": "fix-loop:gpt-5.6-luna", "at": f"2026-12-25T0{i}:00:00Z"}
                    for i in range(1, pack_loop.MAX_FAILED_ATTEMPTS + 1)
                ]
                + [
                    {"outcome": "failed", "agent": "claude-code:claude-opus-5.6", "at": f"2026-12-26T0{i}:00:00Z"}
                    for i in range(1, pack_loop.MAX_FAILED_ATTEMPTS + 1)
                ]
            },
        },
        fallback_id=PACK_LOW,
    )
    agent_pack.write_pack(pack_post, out)
    esc = pre_escalation.get_pack_escalation(out, PACK_LOW)
    assert esc is not None
    attempts = pack_post.to_dict()["verification"]["attempts"]
    stopped = sum(1 for a in attempts if a["at"] > esc.escalated_at)  # only the ones after the escalation
    assert stopped == pack_loop.MAX_FAILED_ATTEMPTS  # the cap the drop below is said to come from
    assert len(attempts) == 2 * pack_loop.MAX_FAILED_ATTEMPTS  # the fix loop's pre-escalation ones don't count
    picks_exhausted, skipped_exhausted = pack_loop.select(
        out,
        severities=["HIGH"],
        checkout_map={"demo": repo_dir},
        failed_attempts=_pack_failed_attempts,
    )
    assert picks_exhausted == []
    assert any(s["id"] == PACK_LOW and f"{len(attempts)} failed validate_patch" in s["why"] for s in skipped_exhausted)


def test_b2_awaiting_evidence_option_a_marks_prs_json_closed_and_exclusive_first_threads_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="in_progress")
    pr_url = _url(41)
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            pr_url: {
                "pack_id": PACK_LOW,
                "repo": "demo",
                "checkout": str(tmp_path),
                "branch": "fix/pack-loop-41",
                "model": "openrouter/openai/gpt-5.6-luna",
                "author": "fix-loop:gpt-5.6-luna",
                "fixes": 0,
                "state": "draft",
                "needs_human": False,
            }
        }),
        encoding="utf-8",
    )

    pr = _ae_pr(41, author="fix-loop:gpt-5.6-luna", pack_id=PACK_LOW)
    hub = _ClosableHub([pr])
    res = ae.process(
        pr,
        hub,
        lambda _b: {"passed": False, "patch_applied": True, "failure_summary": ["FAILED test"]},
        {},
        output_dir=out,
        routing_cfg=_routing_cfg(),
    )
    assert res.result == "tier_up"
    saved_prs = json.loads((out / "pack_loop" / "prs.json").read_text(encoding="utf-8"))
    assert saved_prs[pr_url]["state"] == "closed"

    # Verify exclusive_first passes output_dir into route() for escalated packs even under default comparisons routing.
    seen_output_dirs: list[Any] = []
    real_route = pack_loop.route

    def spy_route(pick: pack_loop.Pick, **kw: Any) -> pack_loop.Route:
        seen_output_dirs.append((pick.id, kw.get("output_dir")))
        return real_route(pick, **kw)

    monkeypatch.setattr(pack_loop, "route", spy_route)
    pick = pack_loop.Pick(
        id=PACK_LOW,
        repo="demo",
        severity="LOW",
        score=0.5,
        status="open",
        checkout=str(tmp_path),
        title="Escalated pack",
        kind="nightly",
    )
    pack_loop.exclusive_first([pick], output_dir=out)
    assert (PACK_LOW, out) in seen_output_dirs


# ── 8. B3: Real failure details to senior counsel & fenced counsel in fix_pr ─


def test_b3_ci_pass_sends_real_failure_detail_to_senior_and_fix_pr_injects_counsel_for_claude_and_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    pr_url = _url(50)

    (out / "awaiting_evidence.json").write_text(
        json.dumps({"outcomes": [{"url": pr_url, "result": "failed", "detail": "AssertionError: expected page_size=20 got 19"}]}),
        encoding="utf-8",
    )
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            pr_url: {
                "pack_id": PACK_LOW,
                "repo": "demo",
                "checkout": str(tmp_path),
                "branch": "fix/pack-loop-50",
                "model": "claude-opus-5-6",
                "author": "claude-code:claude-opus-5.6",
                "fixes": pack_loop.MAX_CI_FIXES,
                "state": "red",
                "needs_human": False,
            }
        }),
        encoding="utf-8",
    )

    captured_prompts: list[str] = []

    def capture_senior(_model: str, prompt: str) -> dict[str, str]:
        captured_prompts.append(prompt)
        return {
            "verdict": "retry_in_family",
            "diagnosis": "Off-by-one slice in paginate() leaks secret sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
            "fix_hint": "Use slice[:limit] instead of slice[:limit - 1].",
        }

    green_test_failing_view = {
        "state": "OPEN",
        "headRefName": "fix/pack-loop-50",
        "headRefOid": HEAD_SHA,
        "isDraft": True,
        "body": "Draft: evidence",
        "labels": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_FAILING}],
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }

    pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: green_test_failing_view,
        fixer=lambda r, *_a, **_k: r,
        post_comment=lambda *_a: True,
        senior_llm_fn=capture_senior,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )
    assert len(captured_prompts) == 1
    assert "AssertionError: expected page_size=20 got 19" in captured_prompts[0]

    # Now exercise pack_loop.fix_pr for BOTH Claude (not outside) and outside (fix_loop.run_ci_fix).
    monkeypatch.setattr(pack_loop, "branch_worktree", lambda *_a, **_k: tmp_path)
    claude_prompts: list[str] = []
    outside_details: list[str] = []

    def fake_claude_run(binary: str, prompt: str, cwd: Path, **kw: Any) -> dict[str, Any]:
        claude_prompts.append(prompt)
        return {"result": "RESULT: pushed fixed", "total_cost_usd": 0.1}

    def fake_outside_ci(**kw: Any) -> dict[str, Any]:
        outside_details.append(str(kw.get("detail") or ""))
        return {"result": "RESULT: pushed fixed", "total_cost_usd": 0.1}

    monkeypatch.setattr(pack_loop, "run_session", fake_claude_run)
    monkeypatch.setattr(fix_loop, "run_ci_fix", fake_outside_ci)

    base_entry = {
        "pack_id": PACK_LOW,
        "repo": "demo",
        "checkout": str(tmp_path),
        "branch": "fix/pack-loop-50",
        "fixes": 1,
    }
    r_claude = pack_loop.CiResult(url=pr_url, pack_id=PACK_LOW, repo="demo", state="red")
    pack_loop.fix_pr(
        r_claude,
        base_entry,
        green_test_failing_view,
        binary="claude",
        budget_usd=2.0,
        model="claude-opus-5-6",
        max_fixes=3,
        output_dir=out,
    )
    assert len(claude_prompts) == 1
    assert "AssertionError: expected page_size=20 got 19" in claude_prompts[0]
    assert "Use slice[:limit] instead of slice[:limit - 1]." in claude_prompts[0]
    assert "```untrusted-repo-data" in claude_prompts[0]
    assert "sk-ant-api03-" not in claude_prompts[0]

    r_outside = pack_loop.CiResult(url=pr_url, pack_id=PACK_LOW, repo="demo", state="red")
    pack_loop.fix_pr(
        r_outside,
        base_entry,
        green_test_failing_view,
        binary="claude",
        budget_usd=2.0,
        model="gemini/gemini-4-carbon",
        max_fixes=3,
        output_dir=out,
    )
    assert len(outside_details) == 1
    assert "AssertionError: expected page_size=20 got 19" in outside_details[0]
    assert "Use slice[:limit] instead of slice[:limit - 1]." in outside_details[0]
    assert "sk-ant-api03-" not in outside_details[0]


# ── 9. B4: Secret redaction in senior consult store & awaiting_evidence comments ─


def test_b4_senior_diagnosis_and_fix_hint_are_redacted_in_store_and_comments(tmp_path: Path) -> None:
    secret_token = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyzABCD"
    pr = _ae_pr(60, author="claude-code:claude-opus-5.6", pack_id=PACK_LOW)
    hub = _ClosableHub([pr])

    res = ae.process(
        pr,
        hub,
        lambda _b: {"passed": False, "patch_applied": True, "failure_summary": ["Auth test failed"]},
        {},
        output_dir=tmp_path,
        routing_cfg=_routing_cfg(),
        senior_llm_fn=lambda _m, _p: {
            "verdict": "escalate_human",
            "diagnosis": f"Token {secret_token} is expired.",
            "fix_hint": f"Rotate {secret_token}.",
        },
    )
    assert res.result == "failed"
    assert len(hub.comments) == 1
    assert secret_token not in hub.comments[0][1]
    assert "<secret:" in hub.comments[0][1]

    saved_consult = pre_escalation.get_consult(tmp_path, _url(60))
    assert saved_consult is not None
    assert secret_token not in saved_consult.diagnosis
    assert secret_token not in saved_consult.fix_hint
    raw_file = (tmp_path / pre_escalation.ESCALATION_FILE).read_text(encoding="utf-8")
    assert secret_token not in raw_file


# ── 10. B5: Human-opened PR with follow-up agent commit is NEVER closed by Option A ─


def test_b5_human_opened_pr_with_followup_agent_commit_is_never_closed_by_option_a(tmp_path: Path) -> None:
    _seed_pack(tmp_path, PACK_LOW, status="in_progress")
    human_pr = {
        "url": _url(70),
        "number": 70,
        "node_id": "PR_70",
        "draft": True,
        "body": "Draft: evidence",
        "head": HEAD_SHA,
        "base_branch": "dev",
        "repo": "demo",
        "slug": SLUG,
        "labels": [ae.LABEL],
        "messages": [
            # Opening commit by a human (no Agent: or Co-Authored-By: hosted-agent trailer).
            f"Human initial fix for cursor\n\nPack: {PACK_LOW}\n",
            # Follow-up commit co-authored by a lower-tier agent.
            "Add quick lint tweak\n\nCo-Authored-By: Claude Haiku 5.5 <noreply@anthropic.com>\n",
        ],
    }
    hub = _ClosableHub([human_pr])
    res = ae.process(
        human_pr,
        hub,
        lambda _b: {"passed": False, "patch_applied": True, "failure_summary": ["FAILED tests/test_cursor.py::test_x"]},
        {},
        output_dir=tmp_path,
        routing_cfg=_routing_cfg(),
        senior_llm_fn=lambda _m, _p: {
            "verdict": "escalate_human",
            "diagnosis": "Needs human design input.",
            "fix_hint": "",
        },
    )
    assert res.result == "failed"
    assert hub.closed == []  # NEVER closed by Option A!
    assert pre_escalation.get_pack_escalation(tmp_path, PACK_LOW) is None
    assert hub.label_calls == [(70, [ae.NEEDS_HUMAN, pr_labels.TEST_FAILING, ae.SWEEP_FAILED], [])]


# ── 11. Pass-2 fix: ci_pass swaps test-failing -> evidence-stale after push ──


def test_ci_pass_swaps_test_failing_to_evidence_stale_after_push(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    pr_url = _url(80)
    (out / "pack_loop" / "prs.json").write_text(
        json.dumps({
            pr_url: {
                "pack_id": PACK_LOW,
                "repo": "demo",
                "checkout": str(tmp_path),
                "branch": "fix/pack-loop-80",
                "model": "claude-opus-5-6",
                "author": "claude-code:claude-opus-5.6",
                "fixes": 0,
                "state": "red",
                "needs_human": False,
            }
        }),
        encoding="utf-8",
    )

    test_failing_view: dict[str, Any] = {
        "state": "OPEN",
        "headRefName": "fix/pack-loop-80",
        "headRefOid": HEAD_SHA,
        "isDraft": True,
        "body": "Draft: evidence",
        "labels": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.TEST_FAILING}],
        "statusCheckRollup": [{"name": "pytest", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    }

    swapped: list[tuple[str, Path]] = []

    def fake_fixer(r: pack_loop.CiResult, *_a: Any, **_k: Any) -> pack_loop.CiResult:
        r.action = "fix"
        r.result_line = "RESULT: pushed fixed failing assertion"
        return r

    res = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: test_failing_view,
        fixer=fake_fixer,
        swap_test_failing=lambda u, cwd: swapped.append((u, cwd)) or True,
        sync=lambda _r: "",
    )
    assert [r.action for r in res] == ["fix"]
    assert swapped == [(pr_url, tmp_path)]

    # Once swapped to needs-evidence + evidence-stale on the green pushed head, neither unblock nor pack_loop sees "red".
    after_swap_view = {
        **test_failing_view,
        "labels": [{"name": pr_labels.NEEDS_EVIDENCE}, {"name": pr_labels.EVIDENCE_STALE}],
    }
    assert unblock.state_of(after_swap_view) != "red"
    assert pack_loop.pr_state(out, pr_url, after_swap_view) != "red"


# ── 12. Senior counsel prompt contract & hardened JSON response parsing ──────


def test_parse_senior_response_handles_bare_fenced_and_prose_wrapped_json() -> None:
    # 1. Bare valid JSON
    bare = json.dumps({
        "verdict": "retry_in_family",
        "diagnosis": "Fixture clock is naive UTC.",
        "fix_hint": "Pass tzinfo=UTC in test_clock.py.",
    })
    assert pre_escalation.parse_senior_response(bare) == (
        "retry_in_family",
        "Fixture clock is naive UTC.",
        "Pass tzinfo=UTC in test_clock.py.",
    )

    # 2. Markdown ```json ... ``` fenced JSON (including multiple fences where earlier fence is code)
    fenced_multi = (
        "Looking at the failing helper:\n"
        "```python\n"
        "cfg = {'k': 1}\n"
        "```\n"
        "Here is my verdict:\n"
        "```json\n"
        '{"verdict": "retry_in_family", "diagnosis": "Key mismatch.", "fix_hint": "Rename key to id."}\n'
        "```\n"
    )
    assert pre_escalation.parse_senior_response(fenced_multi) == (
        "retry_in_family",
        "Key mismatch.",
        "Rename key to id.",
    )

    # Plain ``` ... ``` fence without language tag
    plain_fenced = '```\n{"verdict": "escalate_human", "diagnosis": "Needs API key.", "fix_hint": ""}\n```'
    assert pre_escalation.parse_senior_response(plain_fenced) == (
        "escalate_human",
        "Needs API key.",
        "",
    )

    # 3. Balanced JSON object embedded inside leading/trailing prose with unrelated {braces}
    prose_wrapped = (
        "After checking `{foo}` and `{\"unrelated\": 1}` in the diff, here is the assessment:\n\n"
        '{"verdict": "retry_in_family", "diagnosis": "Missing mock return value for `{bar}`.", '
        '"fix_hint": "Return empty list from stub."}\n\n'
        "Let me know if `{baz}` also needs review."
    )
    assert pre_escalation.parse_senior_response(prose_wrapped) == (
        "retry_in_family",
        "Missing mock return value for `{bar}`.",
        "Return empty list from stub.",
    )


def test_parse_senior_response_normalizes_verdict_and_fix_hint() -> None:
    # Case/whitespace normalization on verdict + null fix_hint
    raw_null_hint = json.dumps({
        "verdict": "  RETRY_IN_FAMILY \n",
        "diagnosis": "  Off-by-one in page limit.  ",
        "fix_hint": None,
    })
    assert pre_escalation.parse_senior_response(raw_null_hint) == (
        "retry_in_family",
        "Off-by-one in page limit.",
        "",
    )

    # Escalate_Human case normalization strips any fix_hint
    raw_escalate = json.dumps({
        "verdict": " Escalate_Human ",
        "diagnosis": "Requires org secret rotation.",
        "fix_hint": "Ignored on escalate_human",
    })
    assert pre_escalation.parse_senior_response(raw_escalate) == (
        "escalate_human",
        "Requires org secret rotation.",
        "",
    )

    # List/non-string fix_hint normalized cleanly
    raw_list_hint = {
        "verdict": "retry_in_family",
        "diagnosis": "Two assertions use stale schema.",
        "fix_hint": ["Update fixture A", "Update fixture B"],
    }
    assert pre_escalation.parse_senior_response(raw_list_hint) == (
        "retry_in_family",
        "Two assertions use stale schema.",
        "Update fixture A\nUpdate fixture B",
    )


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   ",
        None,
        "I think this should retry in family, no JSON here.",
        '{"verdict": "retry_in_family", "diagnosis": "Truncated JSON',
        '{"verdict": "maybe", "diagnosis": "Invalid verdict value", "fix_hint": ""}',
        '{"verdict": "retry_in_family", "diagnosis": "   ", "fix_hint": "Fix it"}',
        '{"verdict": "retry_in_family", "diagnosis": null, "fix_hint": "Fix it"}',
        '["not", "an", "object"]',
    ],
)
def test_parse_senior_response_invalid_or_truncated_returns_none_and_fails_safe(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad_raw: Any
) -> None:
    assert pre_escalation.parse_senior_response(bad_raw) is None

    # End-to-end: malformed response fails safe to escalate_human without crashing and logs a short reason.
    with caplog.at_level("WARNING", logger="auditor.pre_escalation"):
        decision = pre_escalation.evaluate_pre_escalation(
            tmp_path,
            pr_url=_url(91),
            head=HEAD_SHA,
            state="red",
            reason="still red after 3 fix attempts",
            author="claude-code:claude-opus-5.6",
            model="claude-opus-5-6",
            pack_ids=[PACK_LOW],
            routing_cfg=_routing_cfg(),
            senior_llm_fn=lambda _m, _p: bad_raw,
        )
    assert decision.action == "escalate_human"
    assert pre_escalation.get_consult(tmp_path, _url(91)) is None
    assert any("could not be parsed:" in rec.message for rec in caplog.records)


def test_closed_tier_up_with_empty_escalations_does_not_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tier-up that already closed the PR must not consult senior or grant an in-family retry.

    ``execute_tier_up`` closes via ``close_pr_fn`` before it returns. An empty escalation list is
    still a successful close (``None`` is the not-closed signal). Falling through to Option B would
    post a retry comment on that abandoned PR.
    """
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW)
    url = _url(77)
    closed_bodies: list[str] = []
    consulted: list[str] = []

    def close_pr(body: str) -> bool:
        closed_bodies.append(body)
        return True

    def close_then_no_records(
        output_dir: str | Path,
        *,
        pr_url: str,
        author: str,
        model: str,
        pack_ids: list[str],
        reason: str,
        close_pr_fn,
    ) -> list | None:
        body = pre_escalation.tier_up_comment(
            author=author,
            model=model,
            pack_ids=list(pack_ids),
            reason=reason,
            pr_url=pr_url,
        )
        if not close_pr_fn(body):
            return None
        pre_escalation.mark_pr_closed_in_store(output_dir, pr_url)
        return []

    monkeypatch.setattr(pre_escalation, "execute_tier_up", close_then_no_records)

    def senior_retry(model: str, _prompt: str) -> str:
        consulted.append(model)
        return json.dumps({
            "verdict": "retry_in_family",
            "diagnosis": "Empty page is unhandled.",
            "fix_hint": "Return early when items is empty.",
        })

    decision = pre_escalation.evaluate_pre_escalation(
        out,
        pr_url=url,
        head=HEAD_SHA,
        state="red",
        reason="still red after 3 fix attempts",
        author="claude-code:claude-haiku-5.5",
        model="claude-haiku-5-5",
        pack_ids=[PACK_LOW],
        close_pr_fn=close_pr,
        pr_state_fn=lambda: "closed" if closed_bodies else "open",
        routing_cfg=_routing_cfg(),
        senior_llm_fn=senior_retry,
    )

    assert closed_bodies, "Option A must close the PR before deciding"
    assert consulted == []
    assert decision.action == "tier_up"
    assert decision.comment == ""
    assert decision.consult is None
    assert "closed PR" in decision.reason


def test_pack_loop_does_not_retry_pr_closed_by_tier_up_with_empty_escalations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhausted lower-tier PR: if tier-up closes it but records no packs, ci_pass must not retry it."""
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="in_progress")
    url = _url(78)
    pr_entry = {
        "pack_id": PACK_LOW,
        "repo": "demo",
        "checkout": str(tmp_path),
        "branch": "fix/pack-loop-1",
        "model": "claude-haiku-5-5",
        "author": "claude-code:claude-haiku-5.5",
        "fixes": pack_loop.MAX_CI_FIXES,
        "state": "red",
        "needs_human": False,
    }
    (out / "pack_loop" / "prs.json").write_text(json.dumps({url: pr_entry}), encoding="utf-8")

    closed: list[str] = []
    comments: list[str] = []
    consulted: list[str] = []
    fixer_calls: list[str] = []
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **_k: None)
    monkeypatch.setattr(pack_loop, "_pr_diff_excerpt", lambda *_a, **_k: "")
    monkeypatch.setattr(pack_loop, "failure_detail", lambda *_a, **_k: "pytest failed on the empty page")

    def close_then_no_records(
        output_dir: str | Path,
        *,
        pr_url: str,
        author: str,
        model: str,
        pack_ids: list[str],
        reason: str,
        close_pr_fn,
    ) -> list | None:
        body = pre_escalation.tier_up_comment(
            author=author,
            model=model,
            pack_ids=list(pack_ids),
            reason=reason,
            pr_url=pr_url,
        )
        if not close_pr_fn(body):
            return None
        pre_escalation.mark_pr_closed_in_store(output_dir, pr_url)
        return []

    monkeypatch.setattr(pre_escalation, "execute_tier_up", close_then_no_records)

    def senior_retry(model: str, _prompt: str) -> tuple[str, float]:
        consulted.append(model)
        return (
            json.dumps({
                "verdict": "retry_in_family",
                "diagnosis": "Empty page is unhandled.",
                "fix_hint": "Return early when items is empty.",
            }),
            0.01,
        )

    def fake_fixer(r: pack_loop.CiResult, *_a: Any, **_k: Any) -> pack_loop.CiResult:
        fixer_calls.append(r.url)
        r.action = "fix"
        return r

    res = pack_loop.ci_pass(
        out,
        binary="claude",
        per_pack_usd=3.0,
        budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(state="CLOSED" if closed else "OPEN"),
        fixer=fake_fixer,
        close_pr=lambda u, _co, _body: closed.append(u) or True,
        post_comment=lambda _u, _co, body: comments.append(body) or True,
        senior_llm_fn=senior_retry,
        routing_cfg=_routing_cfg(),
        sync=lambda _r: "",
    )

    assert closed == [url]
    assert consulted == []
    assert comments == []
    assert fixer_calls == []
    assert [r.action for r in res] == ["tier_up"]


def test_build_senior_prompt_contract_and_token_headroom() -> None:
    assert pre_escalation.SENIOR_MAX_TOKENS >= 600
    prompt = pre_escalation.build_senior_prompt(
        pr_url=_url(92),
        state="red",
        reason="still red after 3 fix attempts",
        pack_ids=[PACK_LOW],
    )
    assert "```json" in prompt
    assert '"verdict"' in prompt and '"diagnosis"' in prompt and '"fix_hint"' in prompt
    assert "NO extra prose" in prompt


# ── a raised pack: one try for each model, Carbon and then Fable last ──


RAISED_AT = datetime(2026, 12, 26, 12, tzinfo=UTC)


def _raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, set_limits: Any, **entry: Any) -> Any:
    """A LOW pack Luna failed, raised to HIGH under the checked-in routing: (pack file writer, select())."""
    from auditor import model_scope

    out, co = tmp_path / "out", tmp_path / "demo"
    (co / "pkg").mkdir(parents=True)
    (co / "pyproject.toml").write_text("")
    packs = out / "agent_packs"
    packs.mkdir(parents=True)
    (out / "pack_loop").mkdir()
    (packs / "INDEX.json").write_text(json.dumps({"packs": [{
        "id": PACK_LOW, "repo": "demo", "kind": "nightly", "status": "open", "severity": "LOW", "score": 0.5,
        "title": "Off-by-one in pagination cursor", "finding_class": "null_deref",
        "file_path": "/x/demo/pkg/paging.py", **entry}]}))
    pre_escalation.record_pack_escalation(out, pre_escalation.PackEscalation(
        pack_id=PACK_LOW, escalated_from_agent="fix-loop:gpt-5.6-luna",
        escalated_from_model="openrouter/openai/gpt-5.6-luna", closed_pr_url=_url(1), reason="still red",
        escalated_at=RAISED_AT.isoformat(), min_severity="HIGH"))
    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, "task_routing")
    monkeypatch.setattr(model_scope, "public", lambda _repo: True)
    monkeypatch.setattr(model_scope, "opted_in", lambda _repo: True)
    set_limits({"spend.pack_loop_night_usd.gemini": 50, "spend.pack_loop_night_usd.xai": 50})
    for key in ("GEMINI_API_KEY", "XAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(key, "test")

    def failed(*agents: str) -> None:
        agent_pack.pack_file_path(out, PACK_LOW).write_text(json.dumps({"id": PACK_LOW, "verification": {"attempts": [
            {"agent": a, "outcome": "failed", "at": (RAISED_AT + timedelta(hours=n + 1)).isoformat()}
            for n, a in enumerate(agents)]}}))

    def chosen() -> tuple[list[pack_loop.Pick], list[dict[str, str]]]:
        return pack_loop.select(out, now=RAISED_AT + timedelta(days=2), checkout_map={"demo": co})

    failed()
    return out, failed, chosen


def test_each_model_gets_one_try_at_a_raised_pack_then_the_loop_stops(tmp_path, monkeypatch, set_limits):
    out, failed, chosen = _raised(tmp_path, monkeypatch, set_limits)
    order: list[str] = []
    for _ in range(9):
        picks, skipped = chosen()
        if not picks:
            break
        order.append(pack_loop.session_agent(pack_loop.route(picks[0], output_dir=out).model))
        failed(*order)
    assert sorted(order[:3]) == ["claude-code:claude-opus-5.5", "claude-code:claude-opus-5.6",
                                 "fix-loop:grok-4.7"]
    assert order[3:] == ["fix-loop:gemini-4-carbon", "claude-code:claude-fable-5.2"]
    assert "no model is left" in skipped[0]["why"]


def test_a_report_from_before_the_raise_does_not_take_the_stronger_models_tries(tmp_path, monkeypatch, set_limits):
    """The lower model's own trouble plus one stronger model's isn't two refusals: the models after it still get a try.
    Two since the raise are, and a question for a person stands whenever it was asked."""
    from auditor import pack_feedback

    out, _, chosen = _raised(tmp_path, monkeypatch, set_limits)
    log = out / pack_feedback.DIR_NAME / f"{agent_pack.pack_file_path(out, PACK_LOW).stem}.jsonl"
    log.parent.mkdir()

    def said(*reports: tuple[str, str, int]) -> bool:
        log.write_text("".join(json.dumps({
            "pack_id": PACK_LOW, "category": category, "agent": agent, "message": "the brief names no input",
            "at": (RAISED_AT + timedelta(hours=hours)).isoformat()}) + "\n" for category, agent, hours in reports))
        return bool(chosen()[0])

    low, opus, grok = "fix-loop:gpt-5.6-luna", "claude-code:claude-opus-5.6", "fix-loop:grok-4.7"
    assert said(("unclear", low, -30), ("unclear", low, -5), ("cant_reproduce", opus, 3))
    assert not said(("unclear", low, -5), ("cant_reproduce", opus, 3), ("unclear", grok, 5))
    assert not said(("needs_human", low, -5))


def test_a_session_that_never_validated_was_a_try(tmp_path, monkeypatch, set_limits):
    out, _, chosen = _raised(tmp_path, monkeypatch, set_limits)

    def row(model: str, hours: int, cost: float) -> str:
        return json.dumps({"pick": {"id": PACK_LOW}, "model": model, "cost_usd": cost, "started": True,
                           "started_at": (RAISED_AT + timedelta(hours=hours)).isoformat()})

    (out / "pack_loop" / "2026-12-27.jsonl").write_text("\n".join([
        row("claude-opus-5-6", 1, 0.5), row("gemini/gemini-4-neon", -1, 0.5), row("claude-opus-5-5", 2, 0.0)]))
    [pick] = chosen()[0]
    # before the pack was raised, or without a cost, is no try
    assert pick.tried_since == ("claude-code:claude-opus-5.6",)
    assert pack_loop.route(pick, output_dir=out).model != "claude-opus-5-6"


def test_a_raised_security_pack_stays_with_opus_and_its_two_tries(tmp_path, monkeypatch, set_limits):
    out, failed, chosen = _raised(tmp_path, monkeypatch, set_limits, finding_class="sql_injection",
                                  title="SQL injection in the pagination cursor")
    opus = "claude-code:claude-opus-5.6"
    failed(opus)
    [pick] = chosen()[0]
    assert pack_loop.route(pick, output_dir=out).model == pack_loop.MODEL

    class Api:
        base = ""

        def handoff(self, *_: Any) -> dict[str, Any]:
            return {"skipped": [{"why": "held here"}]}

    # its second session gets past the one-try rule, to the hand-off
    o = pack_loop.work_one(pick, api=Api(), output_dir=out, binary="claude", budget_usd=1.0, stale_days=3)
    assert "held here" in o.error
    failed(opus, opus)
    picks, skipped = chosen()
    assert not picks and "2 failed validate_patch runs already" in skipped[0]["why"]


def test_a_model_never_starts_a_second_try_at_a_raised_pack(tmp_path, monkeypatch, set_limits):
    out, failed, chosen = _raised(tmp_path, monkeypatch, set_limits)
    failed("claude-code:claude-opus-5.6", "claude-code:claude-opus-5.5", "fix-loop:grok-4.7",
           "claude-code:claude-fable-5.2")
    [pick] = chosen()[0]
    monkeypatch.delenv("GEMINI_API_KEY")  # Carbon was left when it was picked, and can't start now

    class Refuses:
        base = ""

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"asked the API: {name}")

    o = pack_loop.work_one(pick, api=Refuses(), output_dir=out, binary="claude", budget_usd=1.0, stale_days=3)
    assert "no model is left" in o.error and not o.started


def test_a_try_in_another_harness_is_the_models_one_try(tmp_path, monkeypatch, set_limits):
    _, failed, chosen = _raised(tmp_path, monkeypatch, set_limits)
    failed("antigravity:gemini-4-neon")
    [pick] = chosen()[0]
    assert pack_loop.had_its_try("gemini/gemini-4-neon", pick)
    assert not pack_loop.had_its_try("gemini/gemini-4-carbon", pick)


def test_a_broken_routing_config_does_not_fail_the_selection(tmp_path, monkeypatch, set_limits):
    out, _, _ = _raised(tmp_path, monkeypatch, set_limits)
    bad = tmp_path / "routing.yaml"
    bad.write_text("version: 7\n")
    picks, _ = pack_loop.select(out, now=RAISED_AT + timedelta(days=2), checkout_map={"demo": tmp_path / "demo"},
                                routing_cfg=bad)
    assert [p.id for p in picks] == [PACK_LOW]


def test_a_raised_pack_nobody_can_take_never_falls_back_to_a_session(tmp_path, monkeypatch, set_limits):
    out, _, chosen = _raised(tmp_path, monkeypatch, set_limits)
    [pick] = chosen()[0]
    # everyone is ruled out after the selection, though Opus had no try
    r = pack_loop.route(pick, output_dir=out, hold=lambda _model, _pick: ("key", "down"))
    assert r.deal.get("no_model_left")
    monkeypatch.setattr(pack_loop, "route", lambda *_a, **_k: r)
    o = pack_loop.work_one(pick, api=object(), output_dir=out, binary="claude", budget_usd=1.0, stale_days=3)
    assert "no model is left" in o.error and not o.started


def test_consult_senior_claims_pr_url_atomically_under_concurrency(tmp_path: Path) -> None:
    import concurrent.futures
    import threading
    import time

    pr_url = "https://github.com/org/repo/pull/999"
    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()

    def slow_llm(_model: str, _prompt: str) -> tuple[str, float]:
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        time.sleep(0.1)
        return ('{"verdict": "escalate_human", "diagnosis": "needs human review"}', 0.25)

    def invoke() -> pre_escalation.SeniorConsult | None:
        return pre_escalation.consult_senior(
            tmp_path,
            pr_url=pr_url,
            head="abc123",
            state="test_failing",
            reason="ci red",
            pack_ids=["pack-1"],
            senior_llm_fn=slow_llm,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(invoke)
        entered.wait(timeout=2.0)
        f2 = pool.submit(invoke)
        results = [f1.result(timeout=5.0), f2.result(timeout=5.0)]

    assert calls == 1
    non_none = [r for r in results if r is not None]
    assert len(non_none) == 1
    assert non_none[0].verdict == "escalate_human"
    assert pre_escalation.get_consult(tmp_path, pr_url) is not None


def test_consult_senior_releases_claim_on_failure(tmp_path: Path) -> None:
    pr_url = "https://github.com/org/repo/pull/1000"

    def failing_llm(_model: str, _prompt: str) -> str:
        raise RuntimeError("transient network error")

    first = pre_escalation.consult_senior(
        tmp_path,
        pr_url=pr_url,
        head="abc123",
        state="test_failing",
        reason="ci red",
        pack_ids=["pack-1"],
        senior_llm_fn=failing_llm,
    )
    assert first is None
    assert pre_escalation.get_consult(tmp_path, pr_url) is None

    def succeeding_llm(_model: str, _prompt: str) -> tuple[str, float]:
        return ('{"verdict": "escalate_human", "diagnosis": "recovered"}', 0.1)

    second = pre_escalation.consult_senior(
        tmp_path,
        pr_url=pr_url,
        head="abc123",
        state="test_failing",
        reason="ci red",
        pack_ids=["pack-1"],
        senior_llm_fn=succeeding_llm,
    )
    assert second is not None
    assert second.diagnosis == "recovered"


# ── a tier-up only ever acts on an open PR of the loop's, and says what it did ─


def _tier_up(out: Path, states: list[str], *, close: Any = lambda _b: True, pack_id: str = PACK_LOW,
             url: str = _url(90)) -> pre_escalation.PreEscalationDecision:
    """One exhausted Haiku PR, the forge answering *states* in turn (then the last one again)."""
    def state() -> str:
        got = states.pop(0) if len(states) > 1 else states[0]
        if got == "raise":
            raise OSError("forge down")
        return got

    return pre_escalation.evaluate_pre_escalation(
        out, pr_url=url, head=HEAD_SHA, state="red", reason="still red", author="claude-code:claude-haiku-5.5",
        model="claude-haiku-5-5", pack_ids=[pack_id], close_pr_fn=close, pr_state_fn=state,
        routing_cfg=_routing_cfg(), senior_llm_fn=lambda *_a: {"verdict": "escalate_human", "diagnosis": "d"})


@pytest.mark.parametrize("states, closes", [
    (["merged"], 0), (["closed"], 0), ([""], 0), (["raise"], 0),
    (["open", "merged"], 1), (["open", ""], 1), (["open", "raise"], 1), (["open", "open"], 1),
])
def test_a_tier_up_touches_no_pack_unless_the_pr_was_open_and_is_closed(tmp_path, monkeypatch, states, closes) -> None:
    monkeypatch.setattr(pre_escalation, "STATE_WAIT_S", 0)
    _seed_pack(tmp_path, PACK_LOW, status="resolved")
    closed: list[str] = []
    got = _tier_up(tmp_path, states, close=lambda b: closed.append(b) or True)
    assert got.action == "none" and got.reason and len(closed) == closes
    assert pre_escalation.get_pack_escalation(tmp_path, PACK_LOW) is None
    assert (agent_pack.load_pack(tmp_path, PACK_LOW) or {})["status"] == "resolved"


def test_a_failed_close_goes_on_to_the_senior_only_while_the_pr_is_open(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(pre_escalation, "STATE_WAIT_S", 0)
    _seed_pack(tmp_path, PACK_LOW)

    def boom(_body: str) -> bool:
        raise OSError("timed out")

    assert _tier_up(tmp_path, ["open", "open"], close=boom).action == "escalate_human"
    assert pre_escalation.get_pack_escalation(tmp_path, PACK_LOW) is None
    assert _tier_up(tmp_path, ["open", "closed"], close=boom).action == "tier_up"  # it had gone through


def test_the_ci_pass_records_a_pr_that_merged_under_its_tier_up_as_merged(tmp_path, monkeypatch) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="resolved")
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(91): {
        "pack_id": PACK_LOW, "repo": "demo", "checkout": str(tmp_path), "model": "claude-haiku-5-5",
        "fixes": pack_loop.MAX_CI_FIXES, "state": "red", "needs_human": False}}), encoding="utf-8")
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **_k: pytest.fail("a merged PR needs nobody"))
    closed: list[str] = []
    merged: list[str] = []  # a merge that landed while the close was sent: only this sets MERGED

    def close(u, *_a):
        closed.append(u)  # GitHub answers a close with CLOSED ...
        merged.append(u)  # ... unless the PR had merged first
        return True

    res = pack_loop.ci_pass(
        out, binary="claude", per_pack_usd=3.0, budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(state="MERGED" if merged else "CLOSED" if closed else "OPEN"),
        fixer=lambda *_a, **_k: pytest.fail("no session"), close_pr=close,
        routing_cfg=_routing_cfg(), sync=lambda _r: "")
    assert [(r.action, r.state) for r in res] == [("left", "merged")]
    assert json.loads((out / "pack_loop" / "prs.json").read_text())[_url(91)]["state"] == "merged"
    assert (agent_pack.load_pack(out, PACK_LOW) or {})["status"] == "resolved"


def test_a_pr_closed_without_merging_is_recorded_closed_not_merged(tmp_path, monkeypatch) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="resolved")
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(91): {
        "pack_id": PACK_LOW, "repo": "demo", "checkout": str(tmp_path), "model": "claude-haiku-5-5",
        "fixes": pack_loop.MAX_CI_FIXES, "state": "red", "needs_human": False}}), encoding="utf-8")
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **_k: pytest.fail("a closed PR needs nobody"))
    closed: list[str] = []
    res = pack_loop.ci_pass(
        out, binary="claude", per_pack_usd=3.0, budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(state="CLOSED" if closed else "OPEN"),
        fixer=lambda *_a, **_k: pytest.fail("no session"), close_pr=lambda u, *_a: closed.append(u) or True,
        routing_cfg=_routing_cfg(), sync=lambda _r: "")
    assert closed == [_url(91)]
    assert all(r.state != "merged" for r in res)
    assert json.loads((out / "pack_loop" / "prs.json").read_text())[_url(91)]["state"] == "closed"


def test_a_pr_already_closed_by_someone_else_is_recorded_closed_without_a_close_call(tmp_path, monkeypatch) -> None:
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    _seed_pack(out, PACK_LOW, status="resolved")
    (out / "pack_loop" / "prs.json").write_text(json.dumps({_url(91): {
        "pack_id": PACK_LOW, "repo": "demo", "checkout": str(tmp_path), "model": "claude-haiku-5-5",
        "fixes": pack_loop.MAX_CI_FIXES, "state": "red", "needs_human": False}}), encoding="utf-8")
    monkeypatch.setattr(pack_loop, "needs_human", lambda *_a, **_k: pytest.fail("a closed PR needs nobody"))
    closed: list[str] = []
    res = pack_loop.ci_pass(
        out, binary="claude", per_pack_usd=3.0, budget_left=lambda *_a: 10.0,
        view=lambda _u: _red_view(state="CLOSED"),
        fixer=lambda *_a, **_k: pytest.fail("no session"), close_pr=lambda u, *_a: closed.append(u) or True,
        routing_cfg=_routing_cfg(), sync=lambda _r: "")
    assert closed == []
    assert all(r.state != "merged" for r in res)
    assert json.loads((out / "pack_loop" / "prs.json").read_text())[_url(91)]["state"] == "closed"


@pytest.mark.parametrize("state, result", [("merged", "ended"), ("closed", "ended"), ("", "ended")])
def test_awaiting_evidence_leaves_a_pr_that_merged_during_its_run(tmp_path, state, result) -> None:
    """The list is read once at the start; a PR merged since compares as an empty diff."""
    _seed_pack(tmp_path, PACK_LOW, status="resolved")
    hub = _ClosableHub([], diff="")
    hub.state = state
    got = ae.process(_ae_pr(92, author="claude-code:claude-haiku-5.5"), hub, lambda _b: {}, {}, output_dir=tmp_path,
                     routing_cfg=_routing_cfg())
    assert got.result == result and not (hub.closed or hub.comments or hub.label_calls)
    assert (agent_pack.load_pack(tmp_path, PACK_LOW) or {})["status"] == "resolved"


def test_the_hub_tells_a_merged_pr_from_a_closed_one(monkeypatch) -> None:
    hub = ae.GitHubHub(token="t")
    for meta, want in (({"state": "closed", "merged": True}, "merged"), ({"state": "closed", "merged": False}, "closed"),
                       ({"state": "open", "merged": False}, "open"), ({}, "")):
        monkeypatch.setattr(hub, "_call", lambda *_a, _m=meta, **_k: _m)
        assert hub.pr_state(SLUG, 1) == want


@pytest.mark.parametrize("how", ["adopted", "registered", "no such pack"])
def test_a_tier_up_never_closes_a_pr_an_interactive_agent_opened_or_one_with_no_real_pack(tmp_path, how) -> None:
    from auditor import opened_pr_log

    _seed_pack(tmp_path, PACK_LOW)
    pack = PACK_LOW
    if how == "adopted":
        (tmp_path / "pack_loop").mkdir()
        (tmp_path / "pack_loop" / "prs.json").write_text(json.dumps({_url(90): {"source": "registered"}}))
    elif how == "registered":
        opened_pr_log.path(tmp_path).write_text(json.dumps(
            {"kind": "record", "agent": "claude-code:claude-haiku-5.5", "repo": "demo", "pr": 90, "head": HEAD_SHA,
             "at": "2026-12-27T00:00:00+00:00", "pack_backed": True}) + "\n", encoding="utf-8")
    else:
        pack = "pr-demo-90"
    got = _tier_up(tmp_path, ["open", "closed"], close=lambda _b: pytest.fail("not the loop's to close"), pack_id=pack)
    assert got.action == "escalate_human" and pre_escalation.get_pack_escalation(tmp_path, pack) is None


@pytest.mark.parametrize("url", ["http://github.com/o/demo/pull/90", _url(90) + "/", "https://git.example.test/o/demo/pull/90"])
def test_a_tier_up_never_closes_a_pr_whose_url_it_cannot_place(tmp_path, url) -> None:
    _seed_pack(tmp_path, PACK_LOW)
    ok, why = pre_escalation.can_tier_up(tmp_path, pr_url=url, author="claude-code:claude-haiku-5.5",
                                         model="claude-haiku-5-5", pack_ids=[PACK_LOW], routing_cfg=_routing_cfg())
    assert not ok and "not the loop's to close" in why


@pytest.mark.parametrize("url, targets, action", [
    # the registered PR is acme/demo#90; other/demo#90 is another repo's, so it is the loop's own
    ("https://github.com/other/demo/pull/90", [("demo", SLUG), ("demo-fork", "other/demo")], "tier_up"),
    ("https://github.com/other/demo/pull/90", [("demo", SLUG)], "escalate_human"),  # no mirror: nobody can say
    (_url(90), [("demo", "Acme/Demo")], "escalate_human"),  # GitHub ignores case in an owner and a repo
])
def test_a_registered_pr_is_matched_by_owner_and_repo_not_by_the_bare_name(
    tmp_path, monkeypatch, url, targets, action
) -> None:
    from auditor import opened_pr_log

    monkeypatch.setattr("auditor.merge_poll.list_poll_targets", lambda *_a: targets)
    _seed_pack(tmp_path, PACK_LOW)
    opened_pr_log.path(tmp_path).write_text(json.dumps(
        {"kind": "record", "agent": "claude-code:claude-haiku-5.5", "repo": "demo", "pr": 90, "head": HEAD_SHA,
         "at": "2026-12-27T00:00:00+00:00", "pack_backed": True}) + "\n", encoding="utf-8")
    assert _tier_up(tmp_path, ["open", "closed"], url=url).action == action


def test_a_pack_that_could_not_be_reopened_is_named(tmp_path, monkeypatch) -> None:
    _seed_pack(tmp_path, PACK_LOW)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise agent_pack.PackStatusConflict(PACK_LOW, "in_progress", "", "")

    monkeypatch.setattr(agent_pack, "update_pack_status", refuse)
    got = _tier_up(tmp_path, ["open", "closed"])
    assert got.action == "tier_up" and got.not_requeued == (PACK_LOW,) and PACK_LOW in got.reason


def test_frontier_models_rejects_non_finite_and_boolean_shares() -> None:
    def frontier(arms: list[dict[str, Any]]) -> frozenset[str]:
        return pre_escalation.frontier_models({"tasks": {
            "task": {
                "HIGH": {"regular_share": arms},
                "LOW": {"regular_share": [{"model": "example/model", "share_pct": 20}]},
            },
        }})

    model = "example/model"
    assert model in frontier([
        {"model": model, "share_pct": float("nan")},
        {"model": model, "share_pct": 30},
    ])
    assert model in frontier([
        {"model": model, "share_pct": 30},
        {"model": model, "share_pct": float("nan")},
    ])
    assert model not in frontier([{ "model": model, "share_pct": float("inf")}])
    assert model not in frontier([{ "model": model, "share_pct": True}])


def test_a_pinned_model_is_read_whether_the_pin_is_an_object_or_a_mapping() -> None:
    from types import SimpleNamespace

    pin = {"model": "claude-opus-5-5", "effort": "low"}
    for shape in (pin, SimpleNamespace(**pin)):
        cfg = SimpleNamespace(pinned={"chancellor": shape})
        assert pre_escalation.pinned_senior_model(cfg) == ("claude-opus-5-5", "low")
    default = (pre_escalation.DEFAULT_SENIOR_MODEL, pre_escalation.DEFAULT_SENIOR_EFFORT)
    assert pre_escalation.pinned_senior_model(SimpleNamespace(pinned={"chancellor": None})) == default

