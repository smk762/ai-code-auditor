from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from auditor import pack_savings
from auditor.agent_pack import build_pack_from_finding, rebuild_index, write_pack
from auditor.audit_api import app
from auditor.contracts import Finding


def _demo(tmp_path: Path) -> tuple[Path, Path, list[Path]]:
    """One repo with a big cited file, orientation docs and one specialist pack."""
    out = tmp_path / "reports"
    repo = tmp_path / "demo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    big = repo / "big.py"
    big.write_text("def boom():\n    return 1\n" + "# filler line for size\n" * 2000, encoding="utf-8")
    other = repo / "other.py"
    other.write_text("x = 1\n" * 500, encoding="utf-8")
    (repo / "README.md").write_text("readme " * 100, encoding="utf-8")
    (repo / "SHARED.md").write_text("s" * 400, encoding="utf-8")
    (repo / "CLAUDE.md").write_text("c" * 800 + "\n@SHARED.md\n@../missing/SUITE.md\n", encoding="utf-8")
    finding = Finding(
        id="", type="security", severity="HIGH", repo="demo", file_path="big.py", line=1,
        title="Example issue", description="desc", evidence="ev", recommendation="fix it", source="test",
    )
    write_pack(build_pack_from_finding(finding, repo_path=repo, kind="security", run_id="r1"), out)
    rebuild_index(out)
    return out, repo, [big, other]


def test_orientation_counts_resolved_imports_and_lists_broken(tmp_path: Path):
    _, repo, _ = _demo(tmp_path)
    total, broken = pack_savings.orientation(repo)
    claude = len((repo / "CLAUDE.md").read_text()) // 4
    assert total == claude + 100  # SHARED.md is 400 chars
    assert broken == ["../missing/SUITE.md"]


def test_orientation_reads_an_import_only_under_the_repos_parent(tmp_path: Path):
    # #771 (data-path-join): a CLAUDE.md import is read only where it resolves under the dir of sibling checkouts
    mirrors = tmp_path / "mirrors"
    repo, sibling, outside = mirrors / "demo", mirrors / "argus-cortex", tmp_path / "outside"
    for d in (repo, sibling, outside):
        d.mkdir(parents=True)
    (mirrors / "argus-core").symlink_to(sibling)  # the suite's alias: a link that stays among the siblings
    (sibling / "SUITE.md").write_text("s" * 400, encoding="utf-8")
    (outside / "x.md").write_text("x" * 4000, encoding="utf-8")
    (repo / "out_link.md").symlink_to(outside / "x.md")
    refs = ["../../outside/x.md", str(outside / "x.md"), "out_link.md", "~/x.md"]
    (repo / "CLAUDE.md").write_text("\n".join(["c" * 800, "@../argus-core/SUITE.md", *(f"@{r}" for r in refs)]) + "\n",
                                   encoding="utf-8")
    total, broken = pack_savings.orientation(repo)
    assert total == len((repo / "CLAUDE.md").read_text()) // 4 + 100  # SUITE.md only
    assert broken == refs


def test_orientation_reads_in_repo_imports_through_a_linked_or_relative_repo_path(tmp_path: Path, monkeypatch):
    # The repo's own imports resolve against where the repo really is, not the spelling of its configured path.
    real = tmp_path / "data" / "demo"
    (real / "docs").mkdir(parents=True)
    (real / "docs" / "extra.md").write_text("e" * 400, encoding="utf-8")
    (real / "CLAUDE.md").write_text("c" * 800 + "\n@docs/extra.md\n", encoding="utf-8")
    (tmp_path / "mirrors").mkdir()
    linked = tmp_path / "mirrors" / "demo"
    linked.symlink_to(real, target_is_directory=True)
    expected = (len((real / "CLAUDE.md").read_text()) // 4 + 100, [])
    assert pack_savings.orientation(linked) == expected
    monkeypatch.chdir(real)
    assert pack_savings.orientation(Path(".")) == expected


def test_refresh_writes_report_and_appends_history(tmp_path: Path):
    out, repo, files = _demo(tmp_path)
    eco = tmp_path / "ecosystem.md"
    eco.write_text("e" * 4000, encoding="utf-8")

    report = pack_savings.refresh(output_dir=out, repos=[("demo", repo, files)], ecosystem_md=eco)
    row = report["repos"][0]
    assert row["specialists_in_bundle"] == 1
    assert 0 < row["bundle_tokens"] < row["targeted_tokens"] < row["source_tokens"] + 2000
    assert row["targeted_tokens"] == (
        pack_savings.file_tokens(repo / "big.py") + pack_savings.file_tokens(repo / "README.md") + 1000
    )
    assert 0 < row["saving_vs_targeted"] < 1
    assert report["summary"]["repos_with_broken_imports"] == ["demo"]
    assert report["per_pack"]["packs"] == 1
    assert report["per_pack"]["median_file_to_brief"] > 1
    assert pack_savings.load_report(out)["generated_at"] == report["generated_at"]

    pack_savings.refresh(output_dir=out, repos=[("demo", repo, files)], ecosystem_md=eco)
    history = pack_savings.load_history(out)
    assert len(history) == 2
    assert history[-1]["session_saving"] == report["summary"]["session_saving"]


def test_refresh_quietly_respects_toggle_and_swallows_errors(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("AI_AUDIT_PACK_SAVINGS", "0")
    assert "skipped" in pack_savings.refresh_quietly(tmp_path)
    monkeypatch.setenv("AI_AUDIT_PACK_SAVINGS", "1")
    monkeypatch.setattr(pack_savings, "refresh", lambda **_: (_ for _ in ()).throw(RuntimeError("boom")))
    assert pack_savings.refresh_quietly(tmp_path) == {"error": "boom"}


def test_api_serves_report_and_history(tmp_path: Path, monkeypatch):
    out, repo, files = _demo(tmp_path)
    monkeypatch.setattr("auditor.audit_api._output_dir", lambda: str(out))
    client = TestClient(app)
    assert client.get("/audit/pack-savings.json").status_code == 404

    pack_savings.refresh(output_dir=out, repos=[("demo", repo, files)])
    body = client.get("/audit/pack-savings.json").json()
    assert body["repos"][0]["repo"] == "demo"
    assert len(client.get("/audit/pack-savings.json?history=1").json()["history"]) == 1


def test_load_history_limit_zero_or_negative_returns_nothing(tmp_path: Path):
    path = pack_savings.history_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{\"a\": 1}\n{\"a\": 2}\n")
    assert pack_savings.load_history(tmp_path, limit=0) == []
    assert pack_savings.load_history(tmp_path, limit=-1) == []
    assert pack_savings.load_history(tmp_path, limit=1) == [{"a": 2}]


def test_a_cited_file_outside_the_repo_is_never_returned(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("host file\n", encoding="utf-8")
    (repo / "link.py").symlink_to(tmp_path / "secret.txt")

    def pack(fp: str, root: str | None = str(repo)) -> dict:
        return {"location": {"file_path": fp}, "repo": {"path": root} if root else {}}

    for fp in ("../secret.txt", str(tmp_path / "secret.txt"), "/etc/passwd", "link.py", "pkg/../../secret.txt"):
        assert pack_savings.cited_file(pack(fp)) is None, fp
    assert pack_savings.cited_file(pack("/etc/passwd", None)) is None  # no repo to anchor it: nothing
    assert pack_savings.cited_file(pack("pkg/a.py")) == (repo / "pkg" / "a.py").resolve()
    assert pack_savings.cited_file(pack(str(repo / "pkg" / "a.py"))) == (repo / "pkg" / "a.py").resolve()
    assert pack_savings.cited_file(pack("pkg/a.py", None), repo) == (repo / "pkg" / "a.py").resolve()
