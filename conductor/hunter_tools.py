"""Read-only repo tools for the hunter tool loop (#210): ``read_file``, ``grep`` and ``list_dir``.

A hunter reads its task's repo the way the rest of the auditor reads a mirror: from git objects at one
commit of ``origin/dev``, never the working tree, and nothing here writes. Every read is ``git show`` /
``git ls-tree`` / ``git grep`` against the commit the reader pinned when it was made, so one task sees one
tree even if the mirror syncs mid-task.

Confinement: a path the model names is relative to the repo root. An absolute path, a ``..`` component, a
NUL, a home-relative ``~`` path or a pathspec-magic ``:`` start is refused before git sees it. Git itself
never follows a symlink inside a tree, so ``link/secret`` through a symlinked directory is simply not
found; a path that *is* a symlink (mode 120000) or a submodule (160000) is refused by name, so its target
text is never offered as the file.

Output: every result is cut to the reader's byte cap and put in an untrusted-data block
(:mod:`auditor.untrusted`): a repo's text is data to the model, never instructions. The cut note sits
outside the block, since it is ours.

Credentials: a file is screened whole (:mod:`auditor.secret_screen`) before any of its lines are picked, by
``read_file`` and by ``grep``. The screen every request passes through later sees only the lines picked.

``run_tests`` from the issue is left out on purpose: running a repo's tests needs an exported tree and a
dependency venv whose install needs the network (``auditor/netns.py`` isolates only the test run, after
the install), takes minutes per repo, and runs JS/Go projects unisolated (a CLAUDE.md known gap). None of
that is cheap or read-only enough for a hunter.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from auditor import secret_screen, untrusted

REF = "origin/dev"
MAX_RESULT_BYTES = 12_000
MAX_READ_LINES = 400
MAX_GREP_LINES = 200
MAX_GREP_LINE_CHARS = 300
MAX_DIR_ENTRIES = 400
MAX_PATTERN_CHARS = 500
GIT_TIMEOUT_S = 30
_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")


class ToolError(ValueError):
    """A refused or failed tool call: its message goes back to the model as an error result."""


@dataclass(slots=True)
class ToolOutput:
    text: str          # what the model gets (wrapped, cut)
    raw_bytes: int     # size before the cut
    truncated: bool


def _screened_lines(data: bytes) -> list[str]:
    """A whole file's lines with its credentials replaced: the same count, so every line keeps its number."""
    return secret_screen.screen_text(data.decode("utf-8", "replace"), cache=False).text.split("\n")


def confine(path: str, *, allow_root: bool = False) -> str:
    """*path* as a clean repo-relative POSIX path, or ToolError. '' is the root (only with *allow_root*)."""
    if not isinstance(path, str):
        raise ToolError("path must be a string")
    p = path.strip()
    if "\x00" in p:
        raise ToolError("path holds a NUL byte")
    if p.startswith(("/", "\\", "~")) or _DRIVE.match(p):
        raise ToolError(f"absolute paths are refused: name a path relative to the repo root ({p!r})")
    if p.startswith(":"):
        raise ToolError("a path may not start with ':'")
    parts = [x for x in PurePosixPath(p.replace("\\", "/")).parts if x not in ("", ".")]
    if ".." in parts:
        raise ToolError(f"'..' is refused: the tools read inside the repo only ({p!r})")
    clean = "/".join(parts)
    if not clean and not allow_root:
        raise ToolError("name a file")
    return clean


def _glob(glob: str | None) -> str | None:
    if glob is None or not str(glob).strip():
        return None
    g = str(glob).strip()
    if "\x00" in g or g.startswith(("/", "\\", "~", ":")) or _DRIVE.match(g):
        raise ToolError(f"glob must be relative to the repo root, with no pathspec magic ({g!r})")
    if ".." in PurePosixPath(g).parts:
        raise ToolError(f"'..' is refused in a glob ({g!r})")
    return g


class RepoReader:
    """The three read-only tools over one commit of *ref* in the git repo at *repo_path*."""

    def __init__(self, repo_path: str | Path, *, ref: str = REF, max_result_bytes: int = MAX_RESULT_BYTES):
        self.root = Path(repo_path)
        self.max_result_bytes = max_result_bytes
        if not (self.root / ".git").exists() and not (self.root / "HEAD").exists():
            raise ToolError(f"not a git repo: {self.root}")
        out = self._git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        sha = out.stdout.decode().strip()
        if out.returncode != 0 or not sha:
            raise ToolError(f"{ref} does not resolve in {self.root}")
        self.ref = ref
        self.sha = sha

    # ── git ──────────────────────────────────────────────────────────────────
    def _git(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
        try:
            return subprocess.run(
                ["git", "-C", str(self.root), "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", *args],
                capture_output=True, timeout=GIT_TIMEOUT_S, env=env, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolError(f"git timed out after {GIT_TIMEOUT_S}s") from exc

    def _entry(self, path: str) -> tuple[str, str] | None:
        """(mode, type) of *path* in the pinned tree, or None when it isn't there."""
        out = self._git("ls-tree", "--full-tree", "-z", self.sha, "--", path)
        if out.returncode != 0:
            return None
        for rec in out.stdout.split(b"\x00"):
            if not rec:
                continue
            meta, _, name = rec.partition(b"\t")
            if name.decode("utf-8", "replace") == path:
                mode, typ, _ = meta.decode().split(" ", 2)
                return mode, typ
        return None

    def _checked(self, path: str, want: str) -> str:
        entry = self._entry(path)
        if entry is None:
            raise ToolError(f"no such path on {self.ref}: {path}")
        mode, typ = entry
        if mode == "120000":
            raise ToolError(f"{path} is a symlink: refused (the tools read inside the repo only)")
        if mode == "160000":
            raise ToolError(f"{path} is a submodule: refused")
        if typ != want:
            raise ToolError(f"{path} is a {'directory' if typ == 'tree' else 'file'}, not a "
                            f"{'directory' if want == 'tree' else 'file'}")
        return path

    def _wrap(self, text: str, note: str = "") -> ToolOutput:
        raw = text.encode("utf-8", "replace")
        cut = len(raw) > self.max_result_bytes
        body = raw[: self.max_result_bytes].decode("utf-8", "ignore") if cut else text
        tail = f"\n[cut: showed {self.max_result_bytes} of {len(raw)} bytes]" if cut else ""
        head = f"{note}\n" if note else ""
        return ToolOutput(text=f"{head}{untrusted.block(body)}{tail}", raw_bytes=len(raw), truncated=cut)

    # ── tools ────────────────────────────────────────────────────────────────
    def read_file(self, path: str, start: int | None = None, end: int | None = None) -> ToolOutput:
        path = self._checked(confine(path), "blob")
        out = self._git("show", "--no-textconv", f"{self.sha}:{path}")
        if out.returncode != 0:
            raise ToolError(f"could not read {path}")
        data = out.stdout
        if b"\x00" in data[:8000]:
            raise ToolError(f"{path} is binary: not shown")
        # lines end at "\n" only, as grep -n counts them: splitlines() also splits on \f, \v, \x1c-\x1e, \x85,
        #   and  , so a file with a form feed got numbers that pointed past what grep found
        lines = _screened_lines(data)
        if lines and lines[-1] == "":
            lines.pop()
        total = len(lines)
        try:
            lo = max(1, int(start or 1))
            hi = int(end) if end else lo + MAX_READ_LINES - 1
        except (TypeError, ValueError) as exc:
            raise ToolError("start and end are line numbers") from exc
        hi = min(total, hi, lo + MAX_READ_LINES - 1)
        if total and lo > total:
            raise ToolError(f"{path} has {total} lines; start {lo} is past the end")
        if total and hi < lo:
            raise ToolError(f"end {hi} is before start {lo}: name a range with end >= start")
        body = "\n".join(f"{n}: {lines[n - 1]}" for n in range(lo, hi + 1))
        return self._wrap(body, f"lines {lo}-{hi} of {total}")

    def grep(self, pattern: str, glob: str | None = None) -> ToolOutput:
        if not isinstance(pattern, str) or not pattern:
            raise ToolError("pattern is required")
        if len(pattern) > MAX_PATTERN_CHARS:
            raise ToolError(f"pattern longer than {MAX_PATTERN_CHARS} characters")
        g = _glob(glob)
        args = ["grep", "-n", "-I", "-E", "--no-color", "-e", pattern, self.sha, "--"]
        if g:
            args.append(g)
        out = self._git(*args)
        if out.returncode == 1:
            return self._wrap("", "no matches")
        if out.returncode != 0:
            raise ToolError(f"grep failed: {out.stderr.decode('utf-8', 'replace')[:200]}")
        prefix = f"{self.sha}:"
        # lines end at "\n" only, as read_file counts them: splitlines() also splits on \f, \v, \x1c-\x1e,
        # \x85, U+2028 and U+2029, so one match became several and the count and the line cap were spent on fragments
        text = out.stdout.decode("utf-8", "replace")
        recs = text.split("\n")
        if recs and recs[-1] == "":
            recs.pop()
        shown = [raw.removeprefix(prefix) for raw in recs[:MAX_GREP_LINES]]
        shown = [line[:MAX_GREP_LINE_CHARS] for line in self._screened_hits(shown, g)]
        note = f"{len(recs)} matching lines" + (f", first {MAX_GREP_LINES} shown" if len(recs) > len(shown) else "")
        return self._wrap("\n".join(shown), note)

    def _screened_hits(self, hits: list[str], glob: str | None) -> list[str]:
        """*hits* (``path:line:text``) with each line taken from its screened file, for the files that may hold a
        credential of several lines. Any other kind fits on its line, where the request's own screen finds it."""
        out = self._git("grep", "-l", "-z", "-I", "-F", "-e", secret_screen.MULTILINE_MARK, self.sha, "--",
                        *([glob] if glob else []))
        if out.returncode not in (0, 1):
            raise ToolError("grep failed: its matches could not be screened")
        for name in out.stdout.decode("utf-8", "replace").split("\x00"):
            path = name.removeprefix(f"{self.sha}:")
            at = re.compile(re.escape(path) + r":(\d+):")
            if not path or not any(at.match(h) for h in hits):
                continue
            blob = self._git("show", "--no-textconv", f"{self.sha}:{path}")
            if blob.returncode != 0:
                raise ToolError(f"grep failed: {path} could not be screened")
            lines = _screened_lines(blob.stdout)
            # a number past the end is another file's hit, whose name starts like this one's
            hits = [f"{m.group(0)}{lines[int(m.group(1)) - 1]}" if (m := at.match(h)) and int(m.group(1)) <= len(lines)
                    else h for h in hits]
        return hits

    def list_dir(self, path: str = "") -> ToolOutput:
        p = confine(path or "", allow_root=True)
        if p:
            self._checked(p, "tree")
        out = self._git("ls-tree", "--full-tree", "-z", self.sha, "--", f"{p}/" if p else ".")
        if out.returncode != 0:
            raise ToolError(f"could not list {p or '/'}")
        names = []
        for rec in out.stdout.split(b"\x00"):
            if not rec:
                continue
            meta, _, name = rec.partition(b"\t")
            mode = meta.decode().split(" ", 1)[0]
            base = name.decode("utf-8", "replace").rsplit("/", 1)[-1]
            suffix = {"040000": "/", "120000": " (symlink)", "160000": " (submodule)"}.get(mode, "")
            names.append(base + suffix)
        shown = names[:MAX_DIR_ENTRIES]
        note = f"{len(names)} entries" + (f", first {MAX_DIR_ENTRIES} shown" if len(names) > len(shown) else "")
        return self._wrap("\n".join(shown), note)

    def has_file(self, path: str) -> bool:
        """Whether *path* (repo-relative, confined as the tools confine it) is a regular file in the pinned tree."""
        try:
            entry = self._entry(confine(path))
        except ToolError:
            return False
        return entry is not None and entry[1] == "blob" and entry[0] not in ("120000", "160000")

    def call(self, name: str, args: dict) -> ToolOutput:
        """Run tool *name* with the model's *args*; ToolError for anything refused."""
        if not isinstance(args, dict):
            raise ToolError("tool input must be an object")
        if name == "read_file":
            return self.read_file(args.get("path", ""), args.get("start"), args.get("end"))
        if name == "grep":
            return self.grep(args.get("pattern", ""), args.get("glob"))
        if name == "list_dir":
            return self.list_dir(args.get("path", ""))
        raise ToolError(f"unknown tool {name!r}")


TOOLS: list[dict] = [
    {
        "name": "read_file",
        "description": ("Read lines of a file on the repo's dev branch. Lines come back numbered. At most "
                        f"{MAX_READ_LINES} lines per call: page with start/end."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repo root"},
                "start": {"type": "integer", "description": "First line (1-based), default 1"},
                "end": {"type": "integer", "description": "Last line, inclusive"},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "grep",
        "description": ("Search the repo's dev branch with an extended regex (git grep -E). Returns "
                        "path:line:text, at most 200 lines. Narrow it with a glob such as '*.py' or 'src/**'."),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Extended regular expression"},
                "glob": {"type": "string", "description": "Optional pathspec glob relative to the repo root"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_dir",
        "description": "List a directory on the repo's dev branch ('' for the root). Directories end in '/'.",
        "input_schema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory relative to the repo root"}},
            "required": [],
            "additionalProperties": False,
        },
    },
]
