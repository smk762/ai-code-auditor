"""Regression tests for wiki/pages.py audit packs."""
from __future__ import annotations

from pathlib import Path

from auditor.config import RepoConfig
from wiki import pages


def test_readme_directory_is_skipped_for_the_readme_file(tmp_path: Path) -> None:
    (tmp_path / "README.assets").mkdir()  # sorts before README.md
    (tmp_path / "README.md").write_text("# svc\nThe real readme.\n")
    ctx = pages.repo_context(RepoConfig("svc", str(tmp_path)), [], "structure", ecosystem_text="")
    assert "## README.md" in ctx and "The real readme." in ctx


def test_only_a_readme_directory_means_no_readme(tmp_path: Path) -> None:
    (tmp_path / "README").mkdir()
    ctx = pages.repo_context(RepoConfig("svc", str(tmp_path)), [], "structure", ecosystem_text="")
    assert "## README" not in ctx and ctx.endswith("structure")


def test_a_readme_link_out_of_the_repo_is_never_read(tmp_path: Path) -> None:
    # pack-ai-code-auditor-001dea4d3c: a scanned repo's README linking to a host file pulled it into the prompt
    repo = tmp_path / "svc"
    repo.mkdir()
    (tmp_path / "host_secret.txt").write_text("TOP SECRET host file\n")
    (repo / "README.md").symlink_to(tmp_path / "host_secret.txt")
    (repo / "README.txt").write_text("The repo's own readme.\n")
    ctx = pages.repo_context(RepoConfig("svc", str(repo)), [], "structure", ecosystem_text="")
    assert "TOP SECRET" not in ctx and "The repo's own readme." in ctx


def test_a_readme_link_inside_the_repo_is_followed(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "intro.md").write_text("Intro from docs.\n")
    (tmp_path / "README.md").symlink_to(tmp_path / "docs" / "intro.md")
    assert "Intro from docs." in pages.repo_context(RepoConfig("svc", str(tmp_path)), [], "s", ecosystem_text="")
