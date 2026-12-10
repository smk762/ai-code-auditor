"""The fixer eval's quality block (#675): tree arithmetic and the existing detectors, no model."""
import subprocess

from auditor import fixer_quality as fq
from auditor import structure

A = b"import b\n\n\ndef f():\n    return b.g()\n"
B = b"def g():\n    return 1\n"


def _scan_must_not_run(sources):
    raise AssertionError("no Python file changed, so no structure scan")


def test_line_counts_added_removed_and_binary():
    assert fq.line_counts(b"a\nb\nc\n", b"a\nB\nc\nd\n") == (2, 1)
    assert fq.line_counts(None, b"x\ny\n") == (2, 0) and fq.line_counts(b"x\n", None) == (0, 1)
    assert fq.line_counts(b"\0\1", b"\0\2") == (0, 0)


def test_size_scope_and_the_reference_ratio():
    before = {"src/a.py": b"x = 1\n", "README.md": b"r\n", "tests/test_a.py": b"def test_a():\n    pass\n"}
    after = {**before, "src/a.py": b"x = 2\n", "README.md": b"r\ns\n", "tests/test_a.py": b"def test_a():\n    assert 1\n"}
    q = fq.measure(before, after, cited="src/a.py", reference=b"x = 2\n", scan=structure.scan_sources)
    assert (q["code_added"], q["code_removed"], q["test_added"], q["test_removed"]) == (2, 1, 1, 1)
    assert q["files"] == 3 and q["off_target"] == 1 and q["vs_reference"] == 1.5


def test_no_reference_or_an_empty_one_gives_no_ratio():
    before, after = {"a.md": b"x\n"}, {"a.md": b"y\n"}
    assert fq.measure(before, after, cited="a.md", scan=_scan_must_not_run)["vs_reference"] is None
    assert fq.measure(before, after, cited="a.md", reference=b"x\n", scan=_scan_must_not_run)["vs_reference"] is None


def test_only_workaround_comments_the_base_lacks_count():
    old = b"# HACK: old one\nx = 1\n"
    moved = b"y = 0\n# HACK: old one\nx = 1\n"
    q = fq.measure({"a.sh": old}, {"a.sh": moved}, cited="a.sh", scan=_scan_must_not_run)
    assert q["new_workarounds"] == 0
    q = fq.measure({"a.sh": old}, {"a.sh": moved + b"# workaround for the flaky upstream\n"}, cited="a.sh",
                   scan=_scan_must_not_run)
    assert q["new_workarounds"] == 1
    q = fq.measure({}, {"a.py": b"s = '# HACK: in a string'\n"}, cited="a.py", scan=structure.scan_sources)
    assert q["new_workarounds"] == 0


def test_a_new_cycle_and_a_new_private_import_are_counted():
    before = {"pkg/__init__.py": b"", "pkg/a.py": A.replace(b"import b", b"from pkg import b"), "pkg/b.py": B}
    after = {**before, "pkg/b.py": b"from pkg import a\nfrom pkg.a import _h\n\n\ndef g():\n    return 1\n",
             "pkg/a.py": before["pkg/a.py"] + b"\n\ndef _h():\n    return 2\n"}
    q = fq.measure(before, after, cited="pkg/b.py", scan=structure.scan_sources)
    assert q["new_cycles"] == 1 and q["new_private_imports"] == 1


def test_an_unreadable_or_failed_structure_scan_is_unknown_not_zero():
    before, after = {"m.py": b"x = 1\n"}, {"m.py": b"def (\n"}
    assert fq.measure(before, after, cited="m.py", scan=structure.scan_sources)["new_cycles"] is None
    q = fq.measure(before, {"m.py": b"x = 2\n"}, cited="m.py", scan=lambda s: {"error": "boom", "complete": False})
    assert q["new_cycles"] is None and q["new_private_imports"] is None


def test_a_missing_reference_blob_is_no_reference():
    def show(*a):
        raise subprocess.CalledProcessError(128, "git")
    assert fq.read_reference(None, "abc", "x.py", show) is None and fq.read_reference(None, "", "x.py", show) is None
