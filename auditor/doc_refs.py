"""Agent docs that name code which is gone: the readiness check ``doc_refs``.

An agent doc is read by every session, and it rots silently: a file moves, a function is renamed, a command
is dropped, and the doc still sends agents there. This reads each scanned repo's agent docs from its
mirror's ``origin/dev`` (git objects only, like the rest of ``auditor.repo_readiness``) and resolves what
they name against the same commit. No model, no network.

The docs: ``AGENTS.md``, ``CLAUDE.md`` and ``GEMINI.md`` anywhere in the tree (not under fixtures or vendored
code), ``.cursor/rules/``, ``.claude/commands|agents|skills/`` and ``.github/copilot-instructions.md``. Our own
generated agent-packs block and HTML comments are left out.

What is read as a reference, in inline code, link targets and fenced blocks:

===========  ==============================================================================================
``path``     a token with a directory in it (``auditor/work.py``, ``tests/test_a.py::test_b``). It resolves
             as a file or directory from the repo's root or the doc's directory, as the tail of a longer
             path, or as a project template's copy. ``../<repo>/…`` is read in that repo's mirror, and a
             ``::name`` on a Python file must be defined in it
``link``     a markdown link's relative target, from the doc's directory or the root
``symbol``   ``module.name`` where ``module`` is a Python file in the tree: ``name`` must be defined,
             assigned or imported in it, be a submodule, or (a gate or config key that shares a module's
             name) be written out in the source
``command``  a subcommand of a console script the repo declares (``[project.scripts]``): it must be a
             quoted string in the repo's Python
``route``    ``GET /a/b``: the path up to its first parameter must be in this repo's source, or in
             another scanned repo's (its API, called from here)
===========  ==============================================================================================

Precision comes first: a miss costs nothing, a false alarm opens a pack. So a reference is judged only
when it is anchored in the repo, and these are skipped, never failed: a bare name (``cli.py``, ``out/``), a
path whose first segment is no directory here (``origin/dev``, an ``owner/repo`` slug, a MIME type), a host
path, a glob, a placeholder (``tests/test_x.py``, ``a/.../b.py``), a gitignored path, a dotted name whose
module isn't a file here, a script the repo doesn't declare, and a route whose first segment the repo
never names.

A doc also names files in the repos beside it ("argus-halo's ``scripts/check.sh``"). A path missing here
resolves when a scanned repo the same lines name has it. Otherwise the repo's own history decides: a path
that was on the branch and is gone was deleted or moved, so the reference is dead; one that never was
resolves if any scanned repo has it. A reference into another repo that can't be read is unknown.

Measured on the 33 mirrors (2026-12-13): 494 references judged in under 4 s, one dead and no false alarm;
with each resolved reference's target taken away in turn, 291 of 310 paths (94%) and 26 of 26 symbols were
caught. The misses are generic paths (``docs/adr/``) on a line that names another repo that has one too.

The check fails when any judged reference resolves to nothing. ``ai-audit readiness --doc-refs`` lists each
one with its doc and line.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from auditor.repo_readiness import (
    FAIL,
    PASS,
    UNKNOWN,
    Ctx,
    MirrorTree,
    Result,
    Tree,
    Unreadable,
    _skipped,
)

DOC_NAMES = ("AGENTS.md", "CLAUDE.md", "GEMINI.md")
_DOC_DIRS = (".cursor/rules/", ".claude/commands/", ".claude/agents/", ".claude/skills/")
_DOC_FILES = (".github/copilot-instructions.md",)
PATH, LINK, SYMBOL, COMMAND, ROUTE = "path", "link", "symbol", "command", "route"

_GENERATED_RE = re.compile(r"<!--\s*ai-audit:agent-packs:start\s*-->.*?<!--\s*ai-audit:agent-packs:end\s*-->",
                           re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_FENCE_RE = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n(.*?)^[ \t]*\1[^\n]*$", re.MULTILINE | re.DOTALL)
_SPAN_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"(?<!!)\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"\n]*\")?\s*\)")
_LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:[-:]\d+)?|#L\d+(?:-L?\d+)?|#[\w-]*)$")
_DOTTED_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$")
_ROUTE_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[\w\-./{}<>:]+)")
_NOT_A_PATH = frozenset("*?<>{}$|=@,;()[]\"'\\`…%&!+^# ")
_EXTS = frozenset({"py", "pyi", "ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs", "go", "rs", "sh", "bash", "md",
                   "mdc", "yml", "yaml", "toml", "json", "jsonl", "cfg", "ini", "sql", "html", "css", "scss", "tf",
                   "hcl", "j2", "jinja", "vue", "svelte", "ipynb", "txt", "csv", "lock", "log", "db", "sqlite", "png",
                   "jpg", "svg", "pdf"})
# Names an example uses for "some file" or "some test": never a claim about this repo.
_PLACEHOLDER_RE = re.compile(r"^(?:test_)?(?:x|y|z|foo|bar|baz|name|example|something|thing|file|module|my\w*|your\w*)"
                             r"(?:_test)?$", re.IGNORECASE)
_TEMPLATE = (".jinja", ".j2", ".tmpl")  # a project template's copy of the file (copier, cookiecutter)
_SOURCE = ("*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.go", "*.rs", "*.yaml", "*.yml", "*.json")


@dataclass(frozen=True)
class Ref:
    doc: str
    line: int
    kind: str
    text: str
    near: str = ""  # the doc's text around it: which other repo it may be talking about

    def as_dict(self) -> dict[str, Any]:
        return {"doc": self.doc, "line": self.line, "kind": self.kind, "text": self.text}


def agent_docs(tree: Tree) -> list[str]:
    docs = [f for f in tree.files if not _skipped(f) and (
        PurePosixPath(f).name in DOC_NAMES or f in _DOC_FILES
        or (f.startswith(_DOC_DIRS) and f.endswith((".md", ".mdc"))))]
    return sorted(docs, key=lambda f: (f.count("/"), f))


# ── extraction ───────────────────────────────────────────────────────────────

def _blank(m: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", m.group(0))


def _clean(tok: str) -> str:
    tok = tok.strip("\"'").rstrip(".,;:").removesuffix("()").rstrip(")")
    return _LINE_SUFFIX_RE.sub("", tok)


def _pathish(tok: str) -> bool:
    """A path this repo could hold: it has a directory in it. A bare name (``cli.py``, ``out/``) says too
    little about where it is to be judged."""
    path, _, _node = tok.partition("::")
    if not path or path[0] in "-~/" or "://" in path or any(c in _NOT_A_PATH for c in tok.replace("::", "")):
        return False
    parts = [p for p in path.strip("/").split("/") if p not in ("", ".")]
    if len(parts) < 2 or any(set(p) == {"."} and len(p) > 2 for p in parts):
        return False
    return not any(_PLACEHOLDER_RE.match(p.partition(".")[0]) for p in parts)


def _is_file_name(tok: str) -> bool:
    return tok.rpartition(".")[2] in _EXTS


def extract(doc: str, text: str, scripts: frozenset[str] = frozenset()) -> list[Ref]:
    """Every reference *text* makes, in order, once per (kind, text). *scripts* are the console scripts
    whose subcommands count as commands."""
    text = _COMMENT_RE.sub(_blank, _GENERATED_RE.sub(_blank, text))
    chunks: list[tuple[int, str]] = []  # (offset, code text): fenced blocks line by line, then inline spans
    for m in _FENCE_RE.finditer(text):
        off = m.start(2)
        for line in m.group(2).splitlines(keepends=True):
            chunks.append((off, line.rstrip("\n")))
            off += len(line)
    prose = _FENCE_RE.sub(_blank, text)
    chunks += [(m.start(1), m.group(1)) for m in _SPAN_RE.finditer(prose)]
    found: list[tuple[int, str, str]] = []
    for off, code in chunks:
        for m in _ROUTE_RE.finditer(code):
            found.append((off + m.start(), ROUTE, f"{m.group(1)} {m.group(2).rstrip('.,;:')}"))
        toks = code.split()
        for i, raw in enumerate(toks):
            tok = _clean(raw)
            if tok in scripts and i + 1 < len(toks) and re.fullmatch(r"[a-z][a-z0-9-]*", toks[i + 1]):
                found.append((off, COMMAND, f"{tok} {toks[i + 1]}"))
            elif _DOTTED_RE.match(tok) and not _is_file_name(tok):
                found.append((off, SYMBOL, tok))
            elif _pathish(tok):
                found.append((off, PATH, tok))
    for m in _LINK_RE.finditer(_SPAN_RE.sub(_blank, prose)):
        tok = _clean(m.group(1))
        if tok and tok[0] not in "-~/#" and ":" not in tok and not any(c in _NOT_A_PATH for c in tok):
            found.append((m.start(1), LINK, tok))
    out, seen = [], set()
    lines = text.split("\n")
    for off, kind, tok in sorted(found):
        if (kind, tok) not in seen:
            seen.add((kind, tok))
            n = text.count("\n", 0, off)
            out.append(Ref(doc, n + 1, kind, tok, _near(lines, n)))
    return out


def _near(lines: list[str], n: int) -> str:
    """Line *n* with the lines wrapped around it; a table row stands alone."""
    if lines[n].lstrip().startswith("|"):
        return lines[n]
    return "\n".join(ln for ln in lines[max(0, n - 1):n + 2] if not ln.lstrip().startswith("|"))


# ── resolution ───────────────────────────────────────────────────────────────

def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


class Index:
    """What a repo's commit holds, built once per tree."""

    def __init__(self, tree: Tree):
        self.tree = tree
        self.files = tree.files
        self.dirs: set[str] = set()
        for f in tree.files:
            self.dirs.update(_parents(f))
        self.top = {f.split("/", 1)[0] for f in tree.files}
        self._ignored: list[str] | None = None
        self._deleted: set[str] | None = None
        self._scripts: frozenset[str] | None = None
        self._grep: dict[str, bool] = {}

    def has(self, path: str) -> bool:
        return path in self.files or path in self.dirs or any(path + t in self.files for t in _TEMPLATE)

    def tail(self, path: str) -> bool:
        """*path* as the end of a longer one (``lib/csp.ts`` for ``web/src/lib/csp.ts``), or a template of it."""
        tails = tuple("/" + path + t for t in ("", *_TEMPLATE))
        return any(f.endswith(tails) for f in self.files) or any(d.endswith(tails[0]) for d in self.dirs)

    def stem(self, path: str) -> bool:
        """A file at *path* with any extension, from the root or as a tail (``lib/style`` for ``lib/style.ts``)."""
        return any(f.startswith(path + ".") or ("/" + path + ".") in f for f in self.files)

    def was_here(self, path: str) -> bool:
        """Whether *path* was ever on this branch: a path that was and is gone was deleted or moved. A tree
        with no history (a fixture) says so with ``history``, a set of paths."""
        if self._deleted is None:
            if isinstance(self.tree, MirrorTree):
                out = self.tree._git("log", "--no-renames", "--diff-filter=D", "--name-only", "--format=", "-z",
                                     self.tree.sha)
                gone = {p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p}
            else:
                gone = set(getattr(self.tree, "history", ()))
            self._deleted = gone | {d for f in gone for d in _parents(f)}
        tail = "/" + path
        return path in self._deleted or any(f.endswith(tail) for f in self._deleted)

    def ignored(self, path: str) -> bool:
        """Whether the root ``.gitignore`` names *path* or a directory above it (generated, so never on dev)."""
        if self._ignored is None:
            try:
                lines = self.tree.text(".gitignore").splitlines() if self.tree.has(".gitignore") else []
            except Unreadable:
                lines = []
            self._ignored = [p.strip().strip("/") for p in lines
                             if p.strip() and not p.lstrip().startswith(("#", "!"))]
        parts = path.split("/")
        prefixes = ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]
        for pat in self._ignored:
            if "/" in pat:
                if any(fnmatch.fnmatchcase(p, pat) for p in prefixes):
                    return True
            elif any(fnmatch.fnmatchcase(seg, pat) for seg in parts):
                return True
        return False

    def scripts(self) -> frozenset[str]:
        if self._scripts is None:
            names: set[str] = set()
            if self.tree.has("pyproject.toml"):
                try:
                    data = tomllib.loads(self.tree.text("pyproject.toml"))
                    names = set((data.get("project") or {}).get("scripts") or {})
                except (Unreadable, tomllib.TOMLDecodeError, AttributeError):
                    names = set()
            self._scripts = frozenset(names)
        return self._scripts

    def grep(self, literals: list[str], pathspecs: tuple[str, ...] = _SOURCE) -> None:
        """Remember which of *literals* appear in the tree's source (one ``git grep`` for all of them)."""
        new = [s for s in dict.fromkeys(literals) if s not in self._grep]
        if not new:
            return
        text = _source_lines(self.tree, new, pathspecs)
        for s in new:
            self._grep[s] = s in text

    def contains(self, literal: str) -> bool:
        self.grep([literal])
        return self._grep[literal]


def _source_lines(tree: Tree, literals: list[str], pathspecs: tuple[str, ...]) -> str:
    """The lines of the tree's files (matching *pathspecs*) that hold any of *literals*, as one text."""
    if isinstance(tree, MirrorTree):
        args = ["git", "grep", "-I", "-h", "-F", *(a for s in literals for a in ("-e", s)), tree.sha, "--", *pathspecs]
        try:
            r = subprocess.run(args, cwd=tree.path, capture_output=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unreadable(f"git grep: {exc}"[:300]) from exc
        if r.returncode not in (0, 1):  # 1 is "no match"
            raise Unreadable(f"git grep: {r.stderr.decode(errors='replace').strip()[:200]}")
        return r.stdout.decode("utf-8", errors="replace")
    ends = tuple(g.lstrip("*") for g in pathspecs)
    out = []
    for path in sorted(tree.files):
        if path.endswith(ends) and not _skipped(path):
            try:
                out += [ln for ln in tree.text(path).splitlines() if any(s in ln for s in literals)]
            except Unreadable:
                continue
    return "\n".join(out)


def _index(tree: Tree, ctx: Ctx) -> Index:
    """One index per tree for the run, kept on the run's ``Mirrors`` (with its tree, so an id is never reused)."""
    cache: dict[int, Index] = ctx.mirrors.__dict__.setdefault("_doc_ref_indexes", {})
    got = cache.get(id(tree))
    if got is None or got.tree is not tree:
        got = cache[id(tree)] = Index(tree)
    return got


def _other(name: str, ctx: Ctx) -> Index:
    return _index(ctx.mirrors.tree(name), ctx)


def _others(ctx: Ctx, near: str | None = None) -> list[Index]:
    """Every other scanned repo that can be read; with *near*, only the ones that text names (in full, or
    without the suite's prefix: "echo's ``docs/voice.md``")."""
    out = []
    for name in sorted(set(ctx.mirrors.paths) | set(ctx.mirrors._trees) | set(ctx.mirrors.aliases)):
        if ctx.mirrors.aliases.get(name, name) == ctx.repo:
            continue
        short = name.partition("-")[2] if name.count("-") == 1 else ""
        if near is not None and not re.search(
                rf"(?<![\w-])(?:{re.escape(name)}{'|' + re.escape(short) if len(short) > 2 else ''})(?![\w-])",
                near, re.IGNORECASE):
            continue
        try:
            out.append(_other(name, ctx))
        except Unreadable:
            continue
    return out


def _resolve_path(ref: Ref, idx: Index, ctx: Ctx) -> bool | None:
    """True: there. False: gone. None: not this repo's to judge. Raises :class:`Unreadable`."""
    target, _, node = ref.text.partition("::")
    here = list(PurePosixPath(ref.doc).parent.parts)
    parts = [p for p in target.strip("/").split("/") if p not in ("", ".")]
    if ".." in parts:
        for i, seg in enumerate(parts):
            if seg != "..":
                here.append(seg)
            elif here:
                here.pop()
            else:  # leaves the repo: ../<repo>/<path>
                rest = parts[i + 1:]
                if not rest or ".." in rest or not ctx.mirrors.known(rest[0]):
                    return None
                return len(rest) == 1 or _other(rest[0], ctx).has("/".join(rest[1:]))
        return idx.has("/".join(here)) if here else True
    path = "/".join(parts)
    local = "/".join([*here, *parts])
    for p in (path, local):
        if idx.has(p):
            return _defines(idx, p, node)
    if idx.tail(path):
        return True
    if idx.ignored(path) or idx.ignored(local):
        return None
    name = parts[-1]
    if "." in name.strip(".") and name.rpartition(".")[2] not in _EXTS:  # ``lib/style.tintMatrix``: file.symbol
        return True if idx.stem(path.rpartition(".")[0]) else None
    # A doc also names files in the repos beside it ("argus-halo's `scripts/check.sh`").
    if any(o.has(path) for o in _others(ctx, ref.near)):
        return True
    if idx.was_here(path):
        return False  # deleted or moved here, and the doc names no other repo that has it
    if not (parts[0] in idx.top or idx.has("/".join([*here, parts[0]])) or idx.tail(parts[0])):
        return None
    return any(o.has(path) for o in _others(ctx))  # never this repo's: a neighbour's, or nobody's


def _resolve_link(ref: Ref, idx: Index, ctx: Ctx) -> bool | None:
    """A link's target is a path from the doc's directory (or, as GitHub also reads it, the root)."""
    here = list(PurePosixPath(ref.doc).parent.parts)
    for seg in ref.text.strip("/").split("/"):
        if seg == "..":
            if not here:
                return None  # out of the repo: a sibling checkout
            here.pop()
        elif seg not in ("", "."):
            here.append(seg)
    local, path = "/".join(here), ref.text.strip("/")
    if not local or idx.has(local) or idx.has(path):
        return True
    return None if idx.ignored(local) else False


def _defines(idx: Index, path: str, node: str) -> bool:
    """Whether *path* defines the test or name a ``file::name`` reference gives (true for none, a placeholder,
    or a file that isn't Python)."""
    name = node.split("::")[0].split("[")[0]
    if not name or _PLACEHOLDER_RE.match(name) or not path.endswith(".py"):
        return True
    return bool(re.search(_DEF.format(re.escape(name)), idx.tree.text(path), re.MULTILINE))


_DEF = r"^\s*(?:(?:async\s+)?def|class)\s+{0}\b|^\s*(?:self\.)?{0}\s*(?::[^=\n]+)?=[^=]|\bimport\b.*\b{0}\b|^\s*{0},?\s*$"


def _resolve_symbol(ref: Ref, idx: Index, ctx: Ctx) -> bool | None:
    parts = ref.text.split(".")
    whole = "/".join(parts)
    if any(f == whole + ".py" or f.endswith("/" + whole + ".py") for f in idx.files) or idx.tail(whole):
        return True  # the dotted name is itself a module or package
    for i in range(len(parts) - 2, -1, -1):
        mod = "/".join(parts[:i + 1])
        files = [f for f in idx.files if (f == mod + ".py" or f.endswith("/" + mod + ".py")) and not _skipped(f)]
        pkgs = [f[:-len("/__init__.py")] for f in idx.files
                if f == mod + "/__init__.py" or f.endswith("/" + mod + "/__init__.py")]
        if not files and not pkgs:
            continue
        name = parts[i + 1]
        if any(idx.has(f"{p}/{name}.py") or idx.has(f"{p}/{name}") for p in pkgs):
            return True
        rx = re.compile(_DEF.format(re.escape(name)), re.MULTILINE)
        if any(rx.search(idx.tree.text(f)) for f in [*files, *(p + "/__init__.py" for p in pkgs)]):
            return True
        # A gate, event or config key that shares a module's name (``evidence.direct_resolve``) is written out
        # somewhere in the source; a function that is gone is not.
        return idx.contains(ref.text)
    return None


def _route_literal(route: str) -> str:
    """The route's path up to its first parameter, whole segments only."""
    out = []
    for seg in route.split(" ", 1)[1].split("?")[0].strip("/").split("/"):
        if any(c in seg for c in "{<:>}"):
            break
        out.append(seg)
    return "/" + "/".join(out)


def _resolve_route(ref: Ref, idx: Index, ctx: Ctx) -> bool | None:
    lit = _route_literal(ref.text)
    head = "/" + lit.strip("/").split("/", 1)[0]
    if lit.count("/") < 2 or not idx.contains(head + "/"):
        return None  # too short to tell, or a service this repo doesn't hold
    return idx.contains(lit) or any(o.contains(lit) for o in _others(ctx))  # another repo's API, called here


def _resolve_command(ref: Ref, idx: Index, ctx: Ctx) -> bool | None:
    sub = ref.text.split(" ", 1)[1]
    idx.grep([f'"{sub}"', f"'{sub}'"], ("*.py",))
    return idx.contains(f'"{sub}"') or idx.contains(f"'{sub}'")


_RESOLVERS = {PATH: _resolve_path, LINK: _resolve_link, SYMBOL: _resolve_symbol, ROUTE: _resolve_route, COMMAND: _resolve_command}


def assess(tree: Tree, ctx: Ctx) -> dict[str, Any]:
    """``docs``, ``judged`` (references resolved either way), ``dead`` (each with its doc and line) and
    ``unread`` (what couldn't be read)."""
    idx = _index(tree, ctx)
    docs = agent_docs(tree)
    dead: list[dict[str, Any]] = []
    unread: list[str] = []
    judged: dict[str, int] = {}
    for d in docs:
        try:
            refs = extract(d, tree.text(d), idx.scripts())
        except Unreadable as exc:
            unread.append(str(exc))
            continue
        for ref in refs:
            try:
                ok = _RESOLVERS[ref.kind](ref, idx, ctx)
            except Unreadable as exc:
                unread.append(f"{d}:{ref.line} `{ref.text}`: {exc}")
                continue
            if ok is None:
                continue
            judged[ref.kind] = judged.get(ref.kind, 0) + 1
            if not ok:
                dead.append(ref.as_dict())
    return {"docs": docs, "judged": sum(judged.values()), "by_kind": judged, "dead": dead, "unread": unread}


def check_doc_refs(tree: Tree, ctx: Ctx) -> Result:
    got = assess(tree, ctx)
    if not got["docs"]:
        return Result(FAIL, "no AGENTS.md or CLAUDE.md")
    if got["dead"]:
        shown = ", ".join(f"{r['doc']}:{r['line']} `{r['text']}`" for r in got["dead"][:4])
        return Result(FAIL, f"{len(got['dead'])} of {got['judged']} references name nothing on dev: {shown}")
    if got["unread"]:
        return Result(UNKNOWN, "; ".join(got["unread"][:3]))
    return Result(PASS, f"{got['judged']} reference(s) resolve")


def run(mirrors_path: Any = None, repos: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """:func:`assess` for every scanned repo (or *repos*), read now. A repo that can't be read has ``error``."""
    from auditor.repo_readiness import Mirrors, _mirrors_config

    paths, aliases = _mirrors_config(mirrors_path)
    if unknown := sorted(set(repos or ()) - set(paths)):
        raise ValueError(f"no mirror configured for: {', '.join(unknown)}")
    mirrors = Mirrors(paths, aliases)
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(repos or paths):
        try:
            out[name] = assess(mirrors.tree(name), Ctx(name, mirrors, None))
        except Unreadable as exc:
            out[name] = {"error": str(exc)[:300]}
    return out
