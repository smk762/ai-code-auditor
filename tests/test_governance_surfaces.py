"""Tests for Wave 3 governance surface wiring: rankings, eval-bot, and Chancellor (#2267, #2268).

Covers BOTH standalone fallback mode (on ``dev`` before sibling branches merge) AND dynamic delegation
mode when ``auditor.rankings``, ``auditor.eval_bot``, ``auditor.chancellor``, and
``auditor.chancellor_deferrals`` are installed, across HTTP API, MCP tools, and CLI subcommands.
"""
from __future__ import annotations

import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import cli
from auditor import agent_tokens, api_app, governance_surfaces, mcp_server

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
SHARED_TOKEN = "shared-" + "g" * 25
SIBLING_MODULES = (
    "auditor.rankings",
    "auditor.eval_bot",
    "auditor.chancellor",
    "auditor.chancellor_deferrals",
)


@pytest.fixture
def standalone_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force standalone fallback mode even after sibling modules (#2276, #2284) merge onto dev."""
    for mod in SIBLING_MODULES:
        monkeypatch.setitem(sys.modules, mod, None)


def _seed_pack_loop(output_dir: Path) -> None:
    loop_dir = output_dir / "pack_loop"
    loop_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "pack_id": "pack-bug-1",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "bughunt",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.40,
            "pr_url": "https://github.com/org/repo/pull/101",
            "started_at": "2026-12-20T10:00:00Z",
        },
        {
            "pack_id": "pack-bug-2",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "bughunt",
            "severity": "HIGH",
            "outcome": "failed",
            "cost_usd": 0.20,
            "pr_url": "https://github.com/org/repo/pull/102",
            "started_at": "2026-12-21T10:00:00Z",
        },
        {
            "pack_id": "pack-arch-1",
            "agent": "antigravity:gemini-4-neon",
            "model": "gemini-4-neon",
            "kind": "architecture",
            "severity": "MEDIUM",
            "outcome": "resolved",
            "cost_usd": 0.15,
            "pr_url": "https://github.com/org/repo/pull/103",
            "started_at": "2026-12-22T10:00:00Z",
        },
    ]
    (loop_dir / "2026-12-20.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )
    ci_rows = [
        {
            "pr_url": "https://github.com/org/repo/pull/101",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T11:00:00Z",
        }
    ]
    (loop_dir / "ci-2026-12-20.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ci_rows) + "\n",
        encoding="utf-8",
    )
    (output_dir / "routing_circuit.json").write_text(
        json.dumps(
            {
                "circuits": {
                    "claude-sonnet-5-6": {
                        "tripped": False,
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def _seed_eval_proposals(output_dir: Path) -> None:
    payload = {
        "generated_at": "2026-12-25T00:00:00Z",
        "weismann_compliant": True,
        "target_file": "config/routing.yaml",
        "proposal_count": 1,
        "proposals": [
            {
                "proposal_id": "ep-abc123456789",
                "kind": "promote_to_regular_share",
                "task_type": "bug_security",
                "severity": "HIGH",
                "target_file": "config/routing.yaml",
                "summary": "Promote gemini-4-neon on bug_security/HIGH",
                "rationale": "Lower lifecycle cost at equal resolve rate.",
                "proposed_yaml_snippet": "routes:\n  bug_security:\n    HIGH:\n      regular_share: [gemini-4-neon]",
            }
        ],
    }
    (output_dir / "eval_proposals.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


@pytest.fixture
def open_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    with TestClient(api_app.app) as client:
        yield client


@pytest.fixture
def auth_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED_TOKEN)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    with TestClient(api_app.app) as client:
        yield client


def _mcp_call(client: TestClient, name: str, *, token: str = "", **args: Any) -> tuple[bool, str]:
    headers = {**MCP_HEADERS, **({"X-API-Token": token} if token else {})}
    resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    return bool(result.get("isError")), "".join(c.get("text", "") for c in result["content"])


# ── Route surface & UI contract isolation ────────────────────────────────────


def test_governance_routes_are_not_tagged_ui() -> None:
    paths = {"/audit/rankings", "/audit/eval-proposals", "/audit/chancellor", "/audit/chancellor/defer"}
    found = {
        r.path: set(r.tags or ())
        for r in api_app.app.routes
        if isinstance(r, APIRoute) and r.path in paths
    }
    assert set(found) == paths
    for path, tags in found.items():
        assert "ui" not in tags, f"{path} must not carry the ui tag"


# ── Standalone fallback mode: HTTP API ───────────────────────────────────────


def test_http_rankings_standalone_grouping_and_filters(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    _seed_pack_loop(tmp_path)
    # Stray invalid UTF-8 bytes in a JSONL row must not crash rankings (lenient text read).
    (tmp_path / "pack_loop" / "2026-12-23.jsonl").write_bytes(b"\xff\xfe bad utf8 line\n")

    r = open_client.get("/audit/rankings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "standalone_fallback"
    assert body["by"] == "task_severity"
    assert body["summary"]["total_records"] == 3
    assert body["summary"]["total_groups"] == 2
    assert body["summary"]["total_cleanup_usd"] == pytest.approx(0.10, abs=1e-4)

    bug_group = next(g for g in body["groups"] if g["key"] == "bug_security|HIGH")
    sonnet = bug_group["ranked_models"][0]
    assert sonnet["n_total"] == 2
    assert sonnet["n_resolved"] == 1
    assert sonnet["cleanup_usd"] == pytest.approx(0.10, abs=1e-4)
    assert sonnet["total_lifecycle_usd"] == pytest.approx(0.70, abs=1e-4)
    assert sonnet["usd_per_resolved"] == pytest.approx(0.70, abs=1e-4)
    assert 0.0 < sonnet["resolve_ci_low"] < sonnet["resolve_ci_high"] < 1.0

    r_task = open_client.get("/audit/rankings", params={"by": "task", "task_type": "architecture"})
    assert r_task.status_code == 200
    assert r_task.json()["summary"]["total_records"] == 1
    assert [g["key"] for g in r_task.json()["groups"]] == ["architecture"]

    r_sev = open_client.get("/audit/rankings", params={"by": "severity", "severity": "HIGH", "min_sample": 2})
    assert r_sev.status_code == 200
    assert [g["key"] for g in r_sev.json()["groups"]] == ["HIGH"]

    r_bad = open_client.get("/audit/rankings", params={"task_type": "not_a_type"})
    assert r_bad.status_code == 422


def test_http_rankings_does_not_classify_substrings_as_special_tasks(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    _seed_pack_loop(tmp_path)
    with (tmp_path / "pack_loop" / "2026-12-24.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({
            "pack_id": "pack-recycle",
            "agent": "test-agent",
            "model": "test-model",
            "kind": "bughunt",
            "title": "recycle cache keys",
            "severity": "LOW",
            "outcome": "resolved",
            "cost_usd": 0.10,
        }) + "\n")
        stream.write(json.dumps({
            "pack_id": "pack-lifecycle",
            "agent": "test-agent",
            "model": "test-model",
            "kind": "bughunt",
            "title": "lifecycle hook leak",
            "severity": "LOW",
            "outcome": "resolved",
            "cost_usd": 0.10,
        }) + "\n")
        stream.write(json.dumps({
            "pack_id": "pack-extraction",
            "agent": "test-agent",
            "model": "test-model",
            "kind": "bughunt",
            "title": "data extraction timeout",
            "severity": "LOW",
            "outcome": "resolved",
            "cost_usd": 0.10,
        }) + "\n")

    response = open_client.get("/audit/rankings", params={"by": "task", "severity": "LOW"})
    assert response.status_code == 200, response.text
    assert {group["key"] for group in response.json()["groups"]} == {"bug_security", "cortex_dedupe"}


def test_http_eval_proposals_standalone_read(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    empty = open_client.get("/audit/eval-proposals")
    assert empty.status_code == 200
    assert empty.json()["proposal_count"] == 0
    assert empty.json()["weismann_compliant"] is True

    _seed_eval_proposals(tmp_path)
    loaded = open_client.get("/audit/eval-proposals")
    assert loaded.status_code == 200
    assert loaded.json()["proposal_count"] == 1
    assert loaded.json()["proposals"][0]["proposal_id"] == "ep-abc123456789"


def test_http_chancellor_digest_defer_and_undefer_standalone(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    _seed_eval_proposals(tmp_path)
    (tmp_path / "harness_changes.jsonl").write_text(
        json.dumps({"id": "hc-1", "state": "pending", "summary": "Apply guard rule"}) + "\n",
        encoding="utf-8",
    )

    r = open_client.get("/audit/chancellor", params={"dry_run": "true", "limit": 10})
    assert r.status_code == 200, r.text
    digest = r.json()
    assert digest["dry_run"] is True
    assert digest["cost_estimate"]["total_usd"] >= 0.0
    ids = {c["item_id"] for c in digest["cards"]}
    assert "eval:ep-abc123456789" in ids
    assert "harness:hc-1" in ids

    defer_resp = open_client.post(
        "/audit/chancellor/defer",
        json={"item_id": "eval:ep-abc123456789", "duration": "7d", "note": "Review Friday"},
    )
    assert defer_resp.status_code == 200, defer_resp.text
    defer_body = defer_resp.json()
    assert defer_body["deferred"] is True
    # Omitting fingerprint automatically snapshots the live card's material state.
    assert defer_body["record"]["fingerprint"]["proposal_id"] == "ep-abc123456789"
    assert (tmp_path / "chancellor_deferrals.json").is_file()

    after_defer = open_client.get("/audit/chancellor").json()
    assert "eval:ep-abc123456789" not in {c["item_id"] for c in after_defer["cards"]}
    assert after_defer["deferred_count"] >= 1

    with_deferred = open_client.get("/audit/chancellor", params={"include_deferred": "true"}).json()
    card = next(c for c in with_deferred["cards"] if c["item_id"] == "eval:ep-abc123456789")
    assert card["deferred"] is True
    assert card["deferral_status"]["note"] == "Review Friday"

    clear_resp = open_client.post(
        "/audit/chancellor/defer",
        json={"item_id": "eval:ep-abc123456789", "clear": True},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["cleared"] is True

    after_clear = open_client.get("/audit/chancellor").json()
    assert "eval:ep-abc123456789" in {c["item_id"] for c in after_clear["cards"]}


def test_chancellor_fallback_reads_proposed_adrs_and_skips_symlinks(
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    adr_dir = tmp_path / "repo" / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    (adr_dir / "0000-template.md").write_text("# Template\nStatus: proposed\n", encoding="utf-8")
    (adr_dir / "0001-real.md").write_text("# Use Safe Surfaces\nStatus: proposed\n", encoding="utf-8")
    (adr_dir / "0002-accepted.md").write_text("# Already Accepted\nStatus: accepted\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# Secret\nStatus: proposed\n", encoding="utf-8")
    (adr_dir / "0003-link.md").symlink_to(outside)

    digest = governance_surfaces.get_chancellor_digest(tmp_path / "out", adr_root=tmp_path / "repo")
    adr_ids = [c["item_id"] for c in digest["cards"] if c["feed"] == "proposed_adrs"]
    assert adr_ids == ["adr:repo:docs/adr/0001-real.md"]


def test_chancellor_fallback_with_llm_requested_reports_no_llm_use(
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    """The fallback makes no LLM call, so a live-requested run must not report llm_used or a spend lane."""
    from datetime import UTC, datetime

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    cfg = _write_standing_agents_cfg(tmp_path / "agents.yaml", chancellor_cap=25.0)

    digest = governance_surfaces.get_chancellor_digest(
        tmp_path / "out",
        llm=True,
        dry_run=False,
        now=now,
        standing_config_path=cfg,
    )
    assert digest.get("llm_used") is not True
    assert "actual_cost_usd" not in digest
    assert "spend_lane" not in digest


def test_http_chancellor_defer_enforces_person_auth(
    auth_client: TestClient,
    standalone_mode: None,
    set_limits,
) -> None:
    body = {"item_id": "pr:repo#42", "duration": "3d", "note": "later"}

    # No credentials -> 401
    assert auth_client.post("/audit/chancellor/defer", json=body).status_code == 401

    # Work agent token -> 403
    work_tok = agent_tokens.add("antigravity:gemini-4-neon", "work")
    r_work = auth_client.post("/audit/chancellor/defer", json=body, headers={"X-API-Token": work_tok})
    assert r_work.status_code == 403

    # Admin agent token -> 403 (person-only decision)
    set_limits({"tokens.max_scope_by_model": {"claude-opus-5.5": "admin"}})  # an unlisted model gets no admin token
    admin_tok = agent_tokens.add("claude-code:claude-opus-5.5", "admin")
    r_admin = auth_client.post("/audit/chancellor/defer", json=body, headers={"X-API-Token": admin_tok})
    assert r_admin.status_code == 403
    assert "only a person" in r_admin.text

    # Person shared token -> 200
    r_person = auth_client.post("/audit/chancellor/defer", json=body, headers={"X-API-Token": SHARED_TOKEN})
    assert r_person.status_code == 200, r_person.text
    assert r_person.json()["deferred"] is True

    # Invalid canonical item_id -> 422
    r_bad = auth_client.post(
        "/audit/chancellor/defer",
        json={"item_id": "bad-prefix", "duration": "7d"},
        headers={"X-API-Token": SHARED_TOKEN},
    )
    assert r_bad.status_code == 422


# ── MCP tools ────────────────────────────────────────────────────────────────


def test_mcp_governance_tools_roundtrip(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    _seed_pack_loop(tmp_path)
    _seed_eval_proposals(tmp_path)

    assert mcp_server.TOOLS["agent_rankings"] == "read"
    assert mcp_server.TOOLS["chancellor_digest"] == "read"
    assert mcp_server.TOOLS["chancellor_defer"] == "write"

    err, text = _mcp_call(open_client, "agent_rankings", by="task", min_sample=1)
    assert not err, text
    parsed_rank = json.loads(text)
    assert parsed_rank["by"] == "task"
    assert parsed_rank["summary"]["total_records"] == 3

    err, text = _mcp_call(open_client, "chancellor_digest", include_deferred=False, limit=5)
    assert not err, text
    parsed_dig = json.loads(text)
    assert "eval:ep-abc123456789" in {c["item_id"] for c in parsed_dig["cards"]}

    err, text = _mcp_call(
        open_client,
        "chancellor_defer",
        item_id="eval:ep-abc123456789",
        duration="until-change",
        note="snoozed via mcp",
        fingerprint={"proposal_id": "ep-abc123456789", "blocks_count": 2},
    )
    assert not err, text
    mcp_defer = json.loads(text)
    assert mcp_defer["deferred"] is True
    assert mcp_defer["record"]["fingerprint"] == {"proposal_id": "ep-abc123456789", "blocks_count": 2}

    err, text = _mcp_call(open_client, "chancellor_digest", include_deferred=False, limit=5)
    assert not err, text
    assert "eval:ep-abc123456789" not in {c["item_id"] for c in json.loads(text)["cards"]}

    err, text = _mcp_call(open_client, "chancellor_defer", item_id="eval:ep-abc123456789", clear=True)
    assert not err, text
    assert json.loads(text)["cleared"] is True


# ── CLI subcommands ──────────────────────────────────────────────────────────


def test_cli_rankings_eval_bot_and_chancellor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    standalone_mode: None,
) -> None:
    _seed_pack_loop(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))

    # 1. ai-audit rankings --json and human output
    monkeypatch.setattr(sys, "argv", ["ai-audit", "rankings", "--by", "task_severity", "--json"])
    cli.main()
    out_rank = json.loads(capsys.readouterr().out)
    assert out_rank["summary"]["total_records"] == 3

    monkeypatch.setattr(sys, "argv", ["ai-audit", "rankings", "--by", "severity"])
    cli.main()
    assert "Rankings (severity):" in capsys.readouterr().out

    # 2. ai-audit eval-bot --dry-run --use-llm --json (never writes file in dry-run)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "eval-bot", "--dry-run", "--use-llm", "--json"])
    cli.main()
    out_eval = json.loads(capsys.readouterr().out)
    assert out_eval["dry_run"] is True
    assert out_eval["weismann_compliant"] is True
    assert out_eval["cost_estimate"]["use_llm"] is True
    assert out_eval["cost_estimate"]["estimated_usd"] > 0.0
    assert not (tmp_path / "eval_proposals.json").exists()

    # Non-dry-run persists eval_proposals.json inside output_dir
    monkeypatch.setattr(sys, "argv", ["ai-audit", "eval-bot"])
    cli.main()
    assert "eval-bot [RUN]" in capsys.readouterr().out
    assert (tmp_path / "eval_proposals.json").is_file()

    # 3. ai-audit chancellor --dry-run --json, defer, undefer, digest
    monkeypatch.setattr(sys, "argv", ["ai-audit", "chancellor", "--dry-run", "--json"])
    cli.main()
    out_ch = json.loads(capsys.readouterr().out)
    assert out_ch["dry_run"] is True
    assert "cost_estimate" in out_ch

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ai-audit",
            "chancellor",
            "defer",
            "pr:repo#99",
            "--for",
            "until-change",
            "--note",
            "wait for CI",
            "--fingerprint",
            '{"head_sha":"abc123","blocks_count":1}',
            "--json",
        ],
    )
    cli.main()
    out_def = json.loads(capsys.readouterr().out)
    assert out_def["deferred"] is True
    assert out_def["record"]["duration"] == "until-change"
    assert out_def["record"]["fingerprint"] == {"head_sha": "abc123", "blocks_count": 1}

    monkeypatch.setattr(sys, "argv", ["ai-audit", "chancellor", "undefer", "pr:repo#99", "--json"])
    cli.main()
    out_und = json.loads(capsys.readouterr().out)
    assert out_und["cleared"] is True

    monkeypatch.setattr(sys, "argv", ["ai-audit", "chancellor", "digest", "--include-deferred"])
    cli.main()
    assert "Chancellor [DIGEST]" in capsys.readouterr().out


# ── Dynamic delegation mode (mocked sibling modules) ─────────────────────────


def test_delegation_to_sibling_modules_across_http_and_cli(
    open_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: dict[str, list[dict[str, Any]]] = {
        "rankings": [],
        "eval_run": [],
        "eval_load": [],
        "chancellor_digest": [],
        "chancellor_defer": [],
        "chancellor_clear": [],
    }

    fake_rankings = types.ModuleType("auditor.rankings")

    def fake_compute_rankings(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        calls["rankings"].append({"output_dir": str(output_dir), **kwargs})
        return {
            "generated_at": "2026-12-26T00:00:00Z",
            "source": "delegated_rankings",
            "by": kwargs.get("by", "task_severity"),
            "groups": [],
            "summary": {"total_groups": 0, "total_records": 42, "total_lifecycle_usd": 1.23},
        }

    setattr(fake_rankings, "compute_rankings", fake_compute_rankings)

    fake_eval = types.ModuleType("auditor.eval_bot")

    def fake_run_eval_bot(output_dir: Any, *, dry_run: bool = False, use_llm: bool = False) -> dict[str, Any]:
        calls["eval_run"].append({"output_dir": str(output_dir), "dry_run": dry_run, "use_llm": use_llm})
        return {
            "generated_at": "2026-12-26T00:00:00Z",
            "weismann_compliant": True,
            "dry_run": dry_run,
            "cost_estimate": {"mode": "deterministic", "estimated_usd": 0.0},
            "proposal_count": 2,
            "proposals": [],
        }

    def fake_load_proposals(output_dir: Any) -> dict[str, Any]:
        calls["eval_load"].append({"output_dir": str(output_dir)})
        return {"generated_at": "2026-12-26T00:00:00Z", "weismann_compliant": True, "proposal_count": 3, "proposals": []}

    setattr(fake_eval, "run_eval_bot", fake_run_eval_bot)
    setattr(fake_eval, "load_proposals", fake_load_proposals)

    @dataclass
    class FakeDigest:
        dry_run: bool
        cards: list[dict[str, Any]]

        def to_dict(self) -> dict[str, Any]:
            return {
                "generated_at": "2026-12-26T00:00:00Z",
                "dry_run": self.dry_run,
                "prescreen_model": "claude-haiku-5-5",
                "counsel_model": "claude-opus-5-6",
                "cards": self.cards,
                "deferred_count": 0,
                "stale_dropped_count": 0,
                "feed_counts": {"needs_human_prs": len(self.cards)},
                "cost_estimate": {"total_usd": 0.05},
            }

    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> FakeDigest:
        calls["chancellor_digest"].append({"output_dir": str(output_dir), **kwargs})
        cards = [{"item_id": f"pr:repo#{i}", "feed": "needs_human_prs", "title": f"PR {i}"} for i in range(1, 6)]
        return FakeDigest(dry_run=bool(kwargs.get("dry_run")), cards=cards)

    setattr(fake_chancellor, "build_digest", fake_build_digest)

    @dataclass
    class FakeDeferral:
        item_id: str
        duration: str
        note: str
        fingerprint: dict[str, Any]

        def to_dict(self) -> dict[str, Any]:
            return {
                "item_id": self.item_id,
                "duration": self.duration,
                "note": self.note,
                "fingerprint": self.fingerprint,
                "until": None,
            }

    fake_deferrals = types.ModuleType("auditor.chancellor_deferrals")

    def fake_defer_item(
        output_dir: Any,
        *,
        item_id: str,
        duration: str = "7d",
        note: str = "",
        fingerprint: dict[str, Any] | None = None,
    ) -> FakeDeferral:
        calls["chancellor_defer"].append(
            {
                "output_dir": str(output_dir),
                "item_id": item_id,
                "duration": duration,
                "note": note,
                "fingerprint": fingerprint,
            }
        )
        return FakeDeferral(item_id=item_id, duration=duration, note=note, fingerprint=dict(fingerprint or {}))

    def fake_clear_deferral(output_dir: Any, *, item_id: str) -> bool:
        calls["chancellor_clear"].append({"output_dir": str(output_dir), "item_id": item_id})
        return True

    setattr(fake_deferrals, "defer_item", fake_defer_item)
    setattr(fake_deferrals, "clear_deferral", fake_clear_deferral)

    monkeypatch.setitem(sys.modules, "auditor.rankings", fake_rankings)
    monkeypatch.setitem(sys.modules, "auditor.eval_bot", fake_eval)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)
    monkeypatch.setitem(sys.modules, "auditor.chancellor_deferrals", fake_deferrals)

    # HTTP delegation checks
    r_rank = open_client.get("/audit/rankings", params={"by": "task", "min_sample": 5})
    assert r_rank.status_code == 200
    assert r_rank.json()["source"] == "delegated_rankings"
    assert calls["rankings"][-1]["by"] == "task"
    assert calls["rankings"][-1]["min_sample"] == 5

    r_eval = open_client.get("/audit/eval-proposals")
    assert r_eval.status_code == 200
    assert r_eval.json()["proposal_count"] == 3
    assert len(calls["eval_load"]) == 1

    r_ch = open_client.get("/audit/chancellor", params={"include_deferred": "true", "limit": 2, "dry_run": "true"})
    assert r_ch.status_code == 200
    assert len(r_ch.json()["cards"]) == 2  # limit applied on top of delegated digest
    assert calls["chancellor_digest"][-1]["include_deferred"] is True
    assert calls["chancellor_digest"][-1]["dry_run"] is True

    r_def = open_client.post(
        "/audit/chancellor/defer",
        json={
            "item_id": "pr:repo#7",
            "duration": "until-change",
            "note": "delegated",
            "fingerprint": {"head_sha": "deadbeef", "blocks_count": 3},
        },
    )
    assert r_def.status_code == 200
    assert r_def.json()["record"]["note"] == "delegated"
    assert calls["chancellor_defer"][-1]["duration"] == "until-change"
    assert calls["chancellor_defer"][-1]["fingerprint"] == {"head_sha": "deadbeef", "blocks_count": 3}

    r_clr = open_client.post("/audit/chancellor/defer", json={"item_id": "pr:repo#7", "clear": True})
    assert r_clr.status_code == 200
    assert r_clr.json()["cleared"] is True
    assert calls["chancellor_clear"][-1]["item_id"] == "pr:repo#7"

    # CLI eval-bot delegation check
    monkeypatch.setattr(sys, "argv", ["ai-audit", "eval-bot", "--dry-run", "--json"])
    cli.main()
    out_eval = json.loads(capsys.readouterr().out)
    assert out_eval["proposal_count"] == 2
    assert calls["eval_run"][-1]["dry_run"] is True


# ── Live pinned LLM callbacks, spend_ledger, and standing_agents (#2328) ─────


def _write_standing_agents_cfg(
    path: Path,
    *,
    started: str = "2026-01-01",
    until: str = "2027-06-30",
    stop_after_failures: int = 3,
    chancellor_cap: float = 25.0,
    eval_cap: float = 10.0,
    sweeper_cap: float = 0.0,
) -> Path:
    import yaml

    def _entry(cap: float) -> dict[str, Any]:
        return {
            "started": started,
            "responsibility": "Governance automation.",
            "operations": {"look_at": "Read reports.", "ask_first": "Editing config."},
            "cadence": {"every_hours": 24, "when": "daily at 09:00 UTC"},
            "key_result": {"done_when": "Reports updated.", "checked_by": "JSON reports"},
            "engagement": "Message on actionable items.",
            "term": {
                "until": until,
                "stop_after_failures": stop_after_failures,
                "spend_cap_usd": cap,
            },
        }

    cfg = {
        "agents": {
            "chancellor": _entry(chancellor_cap),
            "eval-bot": _entry(eval_cap),
            "dependency-sweeper": _entry(sweeper_cap),
        }
    }
    path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return path


def _fake_anthropic_client(replies: list[str], sent: list[dict[str, Any]]) -> Any:
    queue = list(replies)

    def _create(**kwargs: Any) -> Any:
        sent.append(dict(kwargs))
        text = queue.pop(0) if queue else "{}"
        usage = types.SimpleNamespace(
            input_tokens=400,
            output_tokens=150,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return types.SimpleNamespace(
            model=kwargs.get("model", "claude-opus-5-6"),
            content=[types.SimpleNamespace(type="text", text=text)],
            stop_reason="end_turn",
            usage=usage,
        )

    return types.SimpleNamespace(messages=types.SimpleNamespace(create=_create))


def test_resolve_pinned_models_reads_routing_yaml() -> None:
    pins = governance_surfaces.resolve_pinned_models()
    assert pins["chancellor_prescreen"].model == "claude-haiku-5-5"
    assert pins["chancellor_prescreen"].effort == "low"
    assert pins["chancellor"].model == "claude-opus-5-6"
    assert pins["chancellor"].effort == "high"


def test_http_and_mcp_chancellor_never_call_llm_or_write_files(
    open_client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from auditor import llm_client

    _seed_eval_proposals(tmp_path)

    def _forbid(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("HTTP/MCP chancellor read must never call anthropic_create")

    monkeypatch.setattr(llm_client, "anthropic_create", _forbid)

    resp = open_client.get("/audit/chancellor", params={"limit": 5})
    assert resp.status_code == 200, resp.text
    assert not (tmp_path / "chancellor_latest.json").exists()
    assert not (tmp_path / "standing_agents" / "chancellor.jsonl").exists()

    err, text = _mcp_call(open_client, "chancellor_digest", include_deferred=False, limit=5)
    assert not err, text
    assert not (tmp_path / "chancellor_latest.json").exists()
    assert not (tmp_path / "standing_agents" / "chancellor.jsonl").exists()


def test_chancellor_llm_wires_pinned_callbacks_spend_ledger_persistence_and_standing_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import SpendLedger

    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml")
    ledger = SpendLedger(tmp_path / "spend.db")
    sent: list[dict[str, Any]] = []
    fake_client = _fake_anthropic_client(
        replies=[
            '```json\n{"keep_ids": ["eval:ep-abc123456789"]}\n```',
            json.dumps(
                {
                    "cards": {
                        "eval:ep-abc123456789": {
                            "why_needed": "Pinned Opus review needed",
                            "counsel": "Approve after verifying CI stability.",
                            "options": [
                                {
                                    "id": "approve",
                                    "label": "Approve routing update",
                                    "tradeoffs": "Lowers cost per resolve.",
                                    "recommended": True,
                                    "action": "Update config/routing.yaml",
                                }
                            ],
                        }
                    }
                }
            ),
        ],
        sent=sent,
    )

    received: dict[str, Any] = {}
    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        received.update(kwargs)
        pre_out = kwargs["prescreen_complete"](kwargs["prescreen_model"], "prescreen prompt")
        counsel_out = kwargs["llm_complete"](kwargs["counsel_model"], "counsel prompt")
        assert json.loads(pre_out)["keep_ids"] == ["eval:ep-abc123456789"]
        counsel_card = json.loads(counsel_out)["cards"]["eval:ep-abc123456789"]
        return {
            "generated_at": "2026-06-01T09:30:00Z",
            "dry_run": False,
            "prescreen_model": kwargs["prescreen_model"],
            "counsel_model": kwargs["counsel_model"],
            "cards": [
                {
                    "item_id": "eval:ep-abc123456789",
                    "feed": "eval_proposals",
                    "title": "Promote challenger",
                    "why_needed": counsel_card["why_needed"],
                    "counsel": counsel_card["counsel"],
                    "deferred": False,
                }
            ],
            "deferred_count": 0,
            "stale_dropped_count": 0,
            "feed_counts": {"eval_proposals": 1},
            "cost_estimate": {"total_usd": 0.02},
        }

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    digest = governance_surfaces.get_chancellor_digest(
        tmp_path,
        limit=10,
        dry_run=False,
        llm=True,
        persist=True,
        record_run=True,
        now=now,
        standing_config_path=cfg_path,
        llm_client=fake_client,
        ledger=ledger,
    )

    assert received["prescreen_model"] == "claude-haiku-5-5"
    assert received["counsel_model"] == "claude-opus-5-6"
    assert len(sent) == 2
    assert sent[0]["model"] == "claude-haiku-5-5"
    assert sent[0]["output_config"] == {"effort": "low"}
    assert sent[1]["model"] == "claude-opus-5-6"
    assert sent[1]["output_config"] == {"effort": "high"}
    assert digest["llm_used"] is True
    assert digest["actual_cost_usd"] > 0.0
    assert ledger.spent("conductor") == pytest.approx(digest["actual_cost_usd"], abs=1e-5)

    latest_path = tmp_path / "chancellor_latest.json"
    assert latest_path.is_file()
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    assert latest["cards"][0]["why_needed"] == "Pinned Opus review needed"

    agent = standing_agents.get("chancellor", cfg_path)
    recorded = standing_agents.runs(agent, tmp_path)
    assert len(recorded) == 1
    assert recorded[0]["outcome"] == "messaged"
    assert recorded[0]["cost_usd"] == pytest.approx(digest["actual_cost_usd"], abs=1e-5)


def test_chancellor_standing_agent_stops_before_spending_on_failures_expiry_or_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from auditor import standing_agents

    base_now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)

    # 1. Stopped after 3 consecutive failures
    out_fail = tmp_path / "fail_case"
    cfg_fail = _write_standing_agents_cfg(tmp_path / "agents_fail.yaml", stop_after_failures=3)
    for idx in range(3):
        standing_agents.record(
            "chancellor",
            out_fail,
            outcome="failed",
            note=f"boom {idx}",
            now=base_now + timedelta(hours=idx),
            path=cfg_fail,
        )

    sent: list[dict[str, Any]] = []
    client = _fake_anthropic_client(["{}"], sent)
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="stopped"):
        governance_surfaces.get_chancellor_digest(
            out_fail,
            llm=True,
            dry_run=False,
            now=base_now + timedelta(hours=4),
            standing_config_path=cfg_fail,
            llm_client=client,
        )
    assert sent == []

    # 2. Term expired
    out_exp = tmp_path / "exp_case"
    cfg_exp = _write_standing_agents_cfg(tmp_path / "agents_exp.yaml", until="2026-05-01")
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="expired"):
        governance_surfaces.get_chancellor_digest(
            out_exp,
            llm=True,
            dry_run=False,
            now=base_now,
            standing_config_path=cfg_exp,
            llm_client=client,
        )
    assert sent == []

    # 3. Spend cap exhausted
    out_cap = tmp_path / "cap_case"
    cfg_cap = _write_standing_agents_cfg(tmp_path / "agents_cap.yaml", chancellor_cap=1.0)
    standing_agents.record(
        "chancellor",
        out_cap,
        outcome="quiet",
        note="used cap",
        cost_usd=1.0,
        now=base_now,
        path=cfg_cap,
    )
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="spend cap"):
        governance_surfaces.get_chancellor_digest(
            out_cap,
            llm=True,
            dry_run=False,
            now=base_now + timedelta(hours=1),
            standing_config_path=cfg_cap,
            llm_client=client,
        )
    assert sent == []

    # 4. Unknown spend lane is refused before any API call
    out_lane = tmp_path / "lane_case"
    cfg_ok = _write_standing_agents_cfg(tmp_path / "agents_ok.yaml")
    with pytest.raises(ValueError, match="unknown spend_ledger lane"):
        governance_surfaces.get_chancellor_digest(
            out_lane,
            llm=True,
            dry_run=False,
            now=base_now,
            standing_config_path=cfg_ok,
            spend_lane="nonexistent_lane",
            llm_client=client,
        )
    assert sent == []


def test_chancellor_waiting_standing_agent_runs_cleanly_pre_start_and_records_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    standalone_mode: None,
) -> None:
    from datetime import UTC, datetime

    from auditor import standing_agents

    # Waiting (started in the future, like 2027-01-01 in config/agents.yaml) must NOT fail CLI runs
    cfg_wait = _write_standing_agents_cfg(tmp_path / "agents_wait.yaml", started="2027-01-01", until="2027-06-30")
    pre_start = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
    digest = governance_surfaces.get_chancellor_digest(
        tmp_path,
        dry_run=False,
        llm=False,
        persist=True,
        record_run=True,
        now=pre_start,
        standing_config_path=cfg_wait,
        adr_root=tmp_path / "no_adrs",
    )
    assert (tmp_path / "chancellor_latest.json").is_file()
    assert digest["standing_agent_record"]["recorded"] is False
    assert digest["standing_agent_record"]["reason"] == "waiting"

    # Active run with 0 cards records "quiet"; runtime failure records "failed"
    cfg_active = _write_standing_agents_cfg(tmp_path / "agents_active.yaml")
    active_now = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
    out_active = tmp_path / "active_out"
    quiet_dig = governance_surfaces.get_chancellor_digest(
        out_active,
        dry_run=False,
        llm=False,
        persist=True,
        record_run=True,
        now=active_now,
        standing_config_path=cfg_active,
        adr_root=tmp_path / "no_adrs",
    )
    assert quiet_dig["standing_agent_record"]["outcome"] == "quiet"

    bad_chancellor = types.ModuleType("auditor.chancellor")

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("forge offline")

    setattr(bad_chancellor, "build_digest", _boom)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", bad_chancellor)

    with pytest.raises(RuntimeError, match="forge offline"):
        governance_surfaces.get_chancellor_digest(
            out_active,
            dry_run=False,
            llm=False,
            record_run=True,
            now=active_now,
            standing_config_path=cfg_active,
        )
    rows = standing_agents.runs(standing_agents.get("chancellor", cfg_active), out_active)
    assert [r["outcome"] for r in rows] == ["quiet", "failed"]
    assert "forge offline" in rows[-1]["note"]


def test_eval_bot_llm_narrative_spend_ledger_and_standing_agent(
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import SpendLedger

    _seed_pack_loop(tmp_path)
    _seed_eval_proposals(tmp_path)
    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml")
    ledger = SpendLedger(tmp_path / "spend.db")
    sent: list[dict[str, Any]] = []
    client = _fake_anthropic_client(["Executive summary: promote gemini-4-neon after human sign-off."], sent)
    now = datetime(2026, 6, 1, 9, 0, tzinfo=UTC)

    payload = governance_surfaces.run_eval_bot_surface(
        tmp_path,
        dry_run=False,
        use_llm=True,
        record_run=True,
        now=now,
        standing_config_path=cfg_path,
        llm_client=client,
        ledger=ledger,
    )
    assert payload["weismann_compliant"] is True
    assert "promote gemini-4-neon" in payload["llm_narrative"]
    assert payload["actual_cost_usd"] > 0.0
    assert ledger.spent("conductor") == pytest.approx(payload["actual_cost_usd"], abs=1e-5)
    assert len(sent) == 1
    assert sent[0]["model"] == "claude-sonnet-5-6"

    persisted = json.loads((tmp_path / "eval_proposals.json").read_text(encoding="utf-8"))
    assert persisted["llm_narrative"] == payload["llm_narrative"]

    rows = standing_agents.runs(standing_agents.get("eval-bot", cfg_path), tmp_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "messaged"
    assert rows[0]["cost_usd"] == pytest.approx(payload["actual_cost_usd"], abs=1e-5)

    # Exhausted eval-bot cap (already spent > $0.00) refuses as stopped before spending
    cfg_zero = _write_standing_agents_cfg(tmp_path / "agents_zero.yaml", eval_cap=0.0)
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="stopped"):
        governance_surfaces.run_eval_bot_surface(
            tmp_path,
            dry_run=False,
            use_llm=True,
            record_run=True,
            now=now,
            standing_config_path=cfg_zero,
            llm_client=client,
            ledger=ledger,
        )
    # Fresh output_dir with $0.00 cap refuses paid LLM calls before spending
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="paid LLM calls are forbidden"):
        governance_surfaces.run_eval_bot_surface(
            tmp_path / "zero_out",
            dry_run=False,
            use_llm=True,
            record_run=True,
            now=now,
            standing_config_path=cfg_zero,
            llm_client=client,
            ledger=ledger,
        )
    assert len(sent) == 1


@pytest.mark.parametrize("registry", ["missing file", "agent not listed"])
def test_paid_llm_run_refused_when_standing_agent_is_unregistered(
    tmp_path: Path,
    standalone_mode: None,
    registry: str,
) -> None:
    """No registry entry means no spend cap to check, so a paid run refuses before its first call."""
    from auditor.spend_ledger import SpendLedger

    _seed_pack_loop(tmp_path)
    _seed_eval_proposals(tmp_path)
    cfg = tmp_path / "agents.yaml"
    if registry == "agent not listed":
        cfg.write_text("agents: {}\n", encoding="utf-8")
    ledger = SpendLedger(tmp_path / "spend.db")
    sent: list[dict[str, Any]] = []
    client = _fake_anthropic_client(["Executive summary."], sent)

    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="'eval-bot' is not registered"):
        governance_surfaces.run_eval_bot_surface(
            tmp_path, use_llm=True, standing_config_path=cfg, llm_client=client, ledger=ledger,
        )
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="'chancellor' is not registered"):
        governance_surfaces.get_chancellor_digest(
            tmp_path, llm=True, standing_config_path=cfg, llm_client=client, ledger=ledger,
        )
    assert sent == []

    # A run that spends nothing still works without a registry entry; it is just not recorded.
    free = governance_surfaces.run_eval_bot_surface(tmp_path, record_run=True, standing_config_path=cfg)
    assert free["standing_agent_record"]["reason"] == "unregistered"


def test_dependency_sweeper_deterministic_pass_and_module_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import UTC, datetime

    from auditor import dev_blocked, standing_agents, unblock, waiting_pr

    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml")
    now = datetime(2026, 6, 1, 10, 10, tzinfo=UTC)

    def _fake_selection(out: Any, *, states: tuple[str, ...] = (), **kwargs: Any) -> list[dict[str, Any]]:
        if dev_blocked.STATE in states:
            return [{"url": "https://github.com/smk762/repo/pull/11", "head": "abc123"}]
        if waiting_pr.STATE in states:
            return [{"url": "https://github.com/smk762/repo/pull/12", "head": "def456"}]
        return []

    monkeypatch.setattr(unblock, "selection", _fake_selection)
    monkeypatch.setattr(
        dev_blocked,
        "release",
        lambda out, items, **kw: {items[0]["url"]: "clear: dev green"},
    )
    monkeypatch.setattr(
        waiting_pr,
        "release",
        lambda out, items, **kw: {items[0]["url"]: "wait: #9 still open"},
    )

    rep = governance_surfaces.run_dependency_sweeper(
        tmp_path,
        dry_run=False,
        record_run=True,
        now=now,
        standing_config_path=cfg_path,
    )
    assert rep["cost_usd"] == 0.0
    assert rep["released_count"] == 1
    assert rep["standing_agent_record"]["outcome"] == "messaged"

    rows = standing_agents.runs(standing_agents.get("dependency-sweeper", cfg_path), tmp_path)
    assert len(rows) == 1 and rows[0]["cost_usd"] == 0.0

    # Dry-run via module CLI entrypoint prints JSON without recording
    rc = governance_surfaces.main(["dependency-sweep", "--dry-run", "--json", "--output-dir", str(tmp_path)])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["dry_run"] is True
    assert cli_out["cost_usd"] == 0.0
    assert cli_out["blocked_by_dev_parked"] == ["https://github.com/smk762/repo/pull/11"]
    assert cli_out["waiting_for_pr_parked"] == ["https://github.com/smk762/repo/pull/12"]


def test_dependency_sweeper_preserves_sweep_error_when_failure_recording_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from datetime import UTC, datetime

    from auditor import dev_blocked, governance_surfaces, unblock, waiting_pr

    monkeypatch.setattr(governance_surfaces, "check_standing_agent_runnable", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        unblock,
        "selection",
        lambda *args, **kwargs: [{"url": "https://github.com/org/repo/pull/1", "head": "abc123"}],
    )
    original_error = ValueError("sweep failed")
    monkeypatch.setattr(dev_blocked, "release", lambda *args, **kwargs: (_ for _ in ()).throw(original_error))
    monkeypatch.setattr(waiting_pr, "release", lambda *args, **kwargs: {})

    def fail_recording(*args: Any, **kwargs: Any) -> None:
        raise OSError("recording unavailable")

    monkeypatch.setattr(governance_surfaces, "record_standing_agent_run", fail_recording)

    with caplog.at_level("WARNING"):
        with pytest.raises(ValueError, match="sweep failed") as raised:
            governance_surfaces.run_dependency_sweeper(
                tmp_path,
                record_run=True,
                now=datetime(2026, 6, 1, 10, 10, tzinfo=UTC),
            )

    assert raised.value is original_error
    assert "failed to record dependency sweep failure" in caplog.text
    assert "recording unavailable" in caplog.text


def test_dependency_sweeper_checks_runnable_when_record_run_is_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from auditor import dev_blocked, governance_surfaces, unblock, waiting_pr

    checked: list[tuple[str, bool]] = []

    def fake_check(agent_id: str, output_dir: Path, *, require_llm_budget: bool, **kwargs: Any) -> None:
        checked.append((agent_id, require_llm_budget))
        raise RuntimeError("standing agent disabled")

    monkeypatch.setattr(governance_surfaces, "check_standing_agent_runnable", fake_check)
    monkeypatch.setattr(unblock, "selection", lambda *args, **kwargs: [])
    monkeypatch.setattr(dev_blocked, "release", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not release")))
    monkeypatch.setattr(waiting_pr, "release", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("should not release")))

    with pytest.raises(RuntimeError, match="standing agent disabled"):
        governance_surfaces.run_dependency_sweeper(
            tmp_path,
            dry_run=False,
            record_run=False,
            now=datetime(2026, 6, 1, 10, 10, tzinfo=UTC),
        )

    assert checked == [(governance_surfaces.DEPENDENCY_SWEEPER_AGENT_ID, False)]


def test_chancellor_records_failed_and_stage1_cost_on_direct_exception_api_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An SDK error inheriting directly from Exception (like anthropic.APIError) records failed + Stage 1 cost."""
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import SpendLedger

    class FakeApiError(Exception):
        pass

    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml")
    ledger = SpendLedger(tmp_path / "spend.db")
    call_count = 0

    def _create(**kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            usage = types.SimpleNamespace(
                input_tokens=500,
                output_tokens=100,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
            return types.SimpleNamespace(
                model=kwargs["model"],
                content=[types.SimpleNamespace(type="text", text='{"keep_ids": ["eval:ep-1"]}')],
                stop_reason="end_turn",
                usage=usage,
            )
        raise FakeApiError("429 rate limited")

    client = types.SimpleNamespace(messages=types.SimpleNamespace(create=_create))
    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["prescreen_complete"](kwargs["prescreen_model"], "prescreen prompt")
        kwargs["llm_complete"](kwargs["counsel_model"], "counsel prompt")
        return {"cards": []}

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    with pytest.raises(FakeApiError, match="429 rate limited"):
        governance_surfaces.get_chancellor_digest(
            tmp_path,
            llm=True,
            dry_run=False,
            record_run=True,
            now=now,
            standing_config_path=cfg_path,
            llm_client=client,
            ledger=ledger,
        )

    rows = standing_agents.runs(standing_agents.get("chancellor", cfg_path), tmp_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert "FakeApiError" in rows[0]["note"]
    assert rows[0]["cost_usd"] > 0.0
    assert rows[0]["cost_usd"] == pytest.approx(ledger.spent("conductor"), abs=1e-5)


def test_chancellor_stage1_spend_exhausting_cap_records_cost_and_stops_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-run StandingAgentRefusedError after Stage 1 spend records Stage 1 cost and transitions agent to stopped."""
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import SpendLedger

    assert issubclass(governance_surfaces.StandingAgentRefusedError, RuntimeError)
    assert not issubclass(governance_surfaces.StandingAgentRefusedError, ValueError)

    # Cap tiny enough that one prescreen call (100k in / 20k out on Haiku = $0.02) exceeds remaining_cap ($0.01)
    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml", chancellor_cap=0.01)
    ledger = SpendLedger(tmp_path / "spend.db")
    sent: list[dict[str, Any]] = []

    def _big_prescreen_create(**kwargs: Any) -> Any:
        sent.append(dict(kwargs))
        usage = types.SimpleNamespace(
            input_tokens=100_000,
            output_tokens=20_000,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return types.SimpleNamespace(
            model=kwargs.get("model", "claude-haiku-5-5"),
            content=[types.SimpleNamespace(type="text", text='{"keep_ids": ["eval:ep-1"]}')],
            stop_reason="end_turn",
            usage=usage,
        )

    client = types.SimpleNamespace(messages=types.SimpleNamespace(create=_big_prescreen_create))

    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["prescreen_complete"](kwargs["prescreen_model"], "prescreen prompt")
        kwargs["llm_complete"](kwargs["counsel_model"], "counsel prompt")
        return {"cards": []}

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="counsel refused"):
        governance_surfaces.get_chancellor_digest(
            tmp_path,
            llm=True,
            dry_run=False,
            record_run=True,
            now=now,
            standing_config_path=cfg_path,
            llm_client=client,
            ledger=ledger,
        )

    # Only Stage 1 fired; Stage 2 was refused before hitting the API
    assert len(sent) == 1
    agent = standing_agents.get("chancellor", cfg_path)
    rows = standing_agents.runs(agent, tmp_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["cost_usd"] > 0.01
    st = standing_agents.state(agent, tmp_path, now=now)
    assert st.status == "stopped"


def test_chancellor_injected_completion_callbacks_are_metered_against_spend_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Public prescreen_complete/llm_complete overrides must still reduce the standing-agent cap.

    Without metering, actual_cost_usd and the failure-path record stay 0, so a later live run is
    allowed past the budget.
    """
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import cost_usd

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    pins = governance_surfaces.resolve_pinned_models()
    pre_model = pins["chancellor_prescreen"].model
    counsel_model = pins["chancellor"].model
    prompt = "prescreen prompt"
    counsel_prompt = "counsel prompt"
    counsel_text = "counsel answer"
    blob = "p" * 100_000
    pre_usd = round(
        cost_usd(
            pre_model,
            max(1, (len(prompt) + 3) // 4),
            max(1, (len(blob) + 3) // 4),
        ),
        6,
    )
    counsel_usd = round(
        cost_usd(
            counsel_model,
            max(1, (len(counsel_prompt) + 3) // 4),
            max(1, (len(counsel_text) + 3) // 4),
        ),
        6,
    )
    assert pre_usd > 0.001

    cfg_ok = _write_standing_agents_cfg(tmp_path / "agents_ok.yaml", chancellor_cap=25.0)
    calls: list[str] = []

    def prescreen(model: str, prompt_text: str) -> str:
        calls.append(model)
        return blob

    def counsel(model: str, prompt_text: str) -> str:
        calls.append(model)
        return "counsel answer"

    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        pre_text = kwargs["prescreen_complete"](kwargs["prescreen_model"], prompt)
        got_counsel = kwargs["llm_complete"](kwargs["counsel_model"], counsel_prompt)
        assert pre_text == blob
        assert got_counsel == counsel_text
        return {"cards": [{"item_id": "eval:ep-1", "deferred": False}], "deferred_count": 0}

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    digest = governance_surfaces.get_chancellor_digest(
        tmp_path / "ok",
        llm=True,
        dry_run=False,
        record_run=True,
        now=now,
        standing_config_path=cfg_ok,
        prescreen_complete=prescreen,
        llm_complete=counsel,
    )
    assert calls == [pre_model, counsel_model]
    assert digest["llm_used"] is True
    assert digest["actual_cost_usd"] > 0.0
    assert digest["actual_cost_usd"] == pytest.approx(round(pre_usd + counsel_usd, 6), abs=1e-6)
    assert digest["standing_agent_record"]["cost_usd"] == pytest.approx(digest["actual_cost_usd"], abs=1e-6)

    # Stage 1 of an injected callback that spends through the remaining cap must stop Stage 2 and
    # record that spend on the failure path, so the next run is refused.
    cfg_cap = _write_standing_agents_cfg(tmp_path / "agents_cap.yaml", chancellor_cap=0.001)
    counsel_calls: list[str] = []

    def capped_prescreen(model: str, prompt_text: str) -> str:
        return blob

    def capped_counsel(model: str, prompt_text: str) -> str:
        counsel_calls.append(model)
        return "should not run"

    out_cap = tmp_path / "cap"
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="counsel refused"):
        governance_surfaces.get_chancellor_digest(
            out_cap,
            llm=True,
            dry_run=False,
            record_run=True,
            now=now,
            standing_config_path=cfg_cap,
            prescreen_complete=capped_prescreen,
            llm_complete=capped_counsel,
        )
    assert counsel_calls == []
    agent = standing_agents.get("chancellor", cfg_cap)
    rows = standing_agents.runs(agent, out_cap)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["cost_usd"] > 0.001
    assert rows[0]["cost_usd"] == pytest.approx(pre_usd, abs=1e-5)

    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="cap"):
        governance_surfaces.get_chancellor_digest(
            out_cap,
            llm=True,
            dry_run=False,
            record_run=True,
            now=now,
            standing_config_path=cfg_cap,
            prescreen_complete=capped_prescreen,
            llm_complete=capped_counsel,
        )


def test_injected_completion_failure_still_records_prompt_spend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from auditor import standing_agents
    from auditor.spend_ledger import cost_usd

    prompt = "a prompt that was sent"
    pins = governance_surfaces.resolve_pinned_models()
    model = pins["chancellor_prescreen"].model
    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml", chancellor_cap=25.0)
    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Path, **kwargs: Any) -> dict[str, Any]:
        kwargs["prescreen_complete"](kwargs["prescreen_model"], prompt)
        raise AssertionError("the failing callback should have raised")

    def billed_then_fails(model_name: str, prompt_text: str) -> str:
        raise TimeoutError("provider timed out after billing")

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    with pytest.raises(TimeoutError, match="after billing"):
        governance_surfaces.get_chancellor_digest(
            tmp_path / "out",
            llm=True,
            record_run=True,
            now=datetime(2026, 6, 1, 9, 30, tzinfo=UTC),
            standing_config_path=cfg_path,
            prescreen_complete=billed_then_fails,
        )

    rows = standing_agents.runs(standing_agents.get("chancellor", cfg_path), tmp_path / "out")
    assert rows[0]["cost_usd"] == pytest.approx(
        cost_usd(model, max(1, (len(prompt) + 3) // 4), 0), abs=1e-6
    )
    assert rows[0]["cost_usd"] > 0.0


def test_dependency_sweeper_clears_dev_red_on_released_prs_and_keeps_wait_prs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    from auditor import dev_blocked, pack_loop, unblock, waiting_pr

    released_url = "https://github.com/smk762/repo/pull/21"
    waiting_url = "https://github.com/smk762/repo/pull/22"
    prs_dir = tmp_path / pack_loop.REPORT_DIR
    prs_dir.mkdir(parents=True, exist_ok=True)
    prs_file = prs_dir / pack_loop.PRS_NAME
    prs_file.write_text(
        json.dumps(
            {
                released_url: {"repo": "repo", "state": "open", "dev_red": ["pytest"]},
                waiting_url: {"repo": "repo", "state": "open", "dev_red": ["ruff"]},
            }
        ),
        encoding="utf-8",
    )

    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml")
    now = datetime(2026, 6, 1, 10, 10, tzinfo=UTC)

    def _fake_selection(out: Any, *, states: tuple[str, ...] = (), **kwargs: Any) -> list[dict[str, Any]]:
        if dev_blocked.STATE in states:
            return [
                {"url": released_url, "head": "aaa111"},
                {"url": waiting_url, "head": "bbb222"},
            ]
        return []

    monkeypatch.setattr(unblock, "selection", _fake_selection)
    monkeypatch.setattr(
        dev_blocked,
        "release",
        lambda out, items, **kw: {
            released_url: "merge: dev passed pytest",
            waiting_url: "wait: ruff still red on dev",
        },
    )
    monkeypatch.setattr(waiting_pr, "release", lambda out, items, **kw: {})

    rep = governance_surfaces.run_dependency_sweeper(
        tmp_path,
        dry_run=False,
        record_run=True,
        now=now,
        standing_config_path=cfg_path,
    )
    assert rep["released_count"] == 1

    updated = json.loads(prs_file.read_text(encoding="utf-8"))
    assert updated[released_url]["dev_red"] == []
    assert updated[waiting_url]["dev_red"] == ["ruff"]


def test_chancellor_defer_route_parses_string_rethink_suggested(
    open_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        governance_surfaces,
        "get_chancellor_digest",
        lambda *args, **kwargs: {
            "cards": [{"item_id": "harness:hc-1", "rethink_suggested": "false"}]
        },
    )

    response = open_client.post(
        "/audit/chancellor/defer",
        json={"item_id": "harness:hc-1", "duration": "7d"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["record"]["fingerprint"]["rethink_suggested"] is False


def _defer_hash(tmp_path: Path, fingerprint: dict[str, Any]) -> str:
    result = governance_surfaces.apply_chancellor_deferral(
        tmp_path,
        item_id="pr:repo#41",
        duration="until-change",
        fingerprint=fingerprint,
    )
    return str(result["record"]["fingerprint_hash"])


def test_standalone_deferral_set_fingerprint_digest_matches_sorted_list(
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    """A set (or frozenset) must hash like its sorted list, not str(set), which follows hash seed."""
    raw = {
        "labels": {"touches-auth", "needs-human"},
        "also": frozenset({"z", "a"}),
        "nested": [{"tags": {"b", "a"}}],
        "empty": set(),
    }
    canonical = {
        "labels": ["needs-human", "touches-auth"],
        "also": ["a", "z"],
        "nested": [{"tags": ["a", "b"]}],
        "empty": [],
    }
    flipped = {
        "labels": {"needs-human", "touches-auth"},
        "also": frozenset({"a", "z"}),
        "nested": [{"tags": {"a", "b"}}],
        "empty": frozenset(),
    }
    assert _defer_hash(tmp_path / "raw", raw) == _defer_hash(tmp_path / "list", canonical)
    assert _defer_hash(tmp_path / "flipped", flipped) == _defer_hash(tmp_path / "list2", canonical)


def test_standalone_deferral_rejects_run_specific_fingerprint_object(
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    """default=str would hash '<Bare object at 0x...>', which changes every run."""

    class Bare:
        pass

    with pytest.raises(TypeError, match="no stable JSON form"):
        governance_surfaces.apply_chancellor_deferral(
            tmp_path,
            item_id="pr:repo#42",
            fingerprint={"marker": Bare()},
        )


def test_http_rankings_does_not_double_count_cleanup_spend(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    loop_dir = tmp_path / "pack_loop"
    loop_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "pack_id": "pack-dup",
            "agent": "fix-loop:claude-sonnet-5-5",
            "model": "claude-sonnet-5-5",
            "task_type": "bug_security",
            "severity": "HIGH",
            "outcome": "failed",
            "cost_usd": 0.20,
            "pr_url": "https://github.com/acme/demo/pull/7",
            "started_at": "2026-12-20T00:00:00+00:00",
        },
        {
            "pack_id": "pack-dup",
            "agent": "fix-loop:claude-sonnet-5-5",
            "model": "claude-sonnet-5-5",
            "task_type": "bug_security",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.30,
            "pr_url": "https://github.com/acme/demo/pull/7",
            "started_at": "2026-12-21T00:00:00+00:00",
        },
    ]
    (loop_dir / "2026-12-21.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    ci_row = {
        "pack_id": "pack-dup",
        "pr_url": "https://github.com/acme/demo/pull/7",
        "session_kind": "ci",
        "cost_usd": 0.15,
    }
    (loop_dir / "ci-2026-12-21.jsonl").write_text(json.dumps(ci_row) + "\n", encoding="utf-8")

    r = open_client.get("/audit/rankings")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"]["total_cleanup_usd"] == pytest.approx(0.15, abs=1e-4)


def test_check_standing_agent_runnable_fails_closed_when_llm_budget_required(tmp_path: Path) -> None:
    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="could not be resolved"):
        governance_surfaces.check_standing_agent_runnable(
            "nonexistent-agent-id",
            tmp_path,
            require_llm_budget=True,
        )
    assert governance_surfaces.check_standing_agent_runnable(
        "nonexistent-agent-id",
        tmp_path,
        require_llm_budget=False,
    ) == (None, None)


def test_chancellor_injected_completion_preserves_other_bucket_spend_against_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
    cfg_cap = _write_standing_agents_cfg(tmp_path / "agents_cap.yaml", chancellor_cap=0.005)

    seeded_costs: dict[str, float] = {
        "prescreen_usd": 0.0,
        "counsel_usd": 0.0,
        "other_usd": 0.004,
        "total_usd": 0.004,
    }
    monkeypatch.setattr(
        governance_surfaces,
        "build_chancellor_llm_callbacks",
        lambda **kwargs: (lambda _m, _p: "", lambda _m, _p: "", seeded_costs),
    )

    counsel_calls: list[str] = []

    def prescreen(model: str, prompt_text: str) -> tuple[str, float]:
        return "ok", 0.002

    def counsel(model: str, prompt_text: str) -> tuple[str, float]:
        counsel_calls.append(model)
        return "should not run", 0.001

    fake_chancellor = types.ModuleType("auditor.chancellor")

    def fake_build_digest(output_dir: Any, **kwargs: Any) -> dict[str, Any]:
        kwargs["prescreen_complete"](kwargs["prescreen_model"], "prescreen prompt")
        kwargs["llm_complete"](kwargs["counsel_model"], "counsel prompt")
        return {"cards": [], "deferred_count": 0}

    setattr(fake_chancellor, "build_digest", fake_build_digest)
    monkeypatch.setitem(sys.modules, "auditor.chancellor", fake_chancellor)

    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="counsel refused"):
        governance_surfaces.get_chancellor_digest(
            tmp_path / "out",
            llm=True,
            dry_run=False,
            record_run=True,
            now=now,
            standing_config_path=cfg_cap,
            prescreen_complete=prescreen,
            llm_complete=counsel,
        )

    assert counsel_calls == []
    assert seeded_costs["prescreen_usd"] == pytest.approx(0.002, abs=1e-6)
    assert seeded_costs["total_usd"] == pytest.approx(0.006, abs=1e-6)


def test_classify_task_type_snake_case_boundaries(
    open_client: TestClient,
    tmp_path: Path,
    standalone_mode: None,
) -> None:
    loop_dir = tmp_path / "pack_loop"
    loop_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "pack_id": "p-1",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "legacy_module_cycle",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:00:00Z",
        },
        {
            "pack_id": "p-2",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "module_cycle_v2",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:01:00Z",
        },
        {
            "pack_id": "p-3",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "old_duplicate_helper",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:02:00Z",
        },
        {
            "pack_id": "p-4",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "dedupe_cleanup",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:03:00Z",
        },
        {
            "pack_id": "p-5",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "suite_layer_violation",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:04:00Z",
        },
        {
            "pack_id": "p-6",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "layer_violation_check",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:05:00Z",
        },
        {
            "pack_id": "p-7",
            "agent": "claude-code:claude-sonnet-5.6",
            "model": "claude-sonnet-5-6",
            "kind": "recycle",
            "severity": "HIGH",
            "outcome": "resolved",
            "cost_usd": 0.10,
            "started_at": "2026-12-20T10:06:00Z",
        },
    ]
    (loop_dir / "2026-12-20.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n",
        encoding="utf-8",
    )

    r = open_client.get("/audit/rankings")
    assert r.status_code == 200, r.text
    groups = {g["key"]: g for g in r.json()["groups"]}
    assert set(groups) == {
        "module_cycle|HIGH",
        "cortex_dedupe|HIGH",
        "architecture|HIGH",
        "bug_security|HIGH",
    }
    assert {
        key: sum(model["n_total"] for model in group["ranked_models"])
        for key, group in groups.items()
    } == {
        "module_cycle|HIGH": 2,
        "cortex_dedupe|HIGH": 2,
        "architecture|HIGH": 2,
        "bug_security|HIGH": 1,
    }


@pytest.mark.parametrize("require_llm_budget", [False, True])
def test_check_standing_agent_runnable_refuses_registered_agent_with_unresolved_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    require_llm_budget: bool,
) -> None:
    from auditor import standing_agents

    cfg_path = _write_standing_agents_cfg(tmp_path / "agents.yaml", chancellor_cap=5.0)
    monkeypatch.setattr(standing_agents, "state", lambda *a, **kw: None)

    with pytest.raises(governance_surfaces.StandingAgentRefusedError, match="state could not be resolved") as exc_info:
        governance_surfaces.check_standing_agent_runnable(
            "chancellor",
            tmp_path,
            require_llm_budget=require_llm_budget,
            config_path=cfg_path,
        )
    assert "not registered" not in str(exc_info.value)


def test_load_optional_module_returns_none_when_parent_package_missing(tmp_path: Path, monkeypatch) -> None:
    import importlib

    real_import = importlib.import_module

    def fake_import(name: str, *a, **k):
        if name == "auditor.eval_bot":
            raise ModuleNotFoundError("No module named 'auditor'", name="auditor")
        return real_import(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    res = governance_surfaces.get_eval_proposals(tmp_path)
    assert isinstance(res, dict)


MALFORMED_BOUNDS = [{"since": "not-a-date"}, {"until": "2024-13-01"}, {"since": "2026-12-01", "until": "last week"}]


@pytest.mark.parametrize("bounds", MALFORMED_BOUNDS)
def test_a_malformed_ranking_bound_is_refused_by_the_route_and_the_cli(
        open_client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bounds: dict[str, str]) -> None:
    """Through the installed ``auditor.rankings``: ignored, a bad bound ranked every record as if in the window."""
    _seed_pack_loop(tmp_path)
    bad = "until" if "until" in bounds else "since"
    response = open_client.get("/audit/rankings", params=bounds)
    assert response.status_code == 422, response.text
    assert f"{bad} must be an ISO date" in response.json()["detail"]

    monkeypatch.setattr(sys, "argv", ["ai-audit", "rankings", *(x for k, v in bounds.items() for x in (f"--{k}", v))])
    with pytest.raises(SystemExit, match=f"{bad} must be an ISO date"):
        cli.main()


@pytest.mark.parametrize("bounds", MALFORMED_BOUNDS)
def test_a_malformed_ranking_bound_is_refused_without_the_rankings_module(
        tmp_path: Path, standalone_mode: None, bounds: dict[str, str]) -> None:
    _seed_pack_loop(tmp_path)
    with pytest.raises(ValueError, match="must be an ISO date"):
        governance_surfaces.get_rankings(tmp_path, **bounds)


@pytest.mark.parametrize(("bounds", "records"), [
    ({}, 3), ({"since": "", "until": ""}, 3), ({"since": "2026-12-20"}, 3), ({"since": "2026-12-21T00:00:00Z"}, 2),
    ({"since": "2026-12-20", "until": "2026-12-20"}, 1)])
def test_a_readable_ranking_bound_still_filters(
        open_client: TestClient, tmp_path: Path, bounds: dict[str, str], records: int) -> None:
    _seed_pack_loop(tmp_path)
    response = open_client.get("/audit/rankings", params=bounds)
    assert response.status_code == 200, response.text
    assert response.json()["summary"]["total_records"] == records
