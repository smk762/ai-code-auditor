"""Tests that check the whole tree read the repo's files, not the machine's: see ``tests/repo_files.py``."""
from __future__ import annotations

import re
import subprocess

from tests.repo_files import ROOT, repo_files

# A walk of the repo root itself (``ROOT.rglob``, ``REPO.rglob``, ``os.walk(ROOT)``) reads ignored local state.
_ROOT_WALK = re.compile(r"\b(?:ROOT|REPO)\.rglob\(|os\.walk\((?:ROOT|REPO)\)")


def test_no_test_walks_the_working_tree_from_the_repo_root() -> None:
    bad = [f"{p.relative_to(ROOT)}:{n}" for p in repo_files("tests/*.py") if p.name != "test_repo_files.py"
           for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if _ROOT_WALK.search(line)]
    assert not bad, "list the repo's files with tests.repo_files.repo_files() instead:\n" + "\n".join(bad)


def test_repo_files_leaves_out_ignored_output_and_keeps_new_files(tmp_path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("out/\n")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "bad.py").write_bytes(b"\xa4 not utf-8\n")
    (tmp_path / "new.py").write_text("x = 1\n")
    assert repo_files("*.py", root=tmp_path) == [tmp_path / "new.py"]


def test_any_new_report_directory_is_ignored() -> None:
    """Tool output (it quotes findings, gold-set paths and scanned repos) can't be committed by a ``git add -A``,
    whatever new directory a tool starts writing under ``reports/`` or ``index/``."""
    for rel in ("reports/_some_new_tool/out.json", "reports/x.json", "index/whatever.db"):
        assert subprocess.run(["git", "check-ignore", "-q", "--no-index", rel], cwd=ROOT, check=False).returncode == 0, rel
    for rel in ("reports/examples/README.md", "reports/.gitkeep", "index/.gitkeep"):
        assert subprocess.run(["git", "check-ignore", "-q", "--no-index", rel], cwd=ROOT, check=False).returncode == 1, rel
