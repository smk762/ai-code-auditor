"""auditor.diff_auditor.blind_reason: a run that reviewed no unit at all is not a clean audit, unless the change
left nothing to read (deleted files, renames, binaries). And a failed static scanner is carried on the result."""
from __future__ import annotations

from pathlib import Path

from auditor.contracts import CodeUnit, DiffAuditResult, DiffHunk, FileDiff, ImpactResult
from auditor.diff_auditor import blind_reason


def _hunk(path: str) -> DiffHunk:
    return DiffHunk(file_path=path, old_start=1, old_count=1, new_start=1, new_count=1,
                    raw_hunk="@@ -1 +1 @@\n-import os\n+import sys", added_lines=[1], removed_lines=[1])


def _result(file_diffs: list[FileDiff], units: list[CodeUnit] | None = None,
            unreviewed: list[str] | None = None) -> DiffAuditResult:
    changed = frozenset(p for fd in file_diffs for p in (fd.new_path, fd.old_path) if p)
    return DiffAuditResult(repo="r", file_diffs=file_diffs,
                           impact=ImpactResult(directly_changed=changed, transitively_affected=frozenset()),
                           units_analyzed=units or [], findings=[], unreviewed_files=unreviewed or [])


def test_a_change_with_content_and_no_reviewed_unit_is_blind(tmp_path: Path) -> None:
    res = _result([FileDiff(old_path="a.py", new_path="a.py", hunks=[_hunk("a.py")])])
    assert "no code unit was reviewed" in blind_reason(res, tmp_path)


def test_a_change_that_left_nothing_to_read_is_not_blind(tmp_path: Path) -> None:
    deleted = FileDiff(old_path="gone.py", new_path="gone.py", hunks=[_hunk("gone.py")], is_deleted=True)
    renamed = FileDiff(old_path="old.py", new_path="new.py", hunks=[], is_rename=True)
    assert blind_reason(_result([deleted, renamed]), tmp_path) == ""


def test_a_reviewed_unit_is_still_an_audit(tmp_path: Path) -> None:
    unit = CodeUnit(id="u", repo="r", file_path=str(tmp_path / "a.py"), symbol="f", kind="function",
                    language="python", start_line=1, end_line=3, raw_text="def f(): pass",
                    ast_features={})
    res = _result([FileDiff(old_path="a.py", new_path="a.py", hunks=[_hunk("a.py")])], units=[unit])
    assert blind_reason(res, tmp_path) == ""


def test_static_failures_default_to_none() -> None:
    assert _result([]).static_failures == []
