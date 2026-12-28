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


def test_mixed_path_forms_still_detect_an_unreviewed_changed_unit(tmp_path: Path) -> None:
    unit = CodeUnit(id="u", repo="r", file_path=str(tmp_path / "a.py"), symbol="f", kind="function",
                    language="python", start_line=1, end_line=3, raw_text="def f(): pass",
                    ast_features={})
    res = _result([FileDiff(old_path="a.py", new_path="a.py", hunks=[_hunk("a.py")])],
                  units=[unit], unreviewed=["a.py"])
    assert "couldn't review 1" in blind_reason(res, tmp_path)


def test_relative_unreviewed_path_is_counted_by_the_affects_check(tmp_path: Path) -> None:
    unit = CodeUnit(id="u", repo="r", file_path=str(tmp_path / "a.py"), symbol="f", kind="function",
                    language="python", start_line=1, end_line=3, raw_text="def f(): pass",
                    ast_features={})
    res = _result([], units=[unit], unreviewed=["a.py"])
    assert "reviewed none of the 1 file(s)" in blind_reason(res, tmp_path)


def test_static_failures_default_to_none() -> None:
    assert _result([]).static_failures == []


def test_a_new_binary_file_is_not_read_as_code_and_does_not_leave_the_merge_unaudited(tmp_path: Path, monkeypatch) -> None:
    """dragonhound-site, 2026-12-18: a new .mp4 went to the model as 2.6 million characters of code, failed on every
    retry, and the merge's other 62 files gave no packs."""
    import subprocess

    from auditor import diff_auditor
    from auditor.config import RepoConfig
    from auditor.llm_client import LLMClient

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / "teaser.mp4").write_bytes(b"\x00\x00\x00\x20ftypisom" + b"frame data\n" * 50)
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "add")
    sent: list[str] = []
    monkeypatch.setattr(LLMClient, "analyze_code", lambda self, unit, repo_path="": sent.append(Path(unit.file_path).name) or [])
    monkeypatch.setattr(diff_auditor, "run_static_checks_on_files", lambda *a, **k: [])
    res = diff_auditor.run_diff_audit(RepoConfig(name="r", path=str(tmp_path), provider="local"),
                                      git("diff", "HEAD~1", "HEAD"))
    assert set(sent) == {"a.py"}
    assert blind_reason(res, tmp_path) == ""


def test_a_text_file_still_reads_the_same(tmp_path: Path) -> None:
    from auditor.chunker import extract_code_units, units_from_text

    f = tmp_path / "a.py"
    f.write_bytes("def f():\r\n    return 'é'\r\n".encode() + b"# \xff\n")
    assert extract_code_units("r", f) == units_from_text("r", f, f.read_text(encoding="utf-8", errors="ignore")) != []
