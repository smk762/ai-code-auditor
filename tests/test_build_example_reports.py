"""scripts/build_example_reports.py: what a rebuild replaces in reports/examples/ (the pipelines are faked)."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("build_example_reports", ROOT / "scripts/build_example_reports.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_a_rebuild_replaces_only_the_generated_examples(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-0d2dcec2c2: the cleanup globbed every *.md, so a README kept beside the examples
    (tests/test_repo_files.py keeps it un-ignored) was deleted by each rebuild."""
    mod = _script()
    out, ws = tmp_path / "examples", tmp_path / "ws"
    (ws / "reports").mkdir(parents=True)
    out.mkdir()
    (out / "README.md").write_text("kept by hand\n", encoding="utf-8")
    (out / "stale.example.md").write_text("old\n", encoding="utf-8")
    for name in ("nightly_repo_report", "security_report", "architecture_violations", "extraction_candidates"):
        (ws / "reports" / f"{name}.md").write_text(f"# {name}\nbody\n", encoding="utf-8")
    monkeypatch.setattr(mod, "OUT", out)
    monkeypatch.setattr(mod, "build_workspace", lambda _ws: None)
    monkeypatch.setattr(mod, "brief", lambda *a: "# brief\nbody\n")
    monkeypatch.setattr(mod, "validate", lambda _ws: "# validation\nbody\n")
    fake = types.ModuleType("pipelines")
    fake.ecosystem_audit = types.SimpleNamespace(run=lambda: None)
    fake.nightly_repo_audit = types.SimpleNamespace(run=lambda: None)
    monkeypatch.setitem(sys.modules, "pipelines", fake)
    monkeypatch.chdir(tmp_path)
    for key in ("AI_AUDIT_LLM_CACHE_ONLY", "AI_AUDIT_PACK_RAG_INGEST", "AI_AUDIT_TEST_ENV_CHECK", "AI_AUDIT_TRUST_EVAL",
                "DATABASE_URL", "REDIS_LOCK_REQUIRED", "AI_AUDIT_API_TOKEN", "AI_AUDIT_OUTPUT_DIR"):
        monkeypatch.setenv(key, "")  # run() sets them; monkeypatch puts them back
    monkeypatch.setattr(sys, "path", list(sys.path))
    mod.run(ws)
    assert (out / "README.md").read_text(encoding="utf-8") == "kept by hand\n"
    assert not (out / "stale.example.md").exists()
    assert (out / "agent_brief.example.md").is_file() and (out / "patch_validation.example.md").is_file()
