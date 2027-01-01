"""Agent docs that name code which is gone: the readiness check ``doc_refs``.

An agent doc is read by every session, and it rots silently: a file moves, a function is renamed, a command
is dropped, and the doc still sends agents there. This reads each scanned repo's agent docs from its
mirror's ``origin/dev`` (git objects only, ``auditor/repo_tree.py``) and resolves what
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
``link``     a markdown link's target, from the doc's directory (or, with a leading ``/``, the root)
``symbol``   ``module.name`` where ``module`` is a Python file in the tree: ``name`` must be defined,
             assigned or imported in it, be a submodule, or (a gate or config key that shares a module's
             name) be written out in the source
``command``  a subcommand of a console script the repo declares (``[project.scripts]``), where a command
             starts: it must be a quoted string in the repo's Python, or a function of that name
``route``    ``GET /a/b``: the path up to its first parameter must be in this repo's source (whole, or as
             a router's quoted prefix and the quoted rest), or in another scanned repo's (its API, called
             from here). An example value (``/packs/pack-123``) stands for a parameter there, and the
             rest of that path has to match the route template
===========  ==============================================================================================

Precision comes first: a miss costs nothing, a false alarm opens a pack. So a reference is judged only
when it is anchored in the repo, and these are skipped, never failed: a bare name (``cli.py``, ``out/``), a
path whose first segment is no directory here (``origin/dev``, an ``owner/repo`` slug, a MIME type), a host
path, a glob, a placeholder (``tests/test_x.py``, ``a/.../b.py``), a gitignored path, a dotted name whose
module isn't a file here, a script the repo doesn't declare, a route whose first segment the repo
never names, what a documented ``cp``, ``mv``, ``ln``, ``mkdir`` or ``touch`` makes, and a path that never
was on the branch and has neither a file extension nor a closing ``/`` (``docs/fix-typo`` may be a branch).

A doc also names files in the repos beside it ("argus-halo's ``scripts/check.sh``"). A path missing here
resolves when a scanned repo the same lines name has it. Otherwise the repo's own history decides: a path
that was on the branch and is gone was deleted or moved, so the reference is dead; one that never was
resolves if any scanned repo has it. A reference that a repo which can't be read may hold is unknown.

Measured on the 33 mirrors (2026-12-13): 494 references judged in under 4 s, one dead and no false alarm;
with each resolved reference's target taken away in turn, 267 of 284 paths (94%) and 27 of 27 symbols were
caught. The misses are generic paths (``docs/adr/``) on a line that names another repo that has one too.

The check fails when any judged reference resolves to nothing. ``ai-audit readiness --doc-refs`` lists each
one with its doc and line.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote

from auditor.repo_tree import Mirrors, MirrorTree, Tree, Unreadable, skipped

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
# A link's target is written percent-encoded, so it is unquoted first and a space it names is a file's own.
_NOT_IN_A_LINK = _NOT_A_PATH - {" "}
_EXTS = frozenset({"py", "pyi", "ts", "tsx", "mts", "cts", "js", "jsx", "mjs", "cjs", "go", "rs", "sh", "bash", "md",
                   "mdc", "yml", "yaml", "toml", "json", "jsonl", "cfg", "ini", "sql", "html", "css", "scss", "tf",
                   "hcl", "j2", "jinja", "vue", "svelte", "ipynb", "txt", "csv", "lock", "log", "db", "sqlite", "png",
                   "jpg", "svg", "pdf"})
# Names an example uses for "some file" or "some test": never a claim about this repo.
_PLACEHOLDER_RE = re.compile(r"^(?:test_)?(?:x|y|z|foo|bar|baz|name|example|something|thing|file|module|my\w*|your\w*)"
                             r"(?:_test)?$", re.IGNORECASE)
# What may stand before a command on its line, and the commands whose arguments name what they make.
_LEADS = frozenset({"$", "sudo", "&&", "||", "|", ";", "run", "exec", "time", "then", "do"})
_MAKES_LAST, _MAKES_ALL = frozenset({"cp", "mv", "ln"}), frozenset({"mkdir", "touch"})
_TEMPLATE = (".jinja", ".j2", ".tmpl")  # a project template's copy of the file (copier, cookiecutter)
_SOURCE = ("*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.go", "*.rs", "*.yaml", "*.yml", "*.json")


@dataclass(frozen=True)
class Run:
    """The repo being read and the scanned repos beside it."""

    repo: str
    mirrors: Mirrors


@dataclass(frozen=True)
class Ref:
    doc: str
    line: int
    kind: str
    text: str
    near: str = ""  # the doc's text around it: which other repo it may be talking about

    def as_dict(self) -> dict[str, Any]:
        return {"doc": self.doc, "line": self.line, "kind": self.kind, "text": self.text}


@dataclass(frozen=True)
class _IgnoreRule:
    pattern: str
    negated: bool
    anchored: bool
    directory_only: bool


def agent_docs(tree: Tree) -> list[str]:
    docs = [f for f in tree.files if not skipped(f) and (
        PurePosixPath(f).name in DOC_NAMES or f in _DOC_FILES
        or (f.startswith(_DOC_DIRS) and f.endswith((".md", ".mdc"))))]
    return sorted(docs, key=lambda f: (f.count("/"), f))


# ── extraction ───────────────────────────────────────────────────────────────

def _blank(m: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", m.group(0))


def _clean(tok: str) -> str:
    """*tok* without its quotes, the punctuation after it, a closing bracket it doesn't open, and a call's ``()``."""
    tok = tok.strip("\"'")
    while tok and (tok[-1] in ".,;:" or (tok[-1] == ")" and tok.count(")") > tok.count("("))):
        tok = tok[:-1]
    tok = tok.strip("\"'")
    return _LINE_SUFFIX_RE.sub("", tok.removesuffix("()"))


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
    return "." in tok and tok.rpartition(".")[2] in _EXTS  # the word ``json`` names no file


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
        comment = code.lstrip().startswith("#")
        verb = next((t for t in toks if t not in ("$", "sudo")), "")
        for i, raw in enumerate(toks):
            tok = _clean(raw.rstrip(".,;:\"'"))  # the punctuation may come after the closing quote
            if tok in scripts:
                # A command only where one starts: "# demo is installed by pip" names no subcommand.
                starts = i == 0 or toks[i - 1] in _LEADS or "=" in toks[i - 1]
                if (starts and not comment and i + 1 < len(toks)
                        and re.fullmatch(r"[a-z][a-z0-9-]*", toks[i + 1])):
                    found.append((off, COMMAND, f"{tok} {toks[i + 1]}"))
            elif _DOTTED_RE.match(tok) and not _is_file_name(tok):
                found.append((off, SYMBOL, tok))
            elif verb in _MAKES_ALL or (verb in _MAKES_LAST and i == len(toks) - 1):
                continue  # what the command makes: not on dev until it is run
            elif _pathish(tok):
                found.append((off, PATH, tok))
    for m in _LINK_RE.finditer(_SPAN_RE.sub(_blank, prose)):
        tok = _clean(unquote(m.group(1)).rstrip())
        if tok and tok[0] not in "-~/#" and ":" not in tok and not any(c in _NOT_IN_A_LINK for c in tok):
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
        self._ignored: dict[str, list[_IgnoreRule]] = {}  # directory ("" is the root) → its .gitignore's patterns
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
                out = self.tree.git("log", "--no-renames", "--diff-filter=D", "--name-only", "--format=", "-z",
                                     self.tree.sha)
                gone = {p.decode("utf-8", errors="surrogateescape") for p in out.split(b"\0") if p}
            else:
                gone = set(getattr(self.tree, "history", ()))
            self._deleted = gone | {d for f in gone for d in _parents(f)}
        tail = "/" + path
        return path in self._deleted or any(f.endswith(tail) for f in self._deleted)

    def _ignore_patterns(self, base: str) -> list[_IgnoreRule]:
        """The patterns of the ``.gitignore`` in directory *base* ("" is the root), in file order. A leading
        ``!`` is kept so :meth:`ignored` can re-include; comments and blank lines are not."""
        if base not in self._ignored:
            name = f"{base}/.gitignore" if base else ".gitignore"
            try:
                lines = self.tree.text(name).splitlines() if self.tree.has(name) else []
            except Unreadable:
                lines = []
            kept: list[_IgnoreRule] = []
            for raw in lines:
                raw = raw.strip()
                if not raw or raw.startswith("#"):
                    continue
                neg = raw.startswith("!")
                pattern = (raw[1:] if neg else raw).strip()
                anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
                directory_only = pattern.endswith("/")
                pat = pattern.strip("/")
                if pat:
                    kept.append(_IgnoreRule(pat, neg, anchored, directory_only))
            self._ignored[base] = kept
        return self._ignored[base]

    def ignored(self, path: str) -> bool:
        """Whether a ``.gitignore``, at the root or in a directory above *path*, ignores *path* (generated, so
        never on dev). Patterns stay in order and the last match wins, as git does, so a later ``!``
        re-includes; a file inside an ignored directory stays ignored. A nested one's patterns are read from
        its own directory."""
        parts = path.split("/")
        rules = [(depth, pat) for depth in range(len(parts))
                 for pat in self._ignore_patterns("/".join(parts[:depth]))]

        def hits(rule: _IgnoreRule, rel: list[str], n: int) -> bool:
            if rule.directory_only and n == len(parts) and not path.endswith("/"):
                return False
            target = "/".join(rel) if rule.anchored else rel[-1]
            return fnmatch.fnmatchcase(target, rule.pattern)

        def prefix_ignored(n: int) -> bool:
            """Whether ``parts[:n]`` is ignored by the rules that name it (the last matching one wins)."""
            out = False
            for depth, rule in rules:
                if depth >= n:
                    continue
                if hits(rule, parts[depth:n], n):
                    out = not rule.negated
            return out

        return any(prefix_ignored(n) for n in range(1, len(parts) + 1))

    def scripts(self) -> frozenset[str]:
        if self._scripts is None:
            names: set[str] = set()
            if self.tree.has("pyproject.toml"):
                try:
                    data = tomllib.loads(self.tree.text("pyproject.toml"))
                    # A scanned manifest is data: project.scripts may be an int or a list, and set()
                    # then raises TypeError (not AttributeError) and would abort the audit.
                    project = data.get("project") if isinstance(data, dict) else None
                    raw = project.get("scripts") if isinstance(project, dict) else None
                    names = set(raw) if isinstance(raw, dict) else set()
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
    """The lines of the tree's files (matching *pathspecs*) that hold any of *literals*, as one text.

    Skipped paths (vendored, generated, fixtures) are left out on both backends. A mirror grep must not use
    ``-h``: that hides the path, so the same ``skipped`` filter the fallback applies could not run, and lines
    from those files would leak into the match text.
    """
    if isinstance(tree, MirrorTree):
        args = ["git", "grep", "-I", "-F", *(a for s in literals for a in ("-e", s)), tree.sha, "--", *pathspecs]
        try:
            r = subprocess.run(args, cwd=tree.path, capture_output=True, timeout=120, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unreadable(f"git grep: {exc}"[:300]) from exc
        if r.returncode not in (0, 1):  # 1 is "no match"
            raise Unreadable(f"git grep: {r.stderr.decode(errors='replace').strip()[:200]}")
        prefix = tree.sha + ":"
        out = []
        for raw in r.stdout.decode("utf-8", errors="replace").splitlines():
            if not raw.startswith(prefix):
                continue
            path, _, line = raw[len(prefix):].partition(":")
            if path and not skipped(path):
                out.append(line)
        return "\n".join(out)
    ends = tuple(g.lstrip("*") for g in pathspecs)
    out = []
    for path in sorted(tree.files):
        if path.endswith(ends) and not skipped(path):
            try:
                out += [ln for ln in tree.text(path).splitlines() if any(s in ln for s in literals)]
            except Unreadable:
                continue
    return "\n".join(out)


def _index(tree: Tree, ctx: Run) -> Index:
    """One index per tree for the run, kept on the run's ``Mirrors`` (with its tree, so an id is never reused)."""
    cache = ctx.mirrors.cache.setdefault("doc_refs", {})
    got = cache.get(id(tree))
    if got is None or got.tree is not tree:
        got = cache[id(tree)] = Index(tree)
    return got


def _other(name: str, ctx: Run) -> Index:
    return _index(ctx.mirrors.tree(name), ctx)


def _others(ctx: Run, near: str | None = None, unread: list[str] | None = None) -> list[Index]:
    """Every other scanned repo that can be read; with *near*, only the ones that text names (in full, or
    without the suite's prefix: "echo's ``docs/voice.md``"). Why one couldn't be read is added to *unread*."""
    out = []
    for name in ctx.mirrors.names():
        if ctx.mirrors.aliases.get(name, name) == ctx.repo:
            continue
        short = name.partition("-")[2] if name.count("-") == 1 else ""
        if near is not None and not re.search(
                rf"(?<![\w-])(?:{re.escape(name)}{'|' + re.escape(short) if len(short) > 2 else ''})(?![\w-])",
                near, re.IGNORECASE):
            continue
        try:
            out.append(_other(name, ctx))
        except Unreadable as exc:
            if unread is not None and str(exc) not in unread:  # an alias and its repo are one mirror
                unread.append(str(exc))
    return out


def _in_others(ctx: Run, holds: Callable[[Index], bool], near: str | None = None) -> bool:
    """Whether another scanned repo (with *near*, one that text names) *holds* what a reference names. Raises
    :class:`Unreadable` when none that could be read does and one couldn't be: that one may hold it, so the
    reference is unknown, never dead."""
    unread: list[str] = []
    if any(holds(o) for o in _others(ctx, near, unread)):
        return True
    if unread:
        raise Unreadable("; ".join(unread[:3]))
    return False


def _resolve_path(ref: Ref, idx: Index, ctx: Run) -> bool | None:
    """True: there. False: gone. None: not this repo's to judge. Raises :class:`Unreadable`."""
    target, _, node = ref.text.partition("::")
    here = list(PurePosixPath(ref.doc).parent.parts)
    parts = [p for p in target.strip("/").split("/") if p not in ("", ".")]
    if not parts:  # ``::sym``, ``/``, ``./``: nothing to judge, and parts[-1] would raise
        return None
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
        inner = "/".join(here)
        if not here or idx.has(inner):
            return True
        return None if idx.ignored(inner) else False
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
    if _in_others(ctx, lambda o: o.has(path), ref.near):
        return True
    if idx.was_here(path):
        return False  # deleted or moved here, and the doc names no other repo that has it
    if not (parts[0] in idx.top or idx.has("/".join([*here, parts[0]])) or idx.tail(parts[0])):
        return None
    if not (_is_file_name(name) or target.endswith("/")):
        # ``docs/fix-typo`` may be a branch, ``docs/tests`` two choices: only a file or a directory is a claim.
        return True if any(o.has(path) for o in _others(ctx, None)) else None
    return _in_others(ctx, lambda o: o.has(path))  # never this repo's: a neighbour's, or nobody's


def _resolve_link(ref: Ref, idx: Index, ctx: Run) -> bool | None:
    """A link's target is a path from the doc's directory (or, with a leading ``/``, the root). Markdown
    writes it percent-encoded, so it is unquoted before the tree is asked."""
    text = unquote(ref.text.strip())
    here = [] if text.startswith("/") else list(PurePosixPath(ref.doc).parent.parts)
    for seg in text.strip("/").split("/"):
        if seg == "..":
            if not here:
                return None  # out of the repo: a sibling checkout
            here.pop()
        elif seg not in ("", "."):
            here.append(seg)
    path = "/".join(here)
    if not path or idx.has(path):
        return True
    return None if idx.ignored(path) else False


def _defines(idx: Index, path: str, node: str) -> bool:
    """Whether *path* defines the test or name a ``file::name`` reference gives (true for none, a placeholder,
    a file that isn't Python, or one that is here only as a template's copy)."""
    name = node.split("::")[0].split("[")[0]
    if not name or _PLACEHOLDER_RE.match(name) or not path.endswith(".py") or path not in idx.files:
        return True
    return bool(re.search(_DEF.format(re.escape(name)), idx.tree.text(path), re.MULTILINE))


_DEF = r"^\s*(?:(?:async\s+)?def|class)\s+{0}\b|^\s*(?:self\.)?{0}\s*(?::[^=\n]+)?=[^=]|\bimport\b.*\b{0}\b|^\s*{0},?\s*$"


def _resolve_symbol(ref: Ref, idx: Index, ctx: Run) -> bool | None:
    parts = ref.text.split(".")
    whole = "/".join(parts)
    if any(f == whole + ".py" or f.endswith("/" + whole + ".py") for f in idx.files) or idx.tail(whole):
        return True  # the dotted name is itself a module or package
    for i in range(len(parts) - 2, -1, -1):
        mod = "/".join(parts[:i + 1])
        files = [f for f in idx.files if (f == mod + ".py" or f.endswith("/" + mod + ".py")) and not skipped(f)]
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
    """The route's path up to its first parameter, whole segments only.

    ``METHOD /path`` drops the method. A path with no method token is used whole, so a bare path does not
    raise.
    """
    parts = route.split(" ", 1)
    path = parts[1] if len(parts) > 1 else parts[0]
    out = []
    for seg in path.split("?")[0].strip("/").split("/"):
        if any(c in seg for c in "{<:>}"):
            break
        out.append(seg)
    return "/" + "/".join(out)


# Where a route path written in source ends. ``{...}``, ``<...>`` and ``:name`` stay in the path; a YAML
# key's trailing colon is stripped afterwards.
_PATH_STOP = frozenset(" \t\r\n\"'`()[]#,;?")


def _is_param(seg: str) -> bool:
    """A parameter segment: ``{name}``, ``<name>`` or ``:name`` — the markers :func:`_route_literal` stops at."""
    return (
        seg.startswith(":")
        or (seg.startswith("{") and seg.endswith("}"))
        or (seg.startswith("<") and seg.endswith(">"))
    )


def _path_at(text: str, i: int) -> str:
    """The route path in *text* starting at *i* (a ``/``), up to the next delimiter."""
    k = i + 1
    while k < len(text) and text[k] not in _PATH_STOP:
        k += 1
    return text[i:k].rstrip(":")


def _example_route(idx: Index, segs: list[str], cut: int) -> bool:
    """Whether source writes a route template for *segs*, with a parameter where the example value sits.

    The digit-bearing segment is a wildcard. The template must have a parameter at *cut*, and every other
    segment must match (equal, or itself a parameter). A shared prefix is not the route: ``/audit/runs/42``
    matches ``/audit/runs/{run_id}``, not ``/audit/runs/42/nonexistent`` and not a static
    ``/audit/packs/summary.json``.
    """
    if not 2 <= cut < len(segs):
        return False
    prefix = "/" + "/".join(segs[:cut]) + "/"
    text = _source_lines(idx.tree, [prefix], _SOURCE)
    start = 0
    while True:
        i = text.find(prefix, start)
        if i < 0:
            return False
        tsegs = _path_at(text, i).strip("/").split("/")
        start = i + 1
        if len(tsegs) != len(segs) or tsegs[:cut] != segs[:cut] or not _is_param(tsegs[cut]):
            continue
        if all(t == s or _is_param(t) for t, s in zip(tsegs[cut + 1:], segs[cut + 1:], strict=True)):
            return True


def _example_route_any(idx: Index, segs: list[str]) -> bool:
    """Whether any segment of *segs* is an example value for a parameter in a route template."""
    return any(_example_route(idx, segs, cut) for cut in range(2, len(segs)))


def _resolve_route(ref: Ref, idx: Index, ctx: Run) -> bool | None:
    lit = _route_literal(ref.text)
    head = "/" + lit.strip("/").split("/", 1)[0]
    if lit.count("/") < 2 or not idx.contains(head + "/"):
        return None  # too short to tell, or a service this repo doesn't hold
    if idx.contains(lit) or _mounted(idx, lit):
        return True
    # An example value where the route has a parameter (``/audit/packs/pack-123/guard``,
    # ``/audit/runs/latest``): try each segment as the parameter and match the whole path
    # against a route template. Digits are not required: example values can be words.
    segs = lit.strip("/").split("/")
    if _example_route_any(idx, segs):
        return True
    return _in_others(ctx, lambda o: o.contains(lit) or _mounted(o, lit) or _example_route_any(o, segs))


def _mounted(idx: Index, lit: str) -> bool:
    """Whether the source writes *lit* whole, or in two quoted halves: a router's prefix and the route under it."""
    if any(idx.contains(q + lit + q) for q in "\"'"):
        return True  # the route is written out in full: ``@app.get("/audit/agent-flow")``
    segs = lit.strip("/").split("/")
    for i in range(1, len(segs)):
        pre, suf = "/" + "/".join(segs[:i]), "/" + "/".join(segs[i:])
        if any(idx.contains(q + pre + q) for q in "\"'") and any(idx.contains(q + suf + q) for q in "\"'"):
            return True
    return False


def _resolve_command(ref: Ref, idx: Index, ctx: Run) -> bool | None:
    sub = ref.text.split(" ", 1)[1]
    # argparse writes the name as a string; click and typer take it from the function.
    named = [f'"{sub}"', f"'{sub}'", f"def {sub.replace('-', '_')}("]
    idx.grep(named, ("*.py",))
    return any(idx.contains(s) for s in named)


_RESOLVERS = {PATH: _resolve_path, LINK: _resolve_link, SYMBOL: _resolve_symbol, ROUTE: _resolve_route, COMMAND: _resolve_command}


def assess(tree: Tree, repo: str, mirrors: Mirrors) -> dict[str, Any]:
    """For *repo*'s *tree*: ``docs``, ``judged`` (references resolved either way, and ``by_kind``), ``dead``
    (each with its doc and line) and ``unread`` (what couldn't be read)."""
    ctx = Run(repo, mirrors)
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


def run(mirrors_path: Any = None, repos: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """:func:`assess` for every scanned repo (or *repos*), read now. A repo that can't be read has ``error``."""
    from auditor.repo_paths import mirror_paths
    from conductor.mirrors import load_mirrors_config

    paths = mirror_paths(mirrors_path)
    aliases = {str(k): str(v) for k, v in (load_mirrors_config(mirrors_path).get("aliases") or {}).items()}
    if unknown := sorted(set(repos or ()) - set(paths)):
        raise ValueError(f"no mirror configured for: {', '.join(unknown)}")
    mirrors = Mirrors(paths, aliases)
    out: dict[str, dict[str, Any]] = {}
    for name in sorted(repos or paths):
        try:
            out[name] = assess(mirrors.tree(name), name, mirrors)
        except Unreadable as exc:
            out[name] = {"error": str(exc)[:300]}
    return out
