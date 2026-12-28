"""A scanned repo's tree at one commit, read-only: what the readiness checks (``auditor/repo_readiness.py``)
and the agent-doc reference check (``auditor/doc_refs.py``) read.

A :class:`MirrorTree` is a mirror's ``origin/dev`` through git objects (``rev-parse``, ``ls-tree``,
``cat-file``, ``log``, ``grep``): never the working tree, a fetch or a write. :class:`Mirrors` holds the other
scanned repos for what one repo says about another. Anything that can't be read raises :class:`Unreadable`,
which a caller reports as unknown, never as a pass or a fail.
"""
from __future__ import annotations

import subprocess
from pathlib import Path, PurePosixPath

from auditor.textio import decode_lenient

MAX_FILE_BYTES = 2_000_000
# Where the validator and test-env never look, so neither does a check.
SKIP_PARTS = frozenset({"node_modules", ".git", ".venv", "venv", "__pycache__", "fixtures", "testdata",
                        "site-packages", ".tox", "vendor", "third_party"})


def skipped(path: str) -> bool:
    return any(p in SKIP_PARTS for p in PurePosixPath(path).parts)


class Unreadable(Exception):
    """A file, tree or mirror that can't be read: whatever depended on it is unknown."""


class Tree:
    """What a check reads: the paths on a ref and their text. ``text`` raises :class:`Unreadable`."""

    sha = ""
    files: frozenset[str] = frozenset()

    def text(self, path: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def has(self, path: str) -> bool:
        return path in self.files


class DictTree(Tree):
    """An in-memory tree (fixtures): a ``None`` value is a file that can't be read."""

    def __init__(self, files: dict[str, str | None], sha: str = "fixture"):
        self._files = dict(files)
        self.files = frozenset(files)
        self.sha = sha

    def text(self, path: str) -> str:
        t = self._files.get(path)
        if t is None:
            raise Unreadable(f"{path}: can't be read")
        return t


class MirrorTree(Tree):
    """A mirror's ``origin/dev`` through git objects, or another commit or tree it holds (*rev*). Only reads:
    ``rev-parse``, ``ls-tree``, ``cat-file``."""

    def __init__(self, path: Path | None, rev: str = "origin/dev^{commit}"):
        if path is None or not (path / ".git").exists():
            raise Unreadable("no mirror for this repo")
        self.path = path
        try:
            self.sha = decode_lenient(self.git("rev-parse", "--verify", "-q", rev)).strip()
        except Unreadable as exc:
            raise Unreadable(f"the mirror has no {rev.partition('^')[0]}") from exc
        listing = self.git("ls-tree", "-r", "-z", "--name-only", self.sha)
        self.files = frozenset(p.decode("utf-8", errors="surrogateescape") for p in listing.split(b"\0") if p)
        self._cache: dict[str, str] = {}

    def git(self, *args: str) -> bytes:
        try:
            r = subprocess.run(["git", *args], cwd=self.path, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError) as exc:  # a timeout, or no git
            raise Unreadable(f"git {args[0]}: {exc}"[:300]) from exc
        if r.returncode != 0:
            raise Unreadable(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()[:200]}")
        return r.stdout

    def text(self, path: str) -> str:
        if path not in self._cache:
            if path not in self.files:
                raise Unreadable(f"{path}: not on origin/dev")
            # The size first: ``cat-file blob`` buffers the whole object in memory, so the cap only
            # bounds the read when it is checked before the blob is fetched.
            try:
                size = int(self.git("cat-file", "-s", f"{self.sha}:{path}"))
            except ValueError as exc:
                raise Unreadable(f"{path}: unreadable size") from exc
            if size > MAX_FILE_BYTES:
                raise Unreadable(f"{path}: over {MAX_FILE_BYTES} bytes")
            data = self.git("cat-file", "blob", f"{self.sha}:{path}")
            if len(data) > MAX_FILE_BYTES:  # the object grew past the announced size
                raise Unreadable(f"{path}: over {MAX_FILE_BYTES} bytes")
            self._cache[path] = data.decode("utf-8-sig", errors="replace")
        return self._cache[path]


class Mirrors:
    """The other scanned repos, for cross-repo imports and reusable workflows. ``tree`` raises
    :class:`Unreadable` for a repo with no readable mirror."""

    def __init__(self, paths: dict[str, Path] | None = None, aliases: dict[str, str] | None = None,
                 trees: dict[str, Tree] | None = None):
        self.paths = dict(paths or {})
        self.aliases = dict(aliases or {})
        self._trees: dict[str, Tree | Unreadable] = dict(trees or {})
        self.cache: dict[str, dict] = {}  # what a reader builds once per run (an index of each tree)

    def names(self) -> list[str]:
        """Every scanned repo and alias, readable or not."""
        return sorted(set(self.paths) | set(self._trees) | set(self.aliases))

    def known(self, name: str) -> bool:
        """A scanned repo (readable or not), as opposed to one outside the set, such as ``actions``."""
        return self.aliases.get(name, name) in self.paths or self.aliases.get(name, name) in self._trees

    def tree(self, name: str) -> Tree:
        name = self.aliases.get(name, name)
        if name not in self._trees:
            # A name outside the scanned set (``actions``) is not a missing mirror. Raising here, and not
            # recording it, keeps ``known`` false so a later caller does not treat it as scanned-but-unreadable.
            if name not in self.paths:
                raise Unreadable(f"{name}: no mirror for this repo")
            try:
                self._trees[name] = MirrorTree(self.paths[name])
            except Unreadable as exc:
                self._trees[name] = exc
        got = self._trees[name]
        if isinstance(got, Unreadable):
            raise Unreadable(f"{name}: {got}")
        return got
