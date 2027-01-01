"""A failed validate_patch run keeps a usable cause (#382): the summary never holds only separator or header lines,
and the attempt recorded on the pack names the error."""
from __future__ import annotations

import re

import pytest

from auditor import validator
from auditor.api_evidence import _failed_attempt_reason
from auditor.contracts import ValidationResult


class _Repo:
    name = "mono"


def _write(root, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


@pytest.mark.parametrize("raw", ["== .\n", "== .\n\n", "== .\n....\n", "== web\n=====\n", "== .\n-- . --\n"])
def test_no_summary_line_is_only_separators_or_a_project_header(raw):
    for tool in ("pytest", "lint_only", "npm_test", "skipped"):
        summary = validator.extract_failure_summary(raw, tool)
        assert not [l for l in summary if not re.search(r"[A-Za-z0-9]", l) or re.fullmatch(r"== \S+", l)], summary


def test_an_empty_run_falls_back_to_its_errors():
    # a timeout wrapped by validate_patch_tree: its own output is empty, its error names the cause
    summary = validator.extract_failure_summary("== .\n", "pytest", ["Validation timed out after 300s"])
    assert summary == ["Validation timed out after 300s"]


def test_real_failure_lines_are_unchanged():
    raw = "== .\n..F\nFAILED tests/test_a.py::test_add - AssertionError: 2 != 3\nE   AssertionError: 2 != 3\n"
    assert validator.extract_failure_summary(raw, "pytest", ["ignored"]) == [
        "FAILED tests/test_a.py::test_add - AssertionError: 2 != 3", "E   AssertionError: 2 != 3"]


def test_a_timed_out_project_through_validate_patch_tree(tmp_path, monkeypatch):
    """The path that produced ['== .']: one project, its run timed out, so its raw output is empty."""
    _write(tmp_path, {"pyproject.toml": "[project]\nname = 'x'\n", "app.py": "x = 1\n"})
    timed_out = ValidationResult(False, "pytest", 300_000, ["Validation timed out after 300s"], "")
    monkeypatch.setattr(validator, "_lint_files", lambda tree, files, t: ValidationResult(True, "lint_only", 1, [], ""))
    monkeypatch.setattr(validator, "_test_python_projects",
                        lambda tree, projects, cache, base, t, notes, skips, **kw: [(".", timed_out)])
    r = validator.validate_patch_tree(_Repo(), tmp_path, ["app.py"], cache_dir=tmp_path / "c")
    assert not r.passed and r.raw_output.startswith("== .")
    summary = validator.extract_failure_summary(r.raw_output, r.tool, r.errors)
    assert summary == ["Validation timed out after 300s"]
    assert _failed_attempt_reason({"failure_summary": summary, "errors": r.errors}) == "Validation timed out after 300s"


@pytest.mark.parametrize("response, reason", [
    # test ids stay in failures; the reason is the first error line
    ({"failure_summary": ["FAILED t.py::test_a - boom", "E   KeyError: 'x'"], "errors": ["tail"]}, "E   KeyError: 'x'"),
    # only test ids: they say what failed, nothing to add
    ({"failure_summary": ["FAILED t.py::test_a"], "errors": ["tail"]}, ""),
    # no summary: the runner's errors
    ({"failure_summary": [], "errors": ["npm not found", "second", "third"]}, "npm not found; second"),
])
def test_a_failed_attempt_records_its_first_error(response, reason):
    assert _failed_attempt_reason(response) == reason
