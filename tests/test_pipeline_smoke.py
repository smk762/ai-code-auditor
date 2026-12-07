from pathlib import Path

from pipelines.ecosystem_audit import run as ecosystem_run
from pipelines.nightly_repo_audit import run as repo_run


def _stub_llm_client(monkeypatch) -> dict[str, int]:
    """Keep the smoke run off the network.

    ``LLMClient`` covers the scan. The nightly run then classifies packs
    (``pack_classes.run_quietly`` → ``finding_class_llm.classify_rows`` →
    ``wiki.batch`` harvest), and that harvest polls the Anthropic Message
    Batches API for up to six hours. When ``AI_AUDIT_OUTPUT_DIR`` already holds
    a frozen class prompt and finding packs, the poll is a real one. This test
    only checks that the reports are written. Revalidation's agent-PR refresh
    calls the GitHub GraphQL API; it is stubbed to fail, so revalidate uses the cache.
    """
    import auditor.finding_class_llm as finding_class_llm
    import auditor.llm_client as llm_mod
    import auditor.pack_classes as pack_classes
    import auditor.trust_metrics as trust_metrics

    called = {"pack_classes": 0}

    def classify(*_a, **_k):
        called["pack_classes"] += 1
        return {"skipped": "smoke test"}

    def no_model(*_a, **_k):
        raise AssertionError("pipeline smoke must not call finding_class_llm.classify_rows")

    monkeypatch.setattr(llm_mod.LLMClient, "health_check", lambda self: (True, "ok"))
    monkeypatch.setattr(llm_mod.LLMClient, "generate", lambda self, prompt, **kw: "[]")
    # The nightly seam. classify_rows stays fail-closed so a missed stub errors
    # instead of submitting a batch and sleeping in the poll loop.
    monkeypatch.setattr(pack_classes, "run_quietly", classify)
    monkeypatch.setattr(finding_class_llm, "classify_rows", no_model)

    def no_github(*_a, **_k):
        raise RuntimeError("pipeline smoke stays off the GitHub API")

    monkeypatch.setattr(trust_metrics, "refresh_prs", no_github)
    return called


def test_pipeline_smoke_generates_reports(tmp_path, monkeypatch) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "ecosystem.yaml").write_text(
        f"""
repos:
  - name: test-repo
    path: {repo_root}
output_dir: {tmp_path / "reports"}
graph_db_path: {tmp_path / "graph" / "ecosystem_graph.db"}
embedding_index_path: {tmp_path / "index" / "code_embeddings.faiss"}
architecture_memory_path: {tmp_path / "memory" / "architecture_memory.md"}
""",
        encoding="utf-8",
    )
    (config_dir / "architecture_rules.yaml").write_text("rules: []\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    # The yaml above is the fixture. These variables win over it in load_ecosystem_config,
    # and a host .env points them at the real reports dir (frozen class prompt, live packs).
    for var in (
        "AI_AUDIT_OUTPUT_DIR", "AI_AUDIT_GRAPH_DB_PATH", "AI_AUDIT_EMBEDDING_INDEX_PATH",
        "AI_AUDIT_ARCH_MEMORY_PATH",
    ):
        monkeypatch.delenv(var, raising=False)
    called = _stub_llm_client(monkeypatch)
    repo_run()
    ecosystem_run()
    assert called["pack_classes"] == 1

    assert (tmp_path / "reports" / "nightly_repo_report.md").exists()
    assert (tmp_path / "reports" / "security_report.md").exists()
    assert (tmp_path / "reports" / "ecosystem_report.md").exists()
    assert (tmp_path / "reports" / "architecture_violations.md").exists()
    assert (tmp_path / "reports" / "pattern_proposals.md").exists()
    assert (tmp_path / "reports" / "extraction_candidates.yaml").exists()
    assert (tmp_path / "reports" / "extraction_candidates.md").exists()
    assert (tmp_path / "graph" / "ecosystem_graph.db").exists()
    assert (tmp_path / "index" / "code_embeddings.meta.json").exists()


def test_tests_never_use_the_real_audit_db() -> None:
    from auditor.db import normalized_database_url

    assert normalized_database_url.startswith("sqlite:///")
    assert "ai-audit-test-db-" in normalized_database_url
