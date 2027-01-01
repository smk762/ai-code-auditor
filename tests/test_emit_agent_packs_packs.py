"""scripts/emit_agent_packs.py: a failed regeneration must not lose the packs it was replacing."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    spec = importlib.util.spec_from_file_location("emit_agent_packs", ROOT / "scripts" / "emit_agent_packs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    packs = tmp_path / "agent_packs"
    packs.mkdir()
    for pid, kind, status in (("pack-w", "world_model", "claimed"), ("pack-stale", "architecture", "open"),
                              ("pack-n", "nightly", "open")):
        (packs / f"{pid}.yaml").write_text(yaml.safe_dump({"work_item_id": pid, "kind": kind, "status": status}))
        (packs / f"{pid}.md").write_text("brief")

    calls = {"rebuild_index": 0}

    def rebuild_index(out, **kw):
        calls["rebuild_index"] += 1
        return {"count": 0}

    cfg = SimpleNamespace(output_dir=str(tmp_path), repos=[])
    monkeypatch.setattr(mod, "load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr(mod, "public_base_url", lambda: "http://x")
    monkeypatch.setattr(mod, "pack_rag_ingest_enabled", lambda explicit=None: False)
    monkeypatch.setattr(mod, "emit_world_model_packs", lambda **kw: [SimpleNamespace(work_item_id="pack-w")])
    monkeypatch.setattr(mod, "load_architecture_rules", lambda: {})
    monkeypatch.setattr(mod, "emit_packs_from_violations", lambda *a, **kw: [])
    monkeypatch.setattr("auditor.extraction.sync_packs",
                        lambda *a, **kw: {"refreshed": 0, "closed": 0, "left": {}})
    monkeypatch.setattr(mod, "restore_pack_lifecycle", lambda *a, **kw: 0)
    monkeypatch.setattr(mod, "rebuild_index", rebuild_index)
    monkeypatch.setattr(mod, "list_packs", lambda *a, **kw: [])
    monkeypatch.setattr("auditor.class_packs.emit", lambda out, **kw: {})
    monkeypatch.setattr("auditor.pack_savings.refresh_quietly", lambda out: {})
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--quick", "--no-rag"])
    return mod, packs, calls


def test_a_failed_regeneration_keeps_the_existing_packs(env, monkeypatch) -> None:
    mod, packs, calls = env

    class Engine:
        def __init__(self, **kw):
            pass

        def evaluate(self):
            raise RuntimeError("rules unreadable")

    monkeypatch.setattr(mod, "ArchitectureEngine", Engine)
    with pytest.raises(RuntimeError, match="rules unreadable"):
        mod.main()
    assert sorted(p.name for p in packs.glob("*.yaml")) == ["pack-n.yaml", "pack-stale.yaml", "pack-w.yaml"]
    assert yaml.safe_load((packs / "pack-w.yaml").read_text())["status"] == "claimed"
    assert calls["rebuild_index"] == 1  # the index is rebuilt to match what is on disk


def test_a_successful_run_drops_only_owned_packs_it_no_longer_emits(env, monkeypatch) -> None:
    mod, packs, _ = env
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    mod.main()
    assert sorted(p.name for p in packs.iterdir()) == ["pack-n.md", "pack-n.yaml", "pack-w.md", "pack-w.yaml"]


def test_an_issue_past_the_limit_keeps_its_pack(env, monkeypatch) -> None:
    # --limit caps the packs written; an issue past it is still reported, so its pack (claimed,
    # with history) must not be deleted as one this run no longer produces
    from auditor.agent_pack import architecture_findings
    from auditor.contracts import RuleViolation

    mod, packs, _ = env
    violations = [RuleViolation(rule_name="ui_in_worker", violating_path=f"repo-{n}: app/main.py:1",
                                entities=[f"repo-{n}"], evidence="HTML from a worker") for n in (1, 2)]
    first, second = (f.id for f in architecture_findings(violations))
    (packs / f"{second}.yaml").write_text(yaml.safe_dump({"work_item_id": second, "kind": "architecture",
                                                          "status": "claimed"}))
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: violations))
    monkeypatch.setattr(mod, "emit_packs_from_violations",
                        lambda v, **kw: [SimpleNamespace(work_item_id=first)][: kw["limit"]])
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--quick", "--no-rag", "--limit", "1"])
    mod.main()
    assert yaml.safe_load((packs / f"{second}.yaml").read_text())["status"] == "claimed"
    assert not (packs / "pack-stale.yaml").exists()  # an issue no longer reported still goes


def test_sample_printing_survives_none_valued_index_fields(env, monkeypatch) -> None:
    mod, _, _ = env
    refreshed = []
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    entry = {"id": "pack-x", "kind": "nightly", "title": None, "severity": None, "repo": None}
    monkeypatch.setattr(mod, "list_packs", lambda *a, **kw: [entry])
    monkeypatch.setattr("auditor.pack_savings.refresh_quietly", lambda out: refreshed.append(out) or {})
    mod.main()
    assert refreshed  # the trailing pack-savings refresh still ran


def test_rag_ingest_sees_the_class_packs_this_run_emitted(env, monkeypatch) -> None:
    mod, _, _ = env
    order: list[str] = []
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    monkeypatch.setattr(mod, "pack_rag_ingest_enabled", lambda explicit=None: True)
    monkeypatch.setattr("auditor.class_packs.emit", lambda out, **kw: order.append("class_packs") or {})
    monkeypatch.setattr(mod, "_load_packs", lambda out: order.append("load_for_rag") or [])
    monkeypatch.setattr(mod, "ingest_packs_to_rag", lambda *a, **kw: order.append("rag") or {})
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--quick"])
    mod.main()
    assert order == ["class_packs", "load_for_rag", "rag"]


@pytest.mark.parametrize("raw", [b"- a\n- b\n", b"just a string\n", b"42\n", b"\xff\xfe bad utf-8",
                                 b"work_item_id: [a, b]\nkind: architecture\n"])
def test_remove_owned_packs_skips_non_mapping_files(env, raw: bytes) -> None:
    mod, packs, _ = env
    (packs / "pack-foreign.yaml").write_bytes(raw)
    assert mod.remove_owned_packs(packs.parent, keep={"pack-w"}) == 1  # only pack-stale
    assert (packs / "pack-foreign.yaml").exists()
    assert not (packs / "pack-stale.yaml").exists()


def _arch(packs: Path, pid: str, rule: str, repo: str, status: str = "open") -> None:
    (packs / f"{pid}.yaml").write_text(yaml.safe_dump({
        "work_item_id": pid, "kind": "architecture", "status": status, "repo": {"name": repo},
        "narrative": {"finding_type": rule}, "impact": {"impacted_repos": [repo]}}))


def test_a_quick_run_keeps_the_call_graph_and_role_packs_it_never_checked(env, monkeypatch) -> None:
    mod, packs, _ = env
    _arch(packs, "pack-cg", "call_graph_violation", "r1", status="claimed")
    _arch(packs, "pack-role", "ui_in_worker", "r2")
    _arch(packs, "pack-graph", "no_cycles", "r1")  # a graph rule: --quick did check it
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    mod.main()
    left = {p.stem for p in packs.glob("*.yaml")}
    assert {"pack-cg", "pack-role"} <= left and not {"pack-graph", "pack-stale"} & left


@pytest.mark.parametrize("quick", [True, False])
def test_packs_of_rules_only_the_ecosystem_run_evaluates_are_kept(env, monkeypatch, quick: bool) -> None:
    # the real engine and rules file: without the repos' imports no `forbid` rule can report anything
    from auditor.config import load_architecture_rules

    mod, packs, _ = env
    rules = load_architecture_rules()
    monkeypatch.setattr(mod, "load_architecture_rules", lambda: rules)
    mod.load_ecosystem_config().repos = [SimpleNamespace(name="r1", enabled=True)]
    monkeypatch.setattr(mod, "scan_repo", lambda repo: [Path("app.py")])
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: Path("/nowhere") / r.name)
    for name in ("analyze_call_graph", "detect_ui_in_worker", "detect_competing_providers"):
        monkeypatch.setattr(mod, name, lambda **kw: [])
    kept = ["service_boundary", "dependency_direction", "domain_boundary_violation"]
    for rule in kept:
        _arch(packs, f"pack-{rule}", rule, "r1", status="claimed")
    _arch(packs, "pack-gone", "a_rule_no_longer_configured", "r1")
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--no-rag", *(["--quick"] if quick else [])])
    mod.main()
    assert [yaml.safe_load(p.read_text())["status"] for rule in kept
            if (p := packs / f"pack-{rule}.yaml").exists()] == ["claimed"] * 3
    assert not (packs / "pack-gone.yaml").exists() and not (packs / "pack-stale.yaml").exists()


def test_a_failed_repo_scan_keeps_that_repos_call_graph_and_role_packs(env, monkeypatch) -> None:
    mod, packs, _ = env
    mod.load_ecosystem_config().repos = [SimpleNamespace(name=n, enabled=True) for n in ("r1", "r2")]
    _arch(packs, "pack-r1", "competing_providers", "r1", status="claimed")
    _arch(packs, "pack-r2", "competing_providers", "r2")
    _arch(packs, "pack-cg1", "call_graph_violation", "r1", status="claimed")
    _arch(packs, "pack-cg2", "call_graph_violation", "r2")

    def scan(repo):
        if repo.name == "r1":
            raise OSError("mirror unreadable")
        return [Path("app.py")]

    monkeypatch.setattr(mod, "scan_repo", scan)
    monkeypatch.setattr(mod, "resolve_repo_path", lambda r: Path("/nowhere") / r.name)
    monkeypatch.setattr(mod, "analyze_call_graph", lambda **kw: [])
    monkeypatch.setattr(mod, "violations_from_edges", lambda observed: [])
    monkeypatch.setattr(mod, "detect_ui_in_worker", lambda **kw: [])
    monkeypatch.setattr(mod, "detect_competing_providers", lambda **kw: [])
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--no-rag"])
    mod.main()
    assert yaml.safe_load((packs / "pack-r1.yaml").read_text())["status"] == "claimed"  # unscanned: kept
    assert yaml.safe_load((packs / "pack-cg1.yaml").read_text())["status"] == "claimed"
    assert not (packs / "pack-cg2.yaml").exists()
    assert not (packs / "pack-r2.yaml").exists()  # scanned, no longer reported: goes as before


def test_a_no_world_run_keeps_the_world_model_packs(env, monkeypatch) -> None:
    mod, packs, _ = env
    monkeypatch.setattr(mod, "ArchitectureEngine", lambda **kw: SimpleNamespace(evaluate=lambda: []))
    monkeypatch.setattr(mod, "list_packs", lambda out, kind=None, **kw:
                        [{"id": "pack-w", "kind": "world_model"}] if kind == "world_model" else [])
    monkeypatch.setattr(mod, "emit_world_model_packs", lambda **kw: pytest.fail("--no-world regenerated"))
    monkeypatch.setattr(sys, "argv", ["emit_agent_packs.py", "--quick", "--no-rag", "--no-world"])
    mod.main()
    assert (packs / "pack-w.yaml").exists()  # not regenerated, so not judged stale
    assert not (packs / "pack-stale.yaml").exists()


def test_reload_includes_packs_past_the_ten_thousand_cap(tmp_path, monkeypatch) -> None:
    # list_packs stops at its limit and does not say the listing was cut. RAG ingest reloads
    # through _load_packs; a directory past the old 10_000 cap must come back whole, not short.
    import json

    spec = importlib.util.spec_from_file_location(
        "emit_agent_packs_reload", ROOT / "scripts" / "emit_agent_packs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    n = 10_001
    ids = [f"pack-{i:05d}" for i in range(n)]
    packs_dir = tmp_path / "agent_packs"
    packs_dir.mkdir()
    (packs_dir / "INDEX.json").write_text(json.dumps(
        {"packs": [{"id": pid, "kind": "finding", "status": "open"} for pid in ids]}))

    def load_pack(_out, pack_id):
        return {"work_item_id": pack_id, "kind": "finding", "status": "open"} if pack_id else None

    monkeypatch.setattr("auditor.agent_pack.load_pack", load_pack)
    loaded = mod._load_packs(tmp_path)
    assert [p.work_item_id for p in loaded] == ids
