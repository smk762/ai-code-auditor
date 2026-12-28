"""Regression tests for auditor/diff_auditor.py path matching and containment."""
from __future__ import annotations

import itertools
from pathlib import Path

from auditor import diff_auditor as da
from auditor.config import RepoConfig
from auditor.contracts import CodeUnit, DiffHunk, FileDiff


def _unit(path: str, start: int, end: int, symbol: str = "f", text: str = "", kind: str = "function") -> CodeUnit:
    return CodeUnit(id=f"{path}:{start}", repo="r", file_path=path, symbol=symbol, kind=kind,
                    language="python", start_line=start, end_line=end, raw_text=text)


def _fd(path: str, new_start: int, new_count: int) -> FileDiff:
    h = DiffHunk(file_path=path, old_start=new_start, old_count=new_count, new_start=new_start,
                 new_count=new_count, raw_hunk="", added_lines=[], removed_lines=[])
    return FileDiff(old_path=path, new_path=path, hunks=[h], is_new_file=False, is_deleted=False,
                    is_rename=False)


def test_match_path_prefers_the_most_specific_candidate():
    candidates = ["utils.py", "pkg/utils.py", "other/utils.py"]
    # every iteration order explicitly: rebuilding a set reuses one process-wide hash order
    for order in itertools.permutations(candidates):
        assert da._match_path("/repo/pkg/utils.py", order) == "pkg/utils.py"
        assert da._match_path("/repo/utils.py", order) == "utils.py"


def test_filter_uses_repo_relative_exact_match(tmp_path):
    root = tmp_path / "repo"
    diffs = [_fd("utils.py", 10, 2), _fd("pkg/utils.py", 50, 2)]
    units = [
        _unit(str(root / "pkg" / "utils.py"), 48, 55, "load_cfg"),  # overlaps pkg/utils.py hunk
        _unit(str(root / "pkg" / "utils.py"), 5, 12, "parse"),      # only overlaps utils.py's hunk range
        _unit(str(root / "other" / "utils.py"), 1, 3, "g", "return load_cfg()"),  # a caller: kept
    ]
    kept = {u.id for u in da._filter_units_to_hunks(units, diffs, repo_root=root)}
    assert kept == {f"{root}/pkg/utils.py:48", f"{root}/other/utils.py:1"}


def test_importer_units_are_kept_only_when_they_name_a_changed_symbol(tmp_path):
    """A merge touching a widely imported module reviewed every unit of every importer, three hops out,
    and filed ~800 packs about code the merge never touched. Only callers of what changed are reviewed."""
    root = tmp_path / "repo"
    diffs = [_fd("core.py", 10, 3)]
    changed = _unit(str(root / "core.py"), 8, 20, "Store",
                    "class Store:\n    def save_pack(self):\n        pass\n    async def __aenter__(self):\n        pass")
    untouched = _unit(str(root / "core.py"), 30, 40, "unrelated_helper", "def unrelated_helper(): ...")
    importers = [
        _unit(str(root / "a.py"), 1, 5, "uses_class", "s = Store()"),
        _unit(str(root / "b.py"), 1, 5, "uses_method", "obj.save_pack()"),
        _unit(str(root / "c.py"), 1, 5, "unrelated", "return 1 + 2"),
        _unit(str(root / "d.py"), 1, 5, "dunder_only", "async with x.__aenter__(): pass"),
        _unit(str(root / "e.py"), 1, 5, "prefix_only", "Stores = save_packs()"),
        _unit(str(root / "f.py"), 1, 5, "old_helper", "unrelated_helper()"),
    ]
    kept = {u.symbol for u in da._filter_units_to_hunks([changed, untouched, *importers], diffs, repo_root=root)}
    assert kept == {"Store", "uses_class", "uses_method"}


def test_a_changed_module_unit_keeps_importers_of_its_names(tmp_path):
    root = tmp_path / "repo"
    diffs = [_fd("settings.py", 1, 2)]
    module = _unit(str(root / "settings.py"), 1, 3, "<module>", "MAX_RETRIES: int = 3\nif MAX_RETRIES == 1:\n    pass",
                   kind="module")
    caller = _unit(str(root / "x.py"), 1, 4, "retry", "for _ in range(MAX_RETRIES): pass")
    other = _unit(str(root / "y.py"), 1, 4, "other", "pass")
    kept = {u.symbol for u in da._filter_units_to_hunks([module, caller, other], diffs, repo_root=root)}
    assert kept == {"<module>", "retry"}


def test_non_python_and_ubiquitous_names_select_no_importer(tmp_path):
    root = tmp_path / "repo"
    diffs = [_fd("pyproject.toml", 1, 2), _fd("core.py", 1, 3)]
    toml = CodeUnit(id="t", repo="r", file_path=str(root / "pyproject.toml"), symbol="<module>", kind="module",
                    language="toml", start_line=1, end_line=2, raw_text='name = "x"\nversion = "1"')
    core = _unit(str(root / "core.py"), 1, 3, "<module>", "logger = get()\napp = make()", kind="module")
    importer = _unit(str(root / "a.py"), 1, 3, "g", "logger.info(self.name, version); app.run()")
    kept = {u.id for u in da._filter_units_to_hunks([toml, core, importer], diffs, repo_root=root)}
    assert kept == {"t", core.id}


def test_no_changed_unit_means_no_importer_is_reviewed(tmp_path):
    root = tmp_path / "repo"
    diffs = [_fd("core.py", 100, 1)]  # a hunk no unit covers (an import line, a comment)
    units = [_unit(str(root / "core.py"), 1, 10, "f", "def f(): pass"),
             _unit(str(root / "a.py"), 1, 3, "g", "f()")]
    assert da._filter_units_to_hunks(units, diffs, repo_root=root) == []


def test_diff_paths_outside_the_repo_are_never_read(monkeypatch, tmp_path):
    """A diff may name a file outside the checkout. Containment is not 'the analyzer was handed an
    inside path': the read itself (open / read_text / read_bytes, including the unit builder, which
    these fakes do not replace) must not target anything outside the repo."""
    import builtins
    import io

    root = tmp_path / "repo"
    root.mkdir()
    (root / "ok.py").write_text("def f():\n    return 1\n")
    secret = tmp_path / "secret.py"
    secret.write_text("def leak():\n    return 'TOKEN'\n")
    diff = (
        "diff --git a/ok.py b/ok.py\n--- a/ok.py\n+++ b/ok.py\n@@ -1,2 +1,2 @@\n def f():\n-    return 0\n+    return 1\n"
        "diff --git a/../secret.py b/../secret.py\n--- a/../secret.py\n+++ b/../secret.py\n@@ -1,2 +1,2 @@\n def leak():\n-    x\n+    return 'TOKEN'\n"
        f"diff --git a/abs/secret.py b/abs/secret.py\n--- {secret}\n+++ {secret}\n@@ -1,2 +1,2 @@\n def leak():\n-    x\n+    return 'TOKEN'\n"
    )
    parsed = da.parse_diff(diff)
    assert any(fd.new_path == str(secret) for fd in parsed)

    seen_impact: list[list[str]] = []
    seen_static: list[list[str]] = []
    analyzed: list[str] = []
    reads: list[str] = []

    def _note(path) -> None:
        if isinstance(path, int):
            return
        try:
            reads.append(os_fspath(path))
        except TypeError:
            reads.append(str(path))

    from os import fspath as os_fspath

    real_path_open = Path.open
    real_read_text = Path.read_text
    real_read_bytes = Path.read_bytes
    real_builtin_open = builtins.open
    real_io_open = io.open

    def path_open(self, *args, **kwargs):
        _note(self)
        return real_path_open(self, *args, **kwargs)

    def path_read_text(self, *args, **kwargs):
        _note(self)
        return real_read_text(self, *args, **kwargs)

    def path_read_bytes(self, *args, **kwargs):
        _note(self)
        return real_read_bytes(self, *args, **kwargs)

    def builtin_open(file, *args, **kwargs):
        _note(file)
        return real_builtin_open(file, *args, **kwargs)

    def io_open(file, *args, **kwargs):
        _note(file)
        return real_io_open(file, *args, **kwargs)

    def fake_impact(repo_path, changed):
        seen_impact.append(list(changed))
        from auditor.contracts import ImpactResult
        return ImpactResult(directly_changed=frozenset(changed), transitively_affected=frozenset())

    class FakeLLM:
        def __init__(self, **kw):
            pass

        def analyze_code(self, unit, repo_path=None):
            analyzed.append(unit.file_path)
            return []

    monkeypatch.setattr(Path, "open", path_open)
    monkeypatch.setattr(Path, "read_text", path_read_text)
    monkeypatch.setattr(Path, "read_bytes", path_read_bytes)
    monkeypatch.setattr(builtins, "open", builtin_open)
    monkeypatch.setattr(io, "open", io_open)
    monkeypatch.setattr(da.repo_resolver, "resolve_repo_path", lambda repo: root)
    monkeypatch.setattr(da, "analyze_impact", fake_impact)
    monkeypatch.setattr(da, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(da, "LLMClient", FakeLLM)
    monkeypatch.setattr(da, "run_static_checks_on_files",
                        lambda name, files, root=None, **_: seen_static.append(list(files)) or [])

    repo = RepoConfig(name="r", path=str(root))
    da.run_diff_audit(repo, diff)
    assert seen_impact == [["ok.py"]]
    assert seen_static == [[str(root / "ok.py")]]
    assert analyzed and all(Path(p).resolve().is_relative_to(root.resolve()) for p in analyzed)
    root_resolved = root.resolve()
    opened = [Path(p) for p in reads]
    # The in-repo unit is actually opened (the recorder is on the read boundary, not only the fakes).
    assert any(p.resolve() == (root / "ok.py").resolve() for p in opened)
    outside = [p for p in opened if not p.resolve().is_relative_to(root_resolved)]
    assert outside == []


def _git(root: Path, *args: str) -> None:
    import subprocess

    subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def test_non_utf8_diff_content_is_returned_not_raised(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "dev")
    (root / "a.txt").write_bytes(b"one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "base")
    _git(root, "checkout", "-qb", "feature")
    (root / "a.txt").write_bytes(b"caf\xe9 latin-1\n")
    _git(root, "commit", "-qam", "latin1")
    for diff in (da.get_diff_from_branch(root, "dev"), da.get_diff_between_refs(root, "dev", "HEAD")):
        assert "latin-1" in diff and "�" in diff


def test_the_repo_path_is_resolved_at_call_time() -> None:
    """A `from repo_resolver import resolve_repo_path` bound whatever was there at first import. Imported while
    a test had it patched, it kept the patch for the rest of the run and pointed later diff audits at a dead
    tmp dir (found while fixing #289: test_audit_api_packs before test_merge_hook_batch5)."""
    import auditor.diff_auditor as da

    assert not hasattr(da, "resolve_repo_path")


def test_hunk_identifiers_keep_content_lines_that_start_with_a_doubled_sign():
    # pack-ai-code-auditor-d34d51c0b0: "---"/"+++" were filtered as file headers, but a raw hunk has none,
    # so a removed "--retry_count" or an added "++counter" line lost its identifiers.
    raw = "@@ -1,2 +1,2 @@\n--- retry_count\n+++counter\n context_only\n"
    assert da._hunk_identifiers(raw) == {"retry_count", "counter"}


def test_run_diff_audit_joins_affected_files_with_safe_join(monkeypatch, tmp_path: Path) -> None:
    """pack-ai-code-auditor-178f90661d: step 3 must join rel_path with safe_join so a symlink swapped in
    after the initial containment pass cannot read outside the repository."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    (root / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    outside = tmp_path / "secret.py"
    outside.write_text("def leak():\n    return 'SECRET'\n", encoding="utf-8")
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,2 +1,2 @@\n def a():\n-    return 0\n+    return 1\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n"
        "@@ -1,2 +1,2 @@\n def b():\n-    return 0\n+    return 2\n"
    )
    extracted: list[str] = []

    def spy_extract(name, path):
        extracted.append(Path(path).name)
        if Path(path).name == "a.py":
            # Swap b.py to an escaping symlink after the initial containment pass has already approved both paths.
            (root / "b.py").unlink()
            (root / "b.py").symlink_to(outside)
        return []

    class FakeLLM:
        def __init__(self, **kw):
            pass

    monkeypatch.setattr(da.repo_resolver, "resolve_repo_path", lambda repo: root)
    monkeypatch.setattr(da, "extract_code_units", spy_extract)
    monkeypatch.setattr(da, "build_repo_briefing", lambda *a, **k: "")
    monkeypatch.setattr(da, "LLMClient", FakeLLM)
    monkeypatch.setattr(da, "run_static_checks_on_files", lambda *a, **k: [])

    da.run_diff_audit(RepoConfig(name="r", path=str(root)), diff)
    assert extracted == ["a.py"]
