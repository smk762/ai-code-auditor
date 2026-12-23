"""A review's ``read_diff`` shows all of a PR, each change once (``fix_loop.ReviewDiff``)."""
from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

import pytest

from auditor import fix_loop, secret_screen


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "TZ": "UTC", "HOME": str(repo), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env,
                          input=None if stdin is None else stdin.encode()).stdout.decode()  # not text mode: \r stays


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


BREAKS = "\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def test_text_after_an_odd_line_break_keeps_its_mark(repo: Path) -> None:
    """Shown without one, it would read as code that was there before, or as a deletion."""
    _commit(repo, {"a.py": "x = 1\nold\x0c+kept\n", "crlf.txt": "a\r\nb\r\n"})
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    _commit(repo, {"a.py": "x = 1\n" + "".join(f"# n{c}-gone()\n" for c in BREAKS), "crlf.txt": "a\r\nc\r\n"})
    diff = fix_loop.ReviewDiff(repo)
    shown = diff.read("a.py").split("\n@@ ")[1].splitlines()[2:-1]
    assert shown == ["-old", "- +kept"] + ["+# n", "+ -gone()"] * len(BREAKS)
    assert " a\n-b\n+c\n" in diff.read("crlf.txt") and diff.left == {}


TOKENS = ("xai" + "-" + "EXAMPLEfake0" * 6, "AI" + "za" + ("SyEXAMPLEfake" * 3)[:35], "sk-" + "ant-api03-" + "EXAMPLEfakeKEY" * 6,
          "github_" + "pat_" + "11EXAMPLE0" * 8, "AKIA" + "IOSFODNN7EXAMPLE")
ROWS = [f"EXAMPLEfakeKEYbody{n}" * 3 for n in range(6)]
HEAD, FOOT = ("-----" + word + " RSA PRIVATE KEY-----" for word in ("BEGIN", "END"))


@pytest.mark.parametrize("added", [True, False])
@pytest.mark.parametrize("br", BREAKS)
def test_a_credential_beside_an_odd_line_break_is_still_replaced(repo: Path, br: str, added: bool) -> None:
    """However the breaks are shown, the screen on the way out finds what it finds on whole lines."""
    aws = "wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY"
    lines = [f"a = 1{br}{token}{br}b" for token in TOKENS]
    lines += [br.join([HEAD, "Proc-Type: 4,ENCRYPTED", *ROWS, FOOT]), f"aws_secret_access_key ={br}{aws}"]
    sides = ["x = 1\n", "x = 1\n" + "\n".join(lines) + "\n"]
    _commit(repo, {"a.py": sides[not added]})
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    _commit(repo, {"a.py": sides[added]})
    sent = secret_screen.screen_text(fix_loop.ReviewDiff(repo).read("a.py")).text
    assert not [t for t in (*TOKENS, *ROWS, aws) if t in sent]
    assert sent.count("<secret:") == len(lines)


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
