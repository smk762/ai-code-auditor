"""Which code changes are critical to a wiki page: the rule wiki/refresh.py rebuilds pages by.

A page is a set of claims, each citing ``[path:Lstart-Lend]``, plus, for some page types, a list of the
repo's public surface. It is rebuilt (a paid model call) only when one of those can now be wrong:

- **cited code changed in substance**, in more than ``wiki.critical_share`` of the ranges the page cites: the
  text at a cited range differs from the text it was built from, once whitespace (but a Python or YAML
  statement's indentation), blank lines, comments and the order of import lines are left out, and the old text
  can't be found anywhere else in the file either, as many times as the old file held it (code that only moved
  is tracked to its new lines, and the page's citations are renumbered for free: :func:`reanchor`). A page
  cites some 30-60 ranges; one edited function among them doesn't make it wrong enough to pay for, and changes add up against the text the page was built from until they do;
- **a cited file is gone** (deleted or renamed), or a cited range no longer exists in it;
- **the public surface the page documents changed** (``PAGE_SURFACE``): an HTTP route, CLI command or option,
  or environment variable added or removed for the interfaces page; a declared dependency for the integration
  page; a source package (directory) for the architecture page. Read with ``git grep``/``git show`` at the SHA
  the page was built from and at the mirror's HEAD; nothing is written to the mirror.

Never because some other file changed. Comments are recognised by line shape (``#`` after whitespace or at
the start, ``//`` likewise, and ``/* */`` blocks, JSDoc included), the same way on both sides, so a ``#`` inside a string
is read as a comment on both sides too. Docstrings count as substance: a page can quote them.

Config keys are not part of the surface (no reliable way to read them across the repos' languages); a page
about them is caught only through the lines it cites. The max-age backstop (``wiki.max_page_age_days``)
rebuilds a page that has gone that long whatever changed.
"""
from __future__ import annotations

import bisect
import json
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from typing import Any

from wiki.citations import CITE

# What each page type lists beyond its citations (wiki/pages.py PAGES briefs).
PAGE_SURFACE: dict[str, tuple[str, ...]] = {
    "overview": (),
    "architecture": ("modules",),
    "interfaces": ("routes", "cli", "env"),
    "integration": ("deps",),
}

_HASH_LANGS = {"py", "sh", "bash", "yaml", "yml", "toml", "cfg", "ini", "txt", "rb", "dockerfile"}
_SLASH_LANGS = {"js", "jsx", "ts", "tsx", "mjs", "cjs", "go", "rs", "java", "c", "h", "cpp", "css", "scss"}
_JS_LANGS = {"js", "jsx", "ts", "tsx", "mjs", "cjs"}
# languages where a backtick string runs over lines (a JS template literal, a Go raw string)
_BACKTICK_LANGS = _JS_LANGS | {"go"}
# a JS regex literal, where a "/" can start one: a quote or backtick inside it opens no string
_REGEX = re.compile(r"/(?![/*])(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\[])+/(?![/*])")
_BEFORE_REGEX = re.compile(r"(?:^|[(,=:\[!&|?{;]|=>|\breturn)\s*$")
_HASH_COMMENT = re.compile(r"(^|\s)#.*$")
# a Dockerfile's "#" is a comment only at the start of a line: after an instruction it is one of its arguments
_DOCKER_COMMENT = re.compile(r"^\s*#.*$")
# JSDoc lines (" * text") are inside the "/** ... */" block, so the open block blanks them; a line that only
# starts with "*" outside one is code: "    * rate" continues a product, "*p = 1" is a dereference
# languages whose indentation is structure: a statement moved into or out of a block changes what it does
_INDENT_LANGS = {"py", "yaml", "yml"}
# a string literal, or a triple quote that opens or closes one: brackets inside strings aren't nesting
_STRING = re.compile(r"(\"\"\"|''')|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'")
_WS = re.compile(r"\s+")
_IMPORT = re.compile(r"^\s*(import\s|from\s+\S+\s+import\s|export\s+\{?.*\}?\s*from\s)")


def _lang(path: str) -> str:
    name = path.rsplit("/", 1)[-1].lower()
    # Dockerfile variants (Dockerfile.dev, app.Dockerfile) are dockerfiles, not .dev or .app files; a dotfile
    # (.bashrc) has no extension: rsplit would otherwise cut at its leading dot
    if name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile"):
        return "dockerfile"
    stem, dot, ext = name.rpartition(".")
    return ext if stem else ""


def _slash_scan(line: str, lang: str, in_block: bool, in_quote: str, quotes: bool) -> tuple[str, bool, str]:
    """(code, a block comment still open, the quote still open at the end). *in_quote* is the quote an earlier
    line left open. *quotes* False opens no string on this line: a stray apostrophe then can't hide what
    follows it."""
    if in_block:
        end = line.find("*/")
        if end == -1:
            return "", True, ""
        line = line[end + 2:]
    out: list[str] = []
    i, n, quote = 0, len(line), in_quote
    while i < n:
        c = line[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n and not (lang == "go" and quote == "`"):  # a Go raw string has no escapes
                out.append(line[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if quotes and c in "\"'`":
            quote, i = c, i + 1
            out.append(c)
            continue
        if line.startswith("//", i):
            break
        if line.startswith("/*", i) and (i == 0 or line[i - 1].isspace()):
            end = line.find("*/", i + 2)
            if end == -1:
                return "".join(out), True, quote
            i = end + 2
            continue
        if (c == "/" and lang in _JS_LANGS and (m := _REGEX.match(line, i))
                and _BEFORE_REGEX.search("".join(out))):
            out.append(m.group())
            i = m.end()
            continue
        out.append(c)
        i += 1
    return "".join(out), False, quote


def _slash_code(line: str, lang: str, in_block: bool, in_quote: str) -> tuple[str, bool, str]:
    """Code on *line*, whether a block comment stays open, and the backtick if its string does. ``/*`` inside a
    string (a backtick template literal included) or after ``//`` is not a comment, and neither is one that isn't
    at the start of the line or after whitespace (``dist/*`` is a glob). A ``'`` or ``"`` still open at the line's
    end is not a string (those don't span lines), so the line is read again without string literals: an apostrophe
    in a regex or in prose can't hide a ``/*`` after it."""
    code, block, quote = _slash_scan(line, lang, in_block, in_quote, quotes=True)
    if quote in ("'", '"'):
        code, block, quote = _slash_scan(line, lang, in_block, in_quote, quotes=False)
    return code, block, quote if lang in _BACKTICK_LANGS else ""


def normalize_line(line: str, lang: str, in_block: bool = False,
                   in_quote: str = "") -> tuple[str, bool, str]:
    """(the line without comments and whitespace, whether a ``/* */`` comment is still open after it, the quote
    of a multi-line string still open after it or ""). The last two go into the next line's call."""
    if lang in _SLASH_LANGS:
        line, in_block, in_quote = _slash_code(line, lang, in_block, in_quote)
    elif lang == "dockerfile":
        line = _DOCKER_COMMENT.sub("", line)
    elif lang in _HASH_LANGS:
        line = _HASH_COMMENT.sub("", line)
    return _WS.sub("", line), in_block, in_quote


def _bracket_depth(text: str, depth: int, triple: str | None) -> tuple[int, str | None]:
    """*depth* after *text*'s brackets, counting none inside a string (a ``"("`` or a docstring's "(see
    above" would otherwise leave every later line of the file read as a continuation, indentation ignored),
    and the triple quote still open after it."""
    pos = 0
    while pos < len(text):
        if triple:
            end = text.find(triple, pos)
            if end == -1:
                break
            pos, triple = end + 3, None
            continue
        m = _STRING.search(text, pos)
        code = text[pos:m.start() if m else len(text)]
        depth = max(0, depth + sum(map(code.count, "([{")) - sum(map(code.count, ")]}")))
        if not m:
            break
        pos, triple = m.end(), m.group(1)
    return depth, triple


def _normalized(lines: list[str], lang: str) -> list[tuple[int, str]]:
    """(1-based line number, normalized text) for every line that keeps any text.

    In an indentation language a statement's indentation is kept (``4>``): dedenting a line out of an ``if``
    changes what it does. A continuation line inside brackets is re-indented freely by formatters, so it
    isn't."""
    out: list[tuple[int, str]] = []
    block, quote, depth, triple = False, "", 0, None
    indent = lang in _INDENT_LANGS
    for i, line in enumerate(lines, 1):
        text, block, quote = normalize_line(line, lang, block, quote)
        if text:
            if indent:
                counted = text
                if depth == 0 and not triple:
                    raw = line.expandtabs(8)
                    text = f"{len(raw) - len(raw.lstrip())}>{text}"
                depth, triple = _bracket_depth(counted, depth, triple)
            out.append((i, text))
    return out


def _line_hits(text: str, starts: list[int], block: str) -> list[int]:
    """Offsets of *block* in *text* that run from a line's start to a line's end: "return 2" isn't in "return 20"."""
    bounds, ends = set(starts), set(starts[1:]) | {len(text)}
    hits, at = [], text.find(block)
    while at != -1:
        if at in bounds and at + len(block) in ends:
            hits.append(at)
        at = text.find(block, at + 1)
    return hits


@dataclass
class RangeVerdict:
    old: tuple[int, int]
    kind: str  # unchanged | cosmetic | moved | imports | changed | gone
    new: tuple[int, int] | None = None

    @property
    def critical(self) -> bool:
        return self.kind in ("changed", "gone")


def _stream(norm: list[tuple[int, str]]) -> tuple[str, list[int], list[int]]:
    """The normalized lines joined with no separator, each line's start offset, and its line number."""
    starts, numbers, parts, pos = [], [], [], 0
    for n, text in norm:
        starts.append(pos)
        numbers.append(n)
        parts.append(text)
        pos += len(text)
    return "".join(parts), starts, numbers


def classify_range(old_lines: list[str], new_lines: list[str], a: int, b: int, lang: str) -> RangeVerdict:
    """How the code cited at ``a``-``b`` in *old_lines* (as the page was built) shows up in *new_lines*."""
    if not (1 <= a <= b <= len(old_lines)):
        return RangeVerdict((a, b), "changed")  # the page cited lines that weren't there: can't vouch for it
    if b <= len(new_lines) and old_lines[a - 1:b] == new_lines[a - 1:b]:
        return RangeVerdict((a, b), "unchanged", (a, b))
    # normalized over the whole file, as the new side is: a range that starts inside a comment or a bracket
    # reads the same as the file around it
    old_norm = _normalized(old_lines, lang)
    old_code = [n for n, _ in old_norm if a <= n <= b]
    old_block = "".join(t for n, t in old_norm if a <= n <= b)
    if not old_block:  # only comments or blank lines were cited
        return RangeVerdict((a, b), "gone") if b > len(new_lines) else RangeVerdict((a, b), "cosmetic", (a, b))
    new_norm = _normalized(new_lines, lang)
    text, starts, numbers = _stream(new_norm)
    hits = _line_hits(text, starts, old_block)
    old_text, old_starts, _ = _stream(old_norm)
    # fewer copies than the file had: the cited one changed (or went), and the one left is some other code
    if hits and len(hits) >= len(_line_hits(old_text, old_starts, old_block)):
        code_lines, lead, trail = set(numbers), old_code[0] - a, b - old_code[-1]

        def lines_of(pos: int) -> tuple[int, int]:
            first = numbers[bisect.bisect_right(starts, pos) - 1]
            last = numbers[bisect.bisect_right(starts, pos + len(old_block) - 1) - 1]
            # the comment or blank lines the citation opened or closed with, where the new file still has some
            for _ in range(lead):
                if first - 1 < 1 or first - 1 in code_lines:
                    break
                first -= 1
            for _ in range(trail):
                if last + 1 > len(new_lines) or last + 1 in code_lines:
                    break
                last += 1
            return first, last

        new = min((lines_of(h) for h in hits), key=lambda r: abs(r[0] - a))  # the nearest copy
        return RangeVerdict((a, b), "cosmetic" if new == (a, b) else "moved", new)
    if b <= len(new_lines):  # the same lines, only their import lines reordered
        old_n = [(old_lines[n - 1], t) for n, t in old_norm if a <= n <= b]
        new_n = [(new_lines[n - 1], t) for n, t in new_norm if a <= n <= b]
        if sorted(t for _, t in old_n) == sorted(t for _, t in new_n) and all(
                _IMPORT.match(o[0]) and _IMPORT.match(n[0]) for o, n in zip(old_n, new_n, strict=True) if o[1] != n[1]):
            return RangeVerdict((a, b), "imports", (a, b))
    return RangeVerdict((a, b), "gone" if b > len(new_lines) else "changed")  # past the end: the cited lines are gone


def classify_file(path: str, old_text: str, new_text: str | None, ranges: list[list[int]]) -> list[RangeVerdict]:
    if new_text is None:
        return [RangeVerdict((a, b), "gone") for a, b in ranges]
    old_lines, new_lines, lang = old_text.splitlines(), new_text.splitlines(), _lang(path)
    return [classify_range(old_lines, new_lines, a, b, lang) for a, b in ranges]


def describe(path: str, verdicts: list[RangeVerdict]) -> str:
    """One line for the per-page record: what happened to the cited lines of *path*, none of them gone or changed."""
    moved = [v for v in verdicts if v.kind == "moved"]
    kinds = sorted({v.kind for v in verdicts} - {"unchanged", "moved"})
    bits = [f"moved {len(moved)} range(s)"] if moved else []
    bits += [{"cosmetic": "whitespace/comments only", "imports": "import order only"}[k] for k in kinds]
    return f"{path}: " + ", ".join(bits) if bits else f"{path}: unchanged"


def reanchor(md: str, moves: dict[str, dict[tuple[int, int], tuple[int, int]]]) -> str:
    """*md* with each citation of a moved range renumbered to where that code is now."""
    def sub(m: re.Match) -> str:
        a = int(m.group(2))
        has_end = m.group(3) is not None
        new = moves.get(m.group(1), {}).get((a, int(m.group(3) or a)))
        if new is None:
            return m.group(0)
        if not has_end and new[0] == new[1]:
            return f"[{m.group(1)}:L{new[0]}]"
        return f"[{m.group(1)}:L{new[0]}-L{new[1]}]"
    return CITE.sub(sub, md)


# ── the public surface ────────────────────────────────────────────────────────

_Q = "[\"'`]"
_SURFACE_PATTERNS: dict[str, tuple[str, ...]] = {
    "routes": (
        rf"@[A-Za-z_][A-Za-z0-9_]*\.(get|post|put|patch|delete|head|options|route|websocket|api_route)\([[:space:]]*{_Q}[^\"'`]*{_Q}",
        rf"(app|router|server|api|fastify)\.(get|post|put|patch|delete|all|route)\([[:space:]]*{_Q}/[^\"'`]*{_Q}",
    ),
    "cli": (
        rf"add_parser\([[:space:]]*{_Q}[^\"'`]+{_Q}",
        rf"add_argument\([[:space:]]*{_Q}-[^\"'`]+{_Q}",
        rf"\.command\([[:space:]]*{_Q}[^\"'`]+{_Q}",
    ),
    "env": (
        rf"os\.environ\[[[:space:]]*{_Q}[A-Za-z0-9_]+{_Q}",
        rf"os\.environ\.get\([[:space:]]*{_Q}[A-Za-z0-9_]+{_Q}",
        rf"getenv\([[:space:]]*{_Q}[A-Za-z0-9_]+{_Q}",
        r"process\.env\.[A-Za-z0-9_]+",
        rf"process\.env\[[[:space:]]*{_Q}[A-Za-z0-9_]+{_Q}",
        r"import\.meta\.env\.[A-Za-z0-9_]+",
    ),
}
_NOT_SHIPPED = ("tests", "test", "__tests__", "spec", "e2e", "fixtures", "node_modules", "docs", "examples")
_EXCLUDE = [f":(glob,exclude)**/{d}/**" for d in _NOT_SHIPPED] + [
    ":(glob,exclude)**/test_*", ":(glob,exclude)**/*_test.*", ":(glob,exclude)**/*.test.*",
    ":(glob,exclude)**/*.spec.*", ":(glob,exclude)**/conftest.py"]
_SOURCE_EXT = {"py", "js", "jsx", "ts", "tsx", "mjs", "cjs"}
_ROUTE_FILE = re.compile(r"(^|/)(app/(?:.*/)?route|pages/api/.*)\.(ts|tsx|js|jsx|mjs)$")
_DEP_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _git(repo_path: str, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", "-C", repo_path, *args], capture_output=True, encoding="utf-8",
                           errors="replace", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode in (0, 1) else None  # 1: git grep found nothing


def _one(item: str) -> str:
    return _WS.sub("", item).replace("'", '"').replace("`", '"')


def _deps(repo_path: str, sha: str, sub: str) -> set[str]:
    out: set[str] = set()

    def show(name: str) -> str | None:
        r = _git(repo_path, "show", f"{sha}:{'/'.join(p for p in (sub, name) if p)}")
        return r or None

    if text := show("pyproject.toml"):
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            data = {}
        # a scanned repo's manifest is data: any shape it has must not stop the plan for every repo
        raw = data.get("project")
        project: dict[str, Any] = raw if isinstance(raw, dict) else {}
        deps = project.get("dependencies")
        specs: list[Any] = list(deps) if isinstance(deps, list) else []
        groups = project.get("optional-dependencies")
        for group in (groups.values() if isinstance(groups, dict) else ()):
            specs += group if isinstance(group, list) else []
        out |= {f"py:{m.group(1).lower()}" for s in specs if isinstance(s, str) and (m := _DEP_NAME.match(s))}
        scripts = project.get("scripts")
        out |= {f"cli:{k}" for k in (scripts if isinstance(scripts, dict) else {})}  # console scripts are CLI surface
    if text := show("requirements.txt"):
        out |= {f"py:{m.group(1).lower()}" for line in text.splitlines()
                if not line.lstrip().startswith(("#", "-")) and (m := _DEP_NAME.match(line))}
    if text := show("package.json"):
        try:
            pkg = json.loads(text)
        except ValueError:
            pkg = {}
        if not isinstance(pkg, dict):
            pkg = {}
        for key in ("dependencies", "peerDependencies", "optionalDependencies"):
            named = pkg.get(key)
            out |= {f"js:{k}" for k in (named if isinstance(named, dict) else {})}
        bins = pkg.get("bin")
        if isinstance(bins, dict):
            out |= {f"cli:{k}" for k in bins}
        elif isinstance(bins, str) and isinstance(name := pkg.get("name"), str):
            # npm: a string bin is one command, named after the package with an @scope/ prefix removed
            slash = name.find("/")
            bare = name[slash + 1:] if name.startswith("@") and slash > 1 else name
            if bare:
                out.add(f"cli:{bare}")
    return out


def surface(repo, sha: str) -> dict[str, set[str]] | None:
    """The repo's public surface at *sha*, per kind (``PAGE_SURFACE``), read from the mirror's history; None if
    git can't read that commit."""
    sub = (getattr(repo, "subpath", "") or "").strip("/")
    spec = [sub or "."] + _EXCLUDE
    # -z: without it ls-tree C-quotes paths holding non-ASCII or special characters ("caf\303\251/x.py"),
    # which then match neither _ROUTE_FILE nor _lang nor the subpath prefix; git grep below reports them raw
    files = _git(repo.path, "ls-tree", "-r", "-z", "--name-only", sha, "--", sub or ".")
    if files is None:
        return None
    names = [f[len(sub) + 1:] if sub and f.startswith(sub + "/") else f for f in files.split("\0") if f]
    out: dict[str, set[str]] = {k: set() for k in ("routes", "cli", "env", "deps", "modules")}
    for kind, patterns in _SURFACE_PATTERNS.items():
        args = ["grep", "-I", "-h", "-o", "-E"]
        for p in patterns:
            args += ["-e", p]
        found = _git(repo.path, *args, sha, "--", *spec)
        if found is None:
            return None
        out[kind] |= {_one(x) for x in found.splitlines() if x.strip()}
    out["routes"] |= {f"file:{n}" for n in names if _ROUTE_FILE.search(n)}
    for n in names:
        parts = n.split("/")
        if len(parts) < 2 or _lang(n) not in _SOURCE_EXT:
            continue
        dirs = parts[:-1][:2]
        if any(d.startswith(".") or d in _NOT_SHIPPED for d in dirs):
            continue
        out["modules"].add("/".join(dirs))
    deps = _deps(repo.path, sha, sub)
    out["deps"] |= {d for d in deps if not d.startswith("cli:")}
    out["cli"] |= {d for d in deps if d.startswith("cli:")}
    return out


@dataclass
class SurfaceCache:
    """Surfaces read once per (repo, sha) within one plan: every page of a repo shares them."""
    seen: dict[tuple[str, str, str], dict[str, set[str]] | None] = field(default_factory=dict)

    def get(self, repo, sha: str) -> dict[str, set[str]] | None:
        key = (repo.path, (getattr(repo, "subpath", "") or "").strip("/"), sha)  # two repos can share a mirror
        if key not in self.seen:
            self.seen[key] = surface(repo, sha)
        return self.seen[key]


def surface_change(page: str, old: dict[str, Any] | None, new: dict[str, Any] | None) -> str | None:
    """Why *page*'s documented surface changed between two surfaces, or None."""
    if old is None or new is None:
        return None  # unreadable history: the cited lines and the max-age backstop still apply
    for kind in PAGE_SURFACE.get(page, ()):
        added, removed = sorted(new[kind] - old[kind]), sorted(old[kind] - new[kind])
        if added or removed:
            what = ([f"+{x}" for x in added[:3]] + [f"-{x}" for x in removed[:3]])
            more = len(added) + len(removed) - len(what)
            return f"{kind} changed: {', '.join(what)}" + (f" (+{more} more)" if more > 0 else "")
    return None
