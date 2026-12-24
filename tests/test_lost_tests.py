"""auditor/lost_tests.py: which tests a change removed, and that the fix loop hands over no work that lost one."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import lost_tests

PY = "def test_a():\n    assert 1\n\n\nclass TestB:\n    async def test_c(self):\n        pass\n"


def _lost(before: dict[str, str], after: dict[str, str], **sides: dict[str, str]) -> list[tuple[str, str]]:
    trees = {k: (lambda p, t=t: t.get(p, "")) for k, t in sides.items()}
    paths = {*before, *after, *(p for t in sides.values() for p in t)}
    return lost_tests.lost(paths, lambda p: after.get(p, ""), lambda p: before.get(p, ""), **trees)


@pytest.mark.parametrize(("path", "text", "want"), [
    ("tests/test_a.py", PY, {"test_a", "TestB::test_c"}),
    ("tests/test_a.py", "if 1:\n    def test_a():\n        def test_inner():\n            pass\n", {"test_a"}),
    ("tests/test_a.py", "SRC = '''\ndef test_quoted():\n    pass\n'''\n", set()),
    ("tests/test_a.py", "def test_a(:\n    pass\ndef test_b():\n", {"test_a", "test_b"}),  # doesn't parse
    ("a.test.ts", "it(\"does x\", () => {});\n  test.only('y', f);\ntest.each([1])(`z ${1}`, f);\n",
     {"does x", "y", "z ${1}"}),
    ("a.test.ts", "it.skip(\"does x\", f);\ntest.todo(\"y\");\n", set()),  # a skipped one no longer runs
    ("m_test.go", "func TestX(t *testing.T) {}\nfunc helper() {}\nfunc FuzzY(f *testing.F) {}\n", {"TestX", "FuzzY"}),
    ("src/m.rs", "#[test]\nfn a() {}\n#[tokio::test]\n#[ignore]\nasync fn b() {}\nfn c() {}\n", {"a", "b"}),
    ("tests/data.json", "{}", set()),
])
def test_the_tests_a_file_defines(path: str, text: str, want: set[str]) -> None:
    assert lost_tests.may_hold_tests(path) and lost_tests.names(path, text) == want


def test_a_test_is_lost_when_it_is_gone_or_renamed_never_when_it_moved() -> None:
    a, b = "tests/test_a.py", "tests/test_b.py"
    one, two = "def test_one():\n    pass\n", "def test_two():\n    pass\n"
    assert _lost({a: one + two}, {a: one + two + "def test_new():\n    pass\n"}) == []
    assert _lost({a: one + two}, {a: one}) == [(a, "test_two")]
    assert _lost({a: one}, {a: two}) == [(a, "test_one")]
    assert _lost({a: one}, {}) == [(a, "test_one")]
    assert _lost({a: one + two}, {a: one, b: two}) == []
    assert _lost({a: one}, {a: "class TestX:\n    def test_one(self):\n        pass\n"}) == []
    assert _lost({a: one, b: one}, {b: one}) == [(a, "test_one")]  # its namesake was there all along


def test_a_merge_keeps_what_both_sides_have_or_one_added_and_may_drop_what_one_deleted() -> None:
    f = "tests/test_a.py"

    def tests(*names: str) -> dict[str, str]:
        return {f: "".join(f"def test_{n}():\n    pass\n" for n in names)}

    base, ours, theirs = tests("both", "we_dropped", "they_dropped"), tests("both", "they_dropped", "ours"), \
        tests("both", "we_dropped", "theirs")
    assert _lost(ours, tests("both", "ours", "theirs"), other=theirs, base=base) == []
    assert _lost(ours, tests("both"), other=theirs, base=base) == [(f, "test_ours"), (f, "test_theirs")]
    assert _lost(ours, tests("ours", "theirs"), other=theirs, base=base) == [(f, "test_both")]


def test_a_tree_git_cannot_read_is_an_error_never_nothing_lost(tmp_path: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        lost_tests.in_worktree(tmp_path)
