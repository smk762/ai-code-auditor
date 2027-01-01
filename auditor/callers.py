"""Who calls the code a pack is about: the call sites and the tests that name it, for the pack's brief.

A finding names a file and a line. :func:`enclosing_symbol` turns that into the function or class around the
line (Python by ``ast``, TS/JS by a backwards scan for the nearest definition), and :func:`find_references`
lists where that name is called and which test files mention it, by ``git grep -w`` on the tree the pack was
built from. So the agent fixing it sees the other side of the contract before changing a signature or a
return value, and which tests already exercise it.

Matching is by name, not by type: a reference list can hold a same-named function elsewhere and miss a call
made through another name, a decorator or a framework. The brief says so. Names too generic to mean anything
(``run``, ``get``, dunders) and names with too many hits are skipped rather than listed. Every failure (no git,
a timeout, an unreadable file) returns nothing: callers are context, never a reason a pack isn't written.
"""
from __future__ import annotations

import ast
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_join

logger = logging.getLogger(__name__)

CALLERS_SHOWN = 12
TESTS_SHOWN = 8
# More raw hits than this and the name is too common for a list to help (or the grep would be the slow part).
MAX_RAW_HITS = 400
GREP_TIMEOUT_S = 20
_TS_SCAN_LINES = 300

_SOURCE_GLOBS = ("*.py", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs")
# Languages whose block comments open with '/*' and continue with a leading '*': only there is '*' a comment.
_C_BLOCK_COMMENT_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_EXCLUDES = (":(exclude,glob)**/node_modules/**", ":(exclude,glob)**/dist/**", ":(exclude,glob)**/build/**",
             ":(exclude,glob)**/.venv/**", ":(exclude,glob)**/vendor/**", ":(exclude,glob)**/*.min.js")
_IDENT = re.compile(r"^[A-Za-z_$][\w$]*$")
_GENERIC = frozenset({
    "main", "run", "get", "set", "init", "setup", "teardown", "test", "handler", "handle", "index", "default",
    "render", "update", "create", "delete", "remove", "call", "apply", "build", "load", "save", "close", "open",
    "start", "stop", "process", "execute", "parse", "constructor", "toString", "next", "send", "read", "write",
    "app", "router", "config", "data", "value", "name", "id", "self", "cls", "this", "fn", "cb",
})
_TS_DEFS = (
    re.compile(r"\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*[<(]"),
    re.compile(
        r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*(?:[^=\n]|=>)+)?=(?!=|>)\s*(?:async\s+)?"
        r"(?:function\b|[A-Za-z_$][\w$]*\s*=>|(?:<[^>]*>\s*)?\((?:[^()]|\([^()]*\))*\)\s*(?::\s*(?:[^=;{\n]|=>)+)?=>)"
    ),
    re.compile(r"\bclass\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"^\s*(?:(?:public|private|protected|static|async|override|readonly|get|set)\s+)*"
               r"([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\([^;]*\)\s*(?::[^\{;]*)?\{\s*$"),
)
_TS_NOT_NAMES = frozenset({"if", "for", "while", "switch", "catch", "return", "function", "with", "else", "do"})
# One ``git grep -n -z`` hit: path, NUL, line number, NUL, the line. With -z the path is printed whole however
# many ':' it holds, and a line of the path can't be mistaken for another hit's start.
_GREP_HIT = re.compile(r"([^\0\n]+)\0(\d+)\0([^\n]*)")


def is_test_path(path: str) -> bool:
    parts = Path(path).parts
    name = Path(path).name
    return (any(d in ("tests", "test", "__tests__", "spec", "e2e") for d in parts[:-1])
            or name.startswith("test_") or name == "conftest.py"
            or bool(re.search(r"(_test\.py|\.(test|spec)\.[cm]?[jt]sx?)$", name)))


def enclosing_symbol(root: str | Path, file_path: str, line: int) -> str:
    """The innermost function or class whose body holds *line*, or "" (module level, unreadable, other language)."""
    if line <= 0:
        return ""
    try:  # a finding's path is model output: read it only where it resolves inside the checkout
        path = safe_join(root, file_path, allow_absolute=True, label="file_path")
    except PathRefused:
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if path.suffix == ".py":
        return _py_enclosing(text, line)
    if path.suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}:
        return _ts_enclosing(text, line)
    return ""


def _py_enclosing(text: str, line: int) -> str:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return ""
    best: tuple[int, str] | None = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            end = getattr(node, "end_lineno", None) or node.lineno
            if start <= line <= end and (best is None or node.lineno > best[0]):
                best = (node.lineno, node.name)
    return best[1] if best else ""


def _ts_enclosing(text: str, line: int) -> str:
    """Nearest definition at or above *line* whose braces are still open at *line*. A heuristic: braces in strings
    and comments count too, so a wrong guess is possible and is why the brief calls the list references by name."""
    lines = text.splitlines()
    if line > len(lines):
        return ""
    balance = 0
    for i in range(line - 1, max(-1, line - 1 - _TS_SCAN_LINES), -1):
        src = lines[i]
        if i < line - 1:
            balance += src.count("{") - src.count("}")
        for pat in _TS_DEFS:
            m = pat.search(src)
            if m and m.group(1) not in _TS_NOT_NAMES:
                if i == line - 1 or balance > 0:
                    return m.group(1)
                break
    return ""


def _grep(tree: Path, symbol: str) -> list[tuple[str, int, str]] | None:
    """``git grep -w`` for *symbol* under *tree*: tracked files in a git tree, else the files on disk. None on a
    failure or more than :data:`MAX_RAW_HITS` hits."""
    base = ["git", "-C", str(tree), "grep", "-n", "-z", "-w", "-F", "-I", "--full-name", "-e", symbol, "--",
            *_SOURCE_GLOBS, *_EXCLUDES]
    for cmd in (base, [*base[:4], "--no-index", "--exclude-standard", *base[4:]]):
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=GREP_TIMEOUT_S,
                                 errors="replace", check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode == 1:
            return []
        if res.returncode == 0:
            break
        if res.returncode != 128 or "--no-index" in cmd:
            return None
    hits: list[tuple[str, int, str]] = []
    for path, num, src in _GREP_HIT.findall(res.stdout):
        hits.append((path, int(num), src))
        if len(hits) > MAX_RAW_HITS:
            return None
    return hits


def _def_pattern(symbol: str) -> re.Pattern[str]:
    s = re.escape(symbol)
    end = r"(?![\w$])"
    return re.compile(rf"^\s*(?:async\s+)?def\s+{s}{end}|^\s*(?:export\s+)?(?:default\s+)?class\s+{s}{end}|(?<![\w$])function\s*\*?\s*{s}{end}"
                      rf"|(?<![\w$])(?:const|let|var)\s+{s}\s*[:=]")


_NAMES_ONLY = re.compile(r"^[\w$\s,]*(?:(?:#|//).*)?$")
_IMPORT_OPEN = re.compile(r"^\s*(?:from\b[^#]*\bimport\s*\([^)]*$"
                           r"|(?:import|export)(?:\s+type)?\s*(?:[\w$]+\s*,\s*)?\{[^}]*$)")
_COMMENT_TAIL = re.compile(r"(?:#|//).*$")
IMPORT_LOOKBACK = 200


def _import_open(line: str) -> bool:
    return bool(_IMPORT_OPEN.match(_COMMENT_TAIL.sub("", line)))


def _in_import_block(root: Path, path: str, num: int, src: str, files: dict[str, list[str]]) -> bool:
    if not _NAMES_ONLY.match(src):
        return False
    if path not in files:
        try:
            files[path] = (root / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            files[path] = []
    lines = files[path]
    for i in range(min(num - 2, len(lines) - 1), max(-1, num - 2 - IMPORT_LOOKBACK), -1):
        if _import_open(lines[i]):
            return True
        if not _NAMES_ONLY.match(lines[i]):
            return False
    return False


def _reference_in_string(symbol: str, text: str) -> bool:
    """Whether the matching token is inside a simple JS string literal."""
    match = re.search(re.escape(symbol), text)
    if not match:
        return False
    quote = None
    for char in text[:match.start()]:
        if char in "'\"`":
            quote = None if quote == char else (char if quote is None else quote)
    return quote is not None


def _reference_text(symbol: str, path: str, text: str) -> str:
    """Keep a string-literal reference focused on the matching token, not later unrelated tokens."""
    if Path(path).suffix not in _C_BLOCK_COMMENT_SUFFIXES:
        return text
    match = re.search(re.escape(symbol), text)
    if not match:
        return text
    quote = None
    for char in text[:match.start()]:
        if char in "'\"`":
            quote = None if quote == char else (char if quote is None else quote)
    if quote is None:
        return text
    close = text.find(quote, match.end())
    return text if close < 0 else text[:match.end()] + quote + text[close + 1:]


def find_references(root: str | Path, symbol: str) -> dict[str, Any]:
    """Uses of *symbol* outside tests (not its definition, an import or a comment) and the test files that name it. {} when the name
    is unusable, too generic or too common, or the search failed."""
    sym = symbol.rsplit(".", 1)[-1].strip()
    if not _IDENT.match(sym) or len(sym) < 3 or sym.startswith("__") or sym in _GENERIC:
        return {}
    hits = _grep(Path(root), sym)
    if hits is None:
        return {}
    defn = _def_pattern(sym)
    callers: list[str] = []
    tests: list[str] = []
    files: dict[str, list[str]] = {}
    for path, num, src in hits:
        stripped = src.strip()
        comments = ("#", "//", "*", "/*") if Path(path).suffix in _C_BLOCK_COMMENT_SUFFIXES else ("#",)
        if stripped.startswith(comments) or defn.search(src):
            continue
        if is_test_path(path):
            if path not in tests:
                tests.append(path)
        elif (not re.match(r"^\s*(?:(?:import|from)\b|export\s*[{*])", src)
              and not _in_import_block(Path(root), path, num, src, files)):
            # A documentation string can mention several dollar-prefixed names.  Once it reaches a
            # ``$const`` marker, subsequent names are declaration examples rather than a reference to
            # the requested symbol (and must not make every such name a caller).
            in_c_string = Path(path).suffix in _C_BLOCK_COMMENT_SUFFIXES and _reference_in_string(sym, stripped)
            if not (in_c_string and re.search(r"\$const\b", stripped[:stripped.find(sym)])):
                callers.append(f"{path}:{num}: {_reference_text(sym, path, stripped)[:160]}")
    return {"symbol": sym, "callers": callers[:CALLERS_SHOWN], "callers_total": len(callers),
            "tests": tests[:TESTS_SHOWN], "tests_total": len(tests)}


def pack_callers(root: str | Path, file_path: str, line: int, symbol: str = "") -> dict[str, Any]:
    """The ``impact.callers`` block of a pack: *symbol* when the finding named one, else the function around
    *line*. {} when there's nothing to say, or the finding is in a test file (its "callers" are the runner)."""
    if is_test_path(str(file_path)):
        return {}
    try:
        sym = symbol or enclosing_symbol(root, file_path, line)
        return find_references(root, sym) if sym else {}
    except Exception:
        logger.warning("callers of %s:%s not listed", file_path, line, exc_info=True)
        return {}
