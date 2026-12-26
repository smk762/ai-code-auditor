"""pip's grouped short options (``-qr f``, ``-Ur f``, ``-qrf``) hold ``-r`` and its value: the requirement file
they name is read like the ``-r f`` form, and a grouped flag's value is never read as a package."""
from __future__ import annotations

from pathlib import Path

from auditor import validator


def _repo_with_ci(tmp_path: Path, run: str, files: dict[str, str]) -> Path:
    (tmp_path / ".git").mkdir()
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(f"on: push\njobs:\n  t:\n    steps:\n      - run: {run}\n")
    for rel, text in files.items():
        (tmp_path / rel).write_text(text)
    return tmp_path


def test_grouped_short_requirement_flags_name_their_file(tmp_path: Path):
    repo = _repo_with_ci(tmp_path, "pip install -qr reqs.txt", {"reqs.txt": "pyyaml\n"})
    assert [p.resolve() for p in validator.ci_requirement_files(repo)] == [(repo / "reqs.txt").resolve()]


def test_grouped_short_requirement_flag_with_value_inline_and_after_other_flags(tmp_path: Path):
    repo = _repo_with_ci(tmp_path, "pip install -Ur reqs.txt && pip install -qrdev.txt",
                         {"reqs.txt": "pyyaml\n", "dev.txt": "pytest\n"})
    assert sorted(p.name for p in validator.ci_requirement_files(repo)) == ["dev.txt", "reqs.txt"]
    assert validator.ci_tool_deps(repo) == []  # both names are files, not packages


def test_grouped_requirement_file_is_not_installed_as_a_package(tmp_path: Path):
    repo = _repo_with_ci(tmp_path, "pip install -qr reqs.txt", {"reqs.txt": "pyyaml\n"})
    assert validator.ci_tool_deps(repo) == []  # `reqs.txt` would read as a package name before the fix
