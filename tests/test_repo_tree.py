"""Mirrors.tree's contract: a name outside the scanned set is Unreadable, and stays outside the set."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import repo_tree
from auditor.repo_tree import Mirrors, MirrorTree, Unreadable


def test_an_unknown_repo_name_raises_unreadable_and_is_not_recorded_as_scanned(tmp_path: Path) -> None:
    mirrors = Mirrors({"demo": tmp_path / "no-mirror"}, {"checkout": "actions"})
    assert mirrors.known("actions") is False
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("actions")
    # A second lookup is the same contract, not a cached result of some other type.
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("actions")
    with pytest.raises(Unreadable, match="actions"):
        mirrors.tree("checkout")  # alias of a name that was never scanned
    assert mirrors.known("actions") is False
    assert mirrors.known("checkout") is False
    assert "actions" not in mirrors.names()
    # A scanned repo whose mirror can't be read stays known, and still raises Unreadable.
    assert mirrors.known("demo") is True
    with pytest.raises(Unreadable, match="demo"):
        mirrors.tree("demo")
    assert mirrors.known("demo") is True


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout


def _mirror(tmp_path: Path, files: dict[str, str]) -> MirrorTree:
    repo = tmp_path / "demo"
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(tmp_path, "init", "-q", "-b", "dev", str(repo))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "x")
    _git(repo, "update-ref", "refs/remotes/origin/dev", "HEAD")
    return MirrorTree(repo)


def test_an_oversized_blob_is_refused_before_it_is_read_into_memory(tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """``text`` capped the size only after ``git cat-file blob`` had buffered the whole object, so a big
    file (a weight, an archive, a video) was loaded into memory before being rejected. The size is now
    queried first and the blob never fetched when it is over the cap."""
    mirror = _mirror(tmp_path, {"small.txt": "hi\n", "big.txt": "x" * 100})
    monkeypatch.setattr(repo_tree, "MAX_FILE_BYTES", 16)
    fetched: list[str] = []
    git = mirror.git

    def recording(*args: str) -> bytes:
        fetched.append(" ".join(args))
        return git(*args)

    monkeypatch.setattr(mirror, "git", recording)
    with pytest.raises(Unreadable, match="over 16 bytes"):
        mirror.text("big.txt")
    # The cap did its job without the blob ever being read.
    assert not [c for c in fetched if c.startswith("cat-file blob ")]
    assert [c for c in fetched if c.startswith("cat-file -s ")]
    # A file inside the cap still reads, and a missing one is still Unreadable.
    assert mirror.text("small.txt") == "hi\n"
    with pytest.raises(Unreadable, match="not on origin/dev"):
        mirror.text("nope.txt")
