"""auditor/lost_tests.py: which tests a change removed, and that the fix loop hands over no work that lost one."""
from __future__ import annotations

import os
import subprocess
import time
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
    ("a.test.ts", "it.each([\n  [1, \"a)\"], // don't\n  [2, `b`],\n])(\"adds %i\", f);\n", {"adds %i"}),
    ("a.test.ts", "it.each(Object.entries(d()))(\"x %s\", f);\nit.skipIf(!ok(1))(\"y\", f);\n", {"x %s", "y"}),
    ("a.test.ts",
     "it.skipIf((/)/).test(s))(\"paren in regex\", f);\n"
     "it.each([[/don't/], [/http:\\/\\//], [/[/)]\\]/i]])(\"regex table %s\", f);\n"
     "it.skipIf(a / b / c > 1)(\"division\", f);\n",
     {"paren in regex", "regex table %s", "division"}),
    ("a.test.ts", "it.each`\n a | b\n ${1} | ${f(\")\")}\n`(\"t $a\", f);\n", {"t $a"}),
    ("a.test.ts", "it(relative(ROOT, file), () => {\n});\n", {"relative(ROOT, file), () => {"}),
    ("a.test.ts", "it.each([\n" + "  [1, 2],\n" * 900 + "])(\"long\", f);\n", {"it.each(["}),
    ("a.spec.ts", "test.beforeEach(async () => {});\ntest.use({ a: 1 });\ntest('don\\'t', f);\n", {"don't"}),
    ("contracts/test/M.t.sol", "contract M {\n  function setUp() public {}\n  function test_Mint() public {}\n}\n", {"test_Mint"}),
    ("tests/test_a.py", "try:\n    pass\nexcept E:\n    def test_a(): pass\nmatch x:\n    case 1:\n        def test_b(): pass\n",
     {"test_a", "test_b"}),
    ("tests/test_a.py", "if x:\n    pass\n" + "elif x:\n    pass\n" * 1500 + "def test_a(): pass\n", {"test_a"}),
    ("m_test.go", "func (s *Suite) TestZ() {}\n", {"TestZ"}),
    ("m_test.go", "func TestX(t *testing.T) {}\nfunc helper() {}\nfunc FuzzY(f *testing.F) {}\n", {"TestX", "FuzzY"}),
    ("src/m.rs", "#[test]\nfn a() {}\n#[tokio::test]\n#[ignore]\nasync fn b() {}\nfn c() {}\n", {"a", "b"}),
    ("tests/data.json", "{}", set()),
])
def test_the_tests_a_file_defines(path: str, text: str, want: set[str]) -> None:
    got = lost_tests.names(path, text)
    assert lost_tests.may_hold_tests(path) and set(got) == want and len(got) == len(want)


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
    cls = "class Test{}:\n    def test_ok(self):\n        pass\n"
    assert len(_lost({a: cls.format("A") + cls.format("B")}, {a: cls.format("C")})) == 1  # one new excuses one
    js = "a.test.ts"
    assert _lost({js: 'it("x", f);\nit("x", g);\n'}, {js: 'it("x", f);\n'}) == [(js, "x")]
    assert _lost({js: "it('don\\'t', f);\n"}, {js: 'it("don\'t", f);\n'}) == []  # what a formatter does
    assert _lost({js: 'it("x", f);\n'}, {js: 'it.skip("x", f);\n'}) == [(js, "x")]


def test_a_merge_keeps_what_both_sides_have_or_one_added_and_may_drop_what_one_deleted() -> None:
    f = "tests/test_a.py"

    def tests(*names: str) -> dict[str, str]:
        return {f: "".join(f"def test_{n}():\n    pass\n" for n in names)}

    base, ours, theirs = tests("both", "we_dropped", "they_dropped"), tests("both", "they_dropped", "ours"), \
        tests("both", "we_dropped", "theirs")
    assert _lost(ours, tests("both", "ours", "theirs"), other=theirs, base=base) == []
    assert _lost(ours, tests("both"), other=theirs, base=base) == [(f, "test_ours"), (f, "test_theirs")]
    assert _lost(ours, tests("ours", "theirs"), other=theirs, base=base) == [(f, "test_both")]


def test_a_submodule_and_a_name_that_is_no_text_do_not_stop_the_check(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=tmp_path,
                       check=True, capture_output=True, timeout=60)

    git("init", "-q")
    odd = tmp_path / os.fsdecode(b"tests/test_\xff.py")
    odd.parent.mkdir()
    odd.write_text(PY)
    git("add", "-A")
    git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},tests/sub")
    git("commit", "-q", "-m", "x")
    odd.write_text("x = 1\n")
    assert [n for _p, n in lost_tests.in_worktree(tmp_path)] == ["TestB::test_c", "test_a"]


@pytest.mark.parametrize("text", ["#[test]\n" * 20_000, "it.each([\n" * 3_000, "it(\"" * 20_000, "(" * 50_000])
def test_hostile_files_are_read_in_time(text: str) -> None:
    began = time.monotonic()
    for path in ("tests/a.test.ts", "tests/a.rs", "tests/test_a.py", "a_test.go", "a.t.sol"):
        lost_tests.names(path, text)
    assert time.monotonic() - began < 20


def test_a_tree_git_cannot_read_is_an_error_never_nothing_lost(tmp_path: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        lost_tests.in_worktree(tmp_path)


def test_a_table_followed_by_a_gap_longer_than_200_characters_still_names_its_test() -> None:
    # the whitespace after `.each(table)` is skipped past in full, however many blank lines separate it from the title
    text = "it.each([[1]])" + "\n" * 300 + "(\"after blank lines\", f);\n"
    assert lost_tests.names("a.test.ts", text) == ["after blank lines"]
