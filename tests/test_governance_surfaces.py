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
from auditor import agent_tokens, audit_api, governance_surfaces, mcp_server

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
    with TestClient(audit_api.app) as client:
        yield client


@pytest.fixture
def auth_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", SHARED_TOKEN)
    monkeypatch.delenv("AI_AUDIT_AUTH_OPEN", raising=False)
    with TestClient(audit_api.app) as client:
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
        for r in audit_api.app.routes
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


def test_http_chancellor_defer_enforces_person_auth(
    auth_client: TestClient,
    standalone_mode: None,
) -> None:
    body = {"item_id": "pr:repo#42", "duration": "3d", "note": "later"}

    # No credentials -> 401
    assert auth_client.post("/audit/chancellor/defer", json=body).status_code == 401

    # Work agent token -> 403
    work_tok = agent_tokens.add("antigravity:gemini-4-neon", "work")
    r_work = auth_client.post("/audit/chancellor/defer", json=body, headers={"X-API-Token": work_tok})
    assert r_work.status_code == 403

    # Admin agent token -> 403 (person-only decision)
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
