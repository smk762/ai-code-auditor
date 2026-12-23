"""A diff is screened by the files it was made from (``auditor/secret_diff.py``), and a review reads all of it."""
from __future__ import annotations

import itertools
import subprocess
import time
from pathlib import Path

import pytest

from auditor import secret_diff, fix_loop, secret_screen

ROWS = [f"EXAMPLEfakeKEYbody{n}" * 3 for n in range(12)]
KEY = "\n".join(["-----BEGIN " + "RSA PRIVATE KEY-----", *ROWS, "-----END " + "RSA PRIVATE KEY-----"])
HIDDEN = "<secret:line>"


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "TZ": "UTC", "HOME": str(repo), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env,
                          input=None if stdin is None else stdin.encode()).stdout.decode()  # not text mode: \r stays


def _screen(repo: Path, *args: str) -> str:
    def read(blob: str) -> str | None:
        return _git(repo, "cat-file", "blob", blob)
    return secret_diff.screen_diff(_git(repo, "diff", "--no-color", *args), read)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "dev")
    return path


def _commit(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).write_text(text, newline="")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "x")


def test_a_diff_without_a_credential_comes_back_as_git_wrote_it(repo: Path) -> None:
    before = {"a.py": "def f():\n" + "".join(f"    x{n} = {n}\n" for n in range(20)) + "    return 1",
              "crlf.txt": "a\r\nb\r\n", "odd.txt": "a\x0cb\nc\rd\n\ne\n", "gone.py": "x = 1\n", "é ü.txt": "ü\n",
              "sql.txt": "-- a comment\n++ b\n@@ -1 +1 @@\nindex 1234567..1234567 100644\nz\n", "old.py": "k = 1\n" * 9}
    _commit(repo, before)
    (repo / "gone.py").unlink()
    (repo / "old.py").rename(repo / "new.py")
    _commit(repo, {"a.py": before["a.py"].replace("x15 = 15", "x15 = 0") + "\n", "crlf.txt": "a\r\nc\r\n",
                   "odd.txt": "a\x0cB\nc\rd\n\nE\n", "é ü.txt": "u\n", "made.py": "y = 1", "empty": "",
                   "sql.txt": before["sql.txt"].replace("-- a", "-- b").replace("++ b", "++ c"),
                   "new.py": "k = 1\n" * 8 + "k = 2\n"})
    raw = _git(repo, "diff", "--no-color", "-M", "HEAD~1", "HEAD")
    assert raw.count("\n@@ ") >= 8 and "rename to new.py" in raw and "@@ def f():" in raw
    assert _screen(repo, "-M", "HEAD~1", "HEAD") == raw


def test_a_hunk_that_holds_part_of_a_credential_shows_none_of_it(repo: Path) -> None:
    text = f'K = """{KEY}"""\nAFTER = 1\n'
    _commit(repo, {"conf.py": text})
    _commit(repo, {"conf.py": text.replace("AFTER = 1", "AFTER = 2")})
    raw, got = _git(repo, "diff", "HEAD~1", "HEAD"), _screen(repo, "HEAD~1", "HEAD")
    assert "fakeKEY" in raw and "fakeKEY" not in got  # git's own hunk starts inside the key
    assert "-AFTER = 1\n+AFTER = 2" in got and got.count("\n") == raw.count("\n")


@pytest.mark.parametrize("back", [False, True])
def test_a_context_line_and_a_heading_are_hidden_when_either_side_hides_them(repo: Path, back: bool) -> None:
    """Only one side holds the header that makes the lines under it a key."""
    tail = "".join(f"v{n} = {n}\n" for n in range(9))
    whole, part = f"TOP = 1\n{KEY}\n{tail}", "TOP = 1\n" + KEY.split("\n", 1)[1] + f"\n{tail}"
    texts = [whole + "end = 1\n", part + "end = 2\n"]
    _commit(repo, {"a.txt": texts[back]})
    _commit(repo, {"a.txt": texts[not back]})
    assert "fakeKEY" in _git(repo, "diff", "HEAD~1", "HEAD")
    got = _screen(repo, "HEAD~1", "HEAD")
    assert "fakeKEY" not in got and " TOP = 1" in got and "+end = " in got


def test_a_change_inside_a_credential_is_marked_never_blank(repo: Path) -> None:
    """A reviewer who saw blank lines would pass a change nobody showed them."""
    _commit(repo, {"k.pem": KEY + "\n"})
    _commit(repo, {"k.pem": KEY.replace(ROWS[6], "fakeKEYother" * 4 + "\nadded in the middle") + "\n"})
    got = _screen(repo, "HEAD~1", "HEAD").split("\n@@ ")[1].splitlines()[1:]
    assert got == [f" {HIDDEN}"] * 3 + [f"-{HIDDEN}"] + [f"+{HIDDEN}"] * 2 + [f" {HIDDEN}"] * 3


def test_a_heading_stays_when_no_credential_is_near(repo: Path) -> None:
    """Also when the PR itself changes the line git repeats."""
    body = "def f():\n" + "".join(f"    x{n} = {n}\n" for n in range(20))
    _commit(repo, {"a.py": body})
    _commit(repo, {"a.py": body.replace("def f", "def g").replace("x15 = 15", "x15 = 0")})
    raw = _git(repo, "diff", "HEAD~1", "HEAD")
    assert raw.count("@@ def f():") == 1 and _screen(repo, "HEAD~1", "HEAD") == raw


def test_a_big_file_changed_in_many_places_is_fast_and_a_binary_one_is_never_read(repo: Path) -> None:
    text = "".join(f"def f{n}():\n" + "    a = 1\n" * 9 + f"    return {n}\n\n\n" for n in range(3000))
    _commit(repo, {"a.py": text, "b.bin": "\0one"})
    _commit(repo, {"a.py": text.replace("    return ", "    return 1 + "), "b.bin": "\0two"})
    reads: list[str] = []

    def read(blob: str) -> str:
        reads.append(blob)
        return _git(repo, "cat-file", "blob", blob)

    raw = _git(repo, "diff", "HEAD~1", "HEAD")
    start = time.perf_counter()
    assert secret_diff.screen_diff(raw, read) == raw and len(reads) == 2 and "Binary files" in raw
    assert time.perf_counter() - start < 5  # a scan of the file for each heading took ~10 s


def test_a_line_whose_file_cant_be_read_is_hidden(repo: Path) -> None:
    _commit(repo, {"a.py": "x = 1\n"})
    _commit(repo, {"a.py": "x = 2\n"})
    got = secret_diff.screen_diff(_git(repo, "diff", "HEAD~1", "HEAD"), lambda blob: None)
    assert f"-{HIDDEN}\n+{HIDDEN}" in got and "x = " not in got
    assert secret_screen.PLACEHOLDER_RE.fullmatch(HIDDEN)


KINDS = ("none", "file", "link", "dir", "sub1", "sub2")
NAMES = ("plain", "deep/er", "st*r", "se[1]t", "qu?ry", "back\\slash", "sp ace")
DECOYS = ("star", "se1t", "quxry", "backslash")  # what an unescaped name would match as a pattern


def _entries(name: str, kind: str, blob: str, target: str) -> list[str]:
    return {"none": [], "file": [f"100644 {blob}\t{name}"], "link": [f"120000 {target}\t{name}"],
            "dir": [f"100644 {blob}\t{name}/in.py", f"100644 {target}\t{name}/sub/in*.py"],
            "sub1": [f"160000 {'1' * 40}\t{name}"], "sub2": [f"160000 {'2' * 40}\t{name}"]}[kind]


def test_the_files_of_a_diff_read_one_at_a_time_add_up_to_the_whole_diff(repo: Path) -> None:
    """Every change of kind under one name: nothing the PR changes is missing from the per-file reads or in two of
    them. A PR's own ``.gitmodules`` can't leave a submodule out."""
    blob, target = (_git(repo, "hash-object", "-w", "--stdin", stdin=t).strip() for t in ("x = 1\n", "elsewhere"))
    modules = _git(repo, "hash-object", "-w", "--stdin", stdin="".join(
        f'[submodule "m{i}"]\n\tpath = "{n}"\n\turl = https://example.com/x\n\tignore = all\n'.replace("\\", "\\\\")
        for i, n in enumerate(NAMES))).strip()

    def commit(kinds: dict[str, str], decoy: str, *parent: str) -> str:
        rows = [f"100644 {modules}\t.gitmodules", *(f"100644 {decoy}\t{d}/in.py" for d in DECOYS)]
        for name, kind in kinds.items():
            rows += _entries(name, kind, blob, target)
        _git(repo, "read-tree", "--empty")
        _git(repo, "-c", "core.quotePath=false", "update-index", "-z", "--index-info", stdin="\0".join(rows) + "\0")
        args = [x for p in parent for x in ("-p", p)]
        return _git(repo, "commit-tree", _git(repo, "write-tree").strip(), *args, "-m", "x").strip()

    for was, now in itertools.permutations(KINDS, 2):
        base = commit(dict.fromkeys(NAMES, was), blob)
        head = commit(dict.fromkeys(NAMES, now), target, base)
        _git(repo, "update-ref", "refs/remotes/origin/dev", base)
        _git(repo, "update-ref", "--no-deref", "HEAD", head)
        (repo / ".gitmodules").write_text(_git(repo, "show", f"{head}:.gitmodules"))
        diff = fix_loop.ReviewDiff(repo)
        whole = _git(repo, "diff", "--no-renames", "--ignore-submodules=none", base, head)
        parts = [diff.read(path) for path in diff.files]
        heads = sorted(ln for part in parts for ln in part.splitlines() if ln.startswith("diff --git "))
        want = [ln for ln in whole.splitlines() if ln.startswith("diff --git ")]
        assert heads == sorted(want) and len(want) >= len(NAMES) + len(DECOYS), (was, now)
        body = sorted(ln for part in parts for ln in part.splitlines()[2:-1])
        assert body == sorted(whole.splitlines()), (was, now)
        assert diff.left == {}, (was, now)
