"""Verification targets (#917): where a scanned repo would gain from a property test or a formal check.

Lints and unit tests are the cheap check for CRUD and UI code. State-heavy flows (state machines, retries,
leases and idempotency, sync cursors, token expiry), round-trip pairs (encode/decode, parse/format) and money
arithmetic are where a property test, a model-based test or a bounded model checker finds the bug a hand-picked
example misses. ``ai-audit verification-targets`` reads each mirror's ``origin/dev`` through git objects
(:class:`auditor.repo_tree.MirrorTree`: ``rev-parse``, ``ls-tree``, ``cat-file``; never the working tree, a
fetch or a write) and names up to three such targets per repo, each with:

* the signals that point at it (``signals``: which pattern, on which line), and its ``score``, their weights summed;
* the tool for the file's language and the property to state in one line (``tool``, ``property``): hypothesis
  (``hypothesis.stateful`` for event sequences) for Python, fast-check (``fc.commands`` model-based runs) for
  TypeScript and JavaScript, proptest with Kani for Rust, rapid (gopter as the alternative) for Go, CBMC with
  libFuzzer or rapidcheck for C and C++. Dafny or Lean are only ever mentioned (``also``), never the default;
* ``spec``: a TLA+ (or P) spec, for a state machine or a protocol of retries, leases or sync, and ``statechart``:
  whether drawing its states would help a reviewer (only when the code names its states).

Signals are patterns over code with comments removed (strings too, for every keyword), per function or method
(Python by ``ast``, the brace languages by matching the braces after each definition):

=================  ==========================================================================================
``state_machine``  a ``match``/``switch`` on a state, status, phase or stage field, in a function that also
                   moves the state: it writes a state field, reads a transition table, or returns a state
                   (its return type, or the enum member it returns, is a state type). A ``switch`` that only
                   reads the state (a label, a colour, a dispatch) weighs one and is no target by itself.
                   A transition table the function reads; two or more distinct enum or literal values
                   written to a state field; a ``switch`` on an event or action beside a state that moves.
                   An enum named ``*State``/``*Status`` in the file adds one
``retry``          a loop with a retry or attempt counter, and a sleep or backoff in it
``concurrency``    leases, fencing tokens, idempotency keys, compare-and-swap, advisory locks, ``FOR UPDATE``
``round_trip``     a file (and owner: class, impl or receiver) defining both halves of encode/decode,
                   serialize/deserialize, marshal/unmarshal, pack/unpack, format/parse, compress/decompress,
                   encrypt/decrypt, escape/unescape, to_X/from_X or dump/load; a Rust type with both
                   ``FromStr`` and ``Display``
``money``          arithmetic or rounding over amounts, prices, balances, fees, refunds, cost or spend
``expiry``         an expiry, TTL or revocation compared with the clock
``sync``           a cursor, watermark or checkpoint advanced in a loop, or a reconcile/CRDT/vector clock
=================  ==========================================================================================

A target needs ``MIN_SCORE``; candidates rank by score, then by how many kinds of signal they show, and at most
one target is taken per file so three targets are three places. Nothing here is a finding: a repo with no
target is not a clean repo, and a target is a place to try a property, not a bug.

Not read: tests (``callers.is_test_path``, Go ``_test.go``, mocks), fixtures and vendored code
(``repo_tree.skipped``, ``vendored``), generated files (``reland.generated_path``/``generated_head`` and the
generated names below), a repo's ``exclude`` globs (``config/ecosystem.yaml``), UI code (``.tsx``, ``.jsx``,
``.vue``, ``.svelte``, and component, page, view, template and style directories) and CRUD layers (models,
schemas, views, routes, controllers, forms, admin, migrations), where a property test is rarely worth it.

Report-only: ``reports/verification_targets.json`` (it names other repos' files and functions, so it stays under
the gitignored ``reports/``), served by ``GET /audit/verification-targets.json``. It costs nothing (no model, no
network) and hands no work to an agent: no pack, no brief, no hand-off, so no UI form either. Nothing that
resolves, closes or gates packs, or decides autonomy, reads it (``test_verification_targets``). It publishes
nothing and reaches no suite target, so it runs in a profile too, over the profile's mirrors into its own state
dir. A later slice that turns a target into a pack must fence every name it takes from the repo as untrusted.
"""
from __future__ import annotations

import ast
import bisect
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from auditor import vendored
from auditor.callers import is_test_path
from auditor.fsutil import atomic_write_text
from auditor.reland import generated_head, generated_path
from auditor.repo_paths import excluded, mirror_paths, suite_repos
from auditor.repo_tree import MirrorTree, Tree, Unreadable, skipped

logger = logging.getLogger(__name__)

REPORT_NAME = "verification_targets.json"
TOP_N = 3
MIN_SCORE = 3
MIN_UNIT_LINES = 3
CONSTRUCTORS = frozenset({"__init__", "__new__", "__post_init__", "constructor"})
LONG_UNIT_LINES = 150

LANGUAGES = {
    ".py": "python",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp",
}
UI_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte")
UI_DIRS = frozenset({"components", "pages", "views", "templates", "static", "public", "styles", "widgets",
                     "layouts", "ui"})
CRUD_STEMS = frozenset({"models", "model", "schemas", "schema", "views", "urls", "forms", "admin", "crud",
                        "routes", "router", "routers", "controllers", "controller", "endpoints", "dao",
                        "repository", "repositories"})
CRUD_DIRS = frozenset({"migrations", "alembic", "controllers", "routes", "endpoints"})
GENERATED_DIRS = frozenset({"generated", "gen", "dist", "build", "out", "target", "coverage"})
_GENERATED_NAME = re.compile(r"(\.d\.ts|\.min\.[cm]?js|\.pb\.go|_pb2(_grpc)?\.py|\.generated\.\w+|_generated\.\w+"
                             r"|_gen\.go|\.bundle\.[cm]?js)$")
TOOLING_DIRS = frozenset({"scripts", "script", "tools", "bin", "eval", "evals", "demo", "demos", "bench"})
_MOCK_DIRS = frozenset({"mocks", "__mocks__", "testutil", "testing", "benches", "examples", "e2e"})

STATE_MACHINE, RETRY, CONCURRENCY, ROUND_TRIP, MONEY, EXPIRY, SYNC = (
    "state_machine", "retry", "concurrency", "round_trip", "money", "expiry", "sync")
KINDS = (STATE_MACHINE, RETRY, CONCURRENCY, ROUND_TRIP, MONEY, EXPIRY, SYNC)


# ── what a file is and whether it is read ───────────────────────────────────

def language(path: str) -> str:
    """The language a file is checked as, by suffix; "" for one this doesn't read."""
    return LANGUAGES.get(PurePosixPath(path).suffix.lower(), "")


def skip_reason(path: str) -> str:
    """Why *path* is never a target ("" when it is read): tests, fixtures, vendored, generated, UI or CRUD."""
    p = PurePosixPath(path)
    parts = {d.lower() for d in p.parts[:-1]}
    name = p.name.lower()
    if skipped(path):
        return "fixture or vendored"
    if is_test_path(path) or name.endswith("_test.go") or parts & _MOCK_DIRS:
        return "test"
    if generated_path(path) or _GENERATED_NAME.search(name) or parts & GENERATED_DIRS:
        return "generated"
    if name.endswith(UI_SUFFIXES) or parts & UI_DIRS:
        return "ui"
    if p.stem.lower() in CRUD_STEMS or parts & CRUD_DIRS:
        return "crud"
    if not language(path):
        return "language"
    return ""


# ── comments and strings ─────────────────────────────────────────────────────

_PY_LEX = re.compile(r"""(?P<s>[rbuRBUfF]{0,2}(?:'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\"|'(?:\\.|[^'\\\n])*'"""
                     r"""|"(?:\\.|[^"\\\n])*"))|(?P<c>\#[^\n]*)""")
_JS_LEX = re.compile(r"""(?P<s>'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`)"""
                     r"""|(?P<c>//[^\n]*|/\*[\s\S]*?\*/)""")
_RS_LEX = re.compile(r"""(?P<s>r(?P<rs_h>\#*)"[\s\S]*?"(?P=rs_h)|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\\n])')"""
                     r"""|(?P<c>//[^\n]*|/\*[\s\S]*?\*/)""")
_GO_LEX = re.compile(r"""(?P<s>`[^`]*`|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])+')|(?P<c>//[^\n]*|/\*[\s\S]*?\*/)""")
_C_LEX = re.compile(r"""(?P<s>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])+')|(?P<c>//[^\n]*|/\*[\s\S]*?\*/)""")
_LEX = {"python": _PY_LEX, "typescript": _JS_LEX, "javascript": _JS_LEX, "rust": _RS_LEX, "go": _GO_LEX,
        "c": _C_LEX, "cpp": _C_LEX}


def views(text: str, lang: str) -> tuple[str, str]:
    """``(code, bare)``: *text* without comments, and without comments or string contents (each string is
    ``""``). Both keep every newline, so a line number in either is the line in *text*."""
    lex = _LEX[lang]

    def strip(keep_strings: bool) -> Callable[[re.Match[str]], str]:
        def sub(m: re.Match[str]) -> str:
            if m.group("s") is not None and keep_strings:
                return m.group(0)
            nl = "\n" * m.group(0).count("\n")
            return ('""' + nl) if m.group("s") is not None else nl
        return sub
    return lex.sub(strip(True), text), lex.sub(strip(False), text)


# ── units: the functions and methods in a file ──────────────────────────────

@dataclass
class Unit:
    name: str
    owner: str
    start: int  # 1-based, inclusive
    end: int
    code: str = ""
    bare: str = ""

    @property
    def symbol(self) -> str:
        return f"{self.owner}.{self.name}" if self.owner else self.name

    @property
    def lines(self) -> int:
        return self.end - self.start + 1


def _python_units(text: str) -> list[Unit] | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):  # too deep or too big is unparsed, never fatal
        return None
    out: list[Unit] = []
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            out.append(Unit(node.name, "", node.lineno, node.end_lineno or node.lineno))
        elif isinstance(node, ast.ClassDef):
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef | ast.AsyncFunctionDef):
                    out.append(Unit(sub.name, node.name, sub.lineno, sub.end_lineno or sub.lineno))
    return out


_NOT_NAMES = frozenset({"if", "for", "while", "switch", "catch", "return", "function", "with", "else", "do",
                        "sizeof", "defined", "elif", "match", "loop", "new", "typeof", "await", "yield"})
# Each definition pattern ends at the "(" of its parameter list (the arrow form at its "=>"): the body's "{" is
# found after the balanced parameters and any return type (``_body_open``), never inside them.
_DEFS = {
    "typescript": (
        re.compile(r"^[ \t]*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<name>[A-Za-z_$][\w$]*)\s*"
                   r"(?:<[^>\n]*>)?\s*(?P<paren>\()", re.MULTILINE),
        re.compile(r"^[ \t]*(?:export\s+)?(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*(?::[^=\n]+)?=\s*"
                   r"(?:async\s+)?(?:function\b[^(\n]*(?P<paren>\()|\([^)]*\)\s*(?::[^=\n]+)?=>|[A-Za-z_$][\w$]*\s*=>)",
                   re.MULTILINE),
        re.compile(r"^[ \t]*(?:(?:public|private|protected|static|async|override|readonly|get|set)\s+)*"
                   r"(?P<name>[A-Za-z_$][\w$]*)\s*(?:<[^>\n]*>)?\s*(?P<paren>\()", re.MULTILINE),
    ),
    "rust": (re.compile(r"^[ \t]*(?:pub(?:\([^)]*\))?\s+)?(?:(?:async|const|unsafe|extern\s+\"[^\"]*\")\s+)*"
                        r"fn\s+(?P<name>\w+)\s*(?:<[^\n]*?>)?\s*(?P<paren>\()", re.MULTILINE),),
    "go": (re.compile(r"^func\s*(?:\(\s*(?:\w+\s+)?\*?\s*(?P<owner>\w+)[^)]*\)\s*)?(?P<name>\w+)\s*"
                      r"(?:\[[^\]\n]*\]\s*)?(?P<paren>\()", re.MULTILINE),),
    # indented too, after an access specifier: a C++ method inside its class or namespace
    "c": (re.compile(r"^[ \t]*(?:(?:public|private|protected)[ \t]*:[ \t]*)?(?:[A-Za-z_][\w:<>,~]*[ \t*&]+)+"
                     r"(?P<name>[A-Za-z_]\w*(?:::~?\w+)*)[ \t]*(?P<paren>\()", re.MULTILINE),),
}
_DEFS["javascript"] = _DEFS["typescript"]
_DEFS["cpp"] = _DEFS["c"]
_OWNERS = {
    "typescript": re.compile(r"^[ \t]*(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(?P<name>[A-Za-z_$][\w$]*)",
                             re.MULTILINE),
    "rust": re.compile(r"^[ \t]*impl(?:<[^>\n]*>)?\s+(?:[\w:]+(?:<[^>\n]*>)?\s+for\s+)?(?P<name>\w+)", re.MULTILINE),
    "cpp": re.compile(r"^[ \t]*(?:class|struct)\s+(?P<name>\w+)(?=[^;\n]*(?:\{|$))", re.MULTILINE),
}
_OWNERS["javascript"] = _OWNERS["typescript"]


def _block_end(bare: str, at: int, *, within_lines: int = 3) -> int | None:
    """The offset just past the ``}`` closing the first ``{`` after *at*, or None: a ``;`` first (a declaration),
    no ``{`` within *within_lines* lines, or braces that never close."""
    i, n, lines = at, len(bare), 0
    while i < n and bare[i] != "{":
        if bare[i] == ";":
            return None
        if bare[i] == "\n":
            lines += 1
            if lines > within_lines:
                return None
        i += 1
    depth = 0
    while i < n:
        c = bare[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


_CLOSE = {"(": ")", "[": "]", "{": "}"}


def _skip_group(bare: str, i: int) -> int | None:
    """The offset just past the bracket closing the one at *i*, or None when they don't balance."""
    stack: list[str] = []
    for j in range(i, len(bare)):
        c = bare[j]
        if c in _CLOSE:
            stack.append(_CLOSE[c])
        elif c in ")]}":
            if not stack or stack.pop() != c:
                return None
            if not stack:
                return j + 1
    return None


def _body_open(bare: str, paren: int, *, within_lines: int = 3) -> int | None:
    """The offset of the body's ``{`` for the parameter list opening at *paren*: past the balanced parameters
    (a destructured ``{ a, b }`` or a Go ``interface{}`` in them is no body) and any return type (Go
    ``interface{}``/``struct{...}``, generics, a tuple). None for a declaration (a ``;`` first) or no ``{`` within
    *within_lines* lines."""
    j = _skip_group(bare, paren)
    angle, lines, n = 0, 0, len(bare)
    while j is not None and j < n:
        c = bare[j]
        nxt = bare[j + 1:j + 2]
        if c == "\n":
            lines += 1
            if lines > within_lines:
                return None
        elif c == ";":
            return None
        elif c in "-=" and nxt == ">":  # -> and =>, never an angle bracket
            j += 2
            continue
        elif c == "<":
            angle += 1
        elif c == ">" and angle:
            angle -= 1
        elif c in "([" or (c == "{" and (angle or re.search(r"\b(?:interface|struct)\s*$", bare[max(0, j - 24):j]))):
            j = _skip_group(bare, j)
            continue
        elif c == "{":
            return j
        j += 1
    return None


def _arrow_open(bare: str, at: int) -> int | None:
    """An arrow function's body ``{`` right after its ``=>``; None for an expression body."""
    m = re.compile(r"\s*\{").match(bare, at)
    return m.end() - 1 if m else None


def _block_close(bare: str, open_at: int) -> int | None:
    """The offset just past the ``}`` matching the ``{`` at *open_at* (braces only), or None."""
    depth = 0
    for j in range(open_at, len(bare)):
        if bare[j] == "{":
            depth += 1
        elif bare[j] == "}":
            depth -= 1
            if depth == 0:
                return j + 1
    return None


def _brace_units(bare: str, lang: str) -> list[Unit]:
    nls = [i for i, c in enumerate(bare) if c == "\n"]

    def line_of(off: int) -> int:
        return bisect.bisect_right(nls, off - 1) + 1 if off > 0 else 1

    owners: list[tuple[int, int, str]] = []
    if (opat := _OWNERS.get(lang)) is not None:
        for m in opat.finditer(bare):
            if (end := _block_end(bare, m.end())) is not None:
                owners.append((m.start(), end, m.group("name")))
    defs: list[tuple[int, re.Match[str]]] = sorted(
        ((m.start(), m) for pat in _DEFS[lang] for m in pat.finditer(bare)), key=lambda x: x[0])
    out: list[Unit] = []
    upto = -1
    for start, m in defs:
        name = m.group("name")
        if start < upto or name in _NOT_NAMES:
            continue
        open_at = _body_open(bare, m.start("paren")) if m.group("paren") else _arrow_open(bare, m.end())
        end = _block_close(bare, open_at) if open_at is not None else None
        if end is None:
            continue
        owner = (m.groupdict().get("owner") or "") if lang == "go" else next(
            (o for s, e, o in reversed(owners) if s < start < e), "")
        if "::" in name:  # C++ out-of-line method: Foo::bar
            owner, name = name.rsplit("::", 1)
        out.append(Unit(name, owner, line_of(start), line_of(end - 1)))
        upto = end
    return out


def units(text: str, lang: str) -> tuple[list[Unit], str, str] | None:
    """The file's functions and methods with their text, and the file's ``(code, bare)`` views; None when a
    Python file doesn't parse."""
    code, bare = views(text, lang)
    found = _python_units(text) if lang == "python" else _brace_units(bare, lang)
    if found is None:
        return None
    code_lines, bare_lines = code.split("\n"), bare.split("\n")
    for u in found:
        u.code = "\n".join(code_lines[u.start - 1:u.end])
        u.bare = "\n".join(bare_lines[u.start - 1:u.end])
    return found, code, bare


# ── signals ──────────────────────────────────────────────────────────────────

@dataclass
class Signal:
    signal: str
    kind: str
    weight: int
    line: int
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"signal": self.signal, "kind": self.kind, "weight": self.weight, "line": self.line,
                "detail": self.detail}


_REF = r"(?:[A-Za-z_]\w*[ \t]*(?:\.|->|::)[ \t]*)*[A-Za-z_]\w*"  # a name or a dotted path, on one line
_STATE_WORD = re.compile(r"(?:^|_)(?:state|status|phase|stage)$")
_NOT_STATE_PART = re.compile(r"http|response|exit|return|code|use_state|set_state|statement|stateless")
_NOT_STATE_OWNER = frozenset({"response", "res", "resp", "request", "req", "proc", "process", "subprocess",
                              "completed", "http", "rv", "r", "ctx", "context", "react", "os", "sys"})


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _is_event_ref(ref: str) -> bool:
    parts = [p.strip() for p in re.split(r"\.|->|::", ref) if p.strip()]
    if len(parts) > 1 and parts[-1] in ("type", "kind"):
        parts = parts[:-1]
    return bool(parts) and bool(_EVENT_WORD.search(_snake(parts[-1])))


def is_state_ref(ref: str) -> bool:
    """Whether *ref* (``self.state``, ``order.status``, ``s.Phase``, ``currentState``) names a state field."""
    parts = [p.strip() for p in re.split(r"\.|->|::", ref) if p.strip()]
    if not parts:
        return False
    last = _snake(parts[-1])
    if not _STATE_WORD.search(last) or _NOT_STATE_PART.search(last):
        return False
    return not (len(parts) > 1 and parts[-2].lower() in _NOT_STATE_OWNER)


_SWITCH = {
    "python": re.compile(rf"^[ \t]*match\s+\(?(?P<ref>{_REF})", re.MULTILINE),
    "rust": re.compile(rf"\bmatch\s+\(?\s*&?\s*(?:mut\s+)?(?:\*\s*)?(?P<ref>{_REF})", re.MULTILINE),
    "go": re.compile(rf"\bswitch\s+(?P<ref>{_REF})\s*\{{", re.MULTILINE),
}
_C_SWITCH = re.compile(rf"\bswitch\s*\(\s*(?P<ref>{_REF})\s*\)", re.MULTILINE)
_EVENT_WORD = re.compile(r"(?:^|_)(?:event|action|msg|message|cmd|command|transition|signal)(?:_type|_kind)?$")
_PY_IF_STATE = re.compile(rf"^[ \t]*(?:if|elif)\s+(?P<ref>{_REF})\s*(?:==|is|in)\s", re.MULTILINE)
_ASSIGN = re.compile(rf"(?<![=!<>+\-*/%&|^.\w])(?P<ref>{_REF})[ \t]*(?::[ \t]*[\w\[\], .|]+)?[ \t]*:?=(?![=>])[ \t]*"
                     r"(?P<val>[^\n;,)}]+)")
_STATE_VALUE = re.compile(r"""^(?:(['"])[\w][\w\- ]*\1|(?:[A-Za-z_]\w*(?:\.|::))+[A-Z]\w*|[A-Z][A-Za-z0-9_]*)$""")
_NON_VALUES = frozenset({"None", "True", "False", "Null", "NULL", "Nil"})
# A state given a value where no assignment statement is: a field of an object or struct literal
# (``{...job, status: "done"}``, ``Peer { state: State::Open }``) or a keyword argument (``replace(o, status="paid")``).
_FIELD = re.compile(r"(?<![\w.>:])(?P<ref>[A-Za-z_]\w*)[ \t]*[:=](?![=>:])[ \t]*(?P<val>[^\n;,)}]+)")
_STATE_TYPE = re.compile(r"(?:State|Status|Phase|Stage)$|_(?:state|status|phase|stage)(?:_t)?$")
_PY_DEF = re.compile(r"[ \t]*(?:async[ \t]+)?def[ \t]+\w+[ \t]*")
_PY_ARROW = re.compile(r"[\s\\]*->")
_RETURN_MEMBER = re.compile(r"\breturn\s+(?P<q>(?:[A-Za-z_]\w*(?:\.|::))*[A-Za-z_]\w*)(?:\.|::)[A-Z]\w*")
_TABLE = re.compile(r"^[ \t]*(?:(?:export|pub(?:\([^)]*\))?|const|let|var|static|final|private|public|readonly|"
                    r"lazy_static!\s*\{\s*static\s+ref)\s+)*(?P<name>\w*(?:transitions?|next_states?|nextstates?|"
                    r"allowed_next\w*|state_machine|statemachine|state_table|statetable)\w*)\s*(?::[^=\n]+)?"
                    r"(?:=|:=)\s*(?:\{|\[|new\s+Map|map\[|HashMap|BTreeMap|dict\(|frozendict|MappingProxyType|&\[)",
                    re.MULTILINE | re.IGNORECASE)
_ENUM = re.compile(r"\bclass\s+(?P<a>\w*(?:State|Status|Phase|Stage))\s*\([^)]*Enum[^)]*\)"
                   r"|\benum\s+(?:class\s+)?(?P<b>\w*(?:State|Status|Phase|Stage|_state|_status|_phase))\b"
                   r"|\btype\s+(?P<c>\w*(?:State|Status|Phase|Stage))\s*(?:=\s*(?:[\"']|\|)|\s+(?:u?int\d*|string)\b)"
                   r"|^(?P<d>\w*(?:State|Status|Phase|Stage))\s*(?::\s*\w+)?\s*=\s*Literal\[", re.MULTILINE)

_LOOP = {"python": re.compile(r"^[ \t]*(?:async\s+)?(?:for|while)\b", re.MULTILINE),
         "rust": re.compile(r"\b(?:loop|while|for)\b"),
         "go": re.compile(r"\bfor\b"),
         "default": re.compile(r"\b(?:for|while|do)\b")}
_SLEEP = re.compile(r"\b(?:sleep|setTimeout|Sleep|delay|wait_exponential|jitter)\w*\s*[(!:]|\bsleep\b|\bbackoff\b",
                    re.IGNORECASE)
_IDENT = re.compile(r"\b[A-Za-z_]\w*\b")
# Each is matched against the words of an identifier (snake_case and camelCase split), never a substring.
# The substrings are present and rejected because matching is token-based: "currency" is in "concurrency",
# "lease" is in "release", "tax" is in "syntax", "ttl" is in "settle".
RETRY_WORDS = frozenset({"retry", "retries", "retrying", "retried", "attempt", "attempts", "backoff", "tries"})
CONC_WORDS = frozenset({"idempotent", "idempotency", "idempotence", "lease", "leases", "leased", "fencing", "cas",
                        "setnx"})
MONEY_WORDS = frozenset({"amount", "amounts", "price", "prices", "pricing", "balance", "balances", "invoice",
                         "invoices", "refund", "refunds", "charge", "charges", "fee", "fees", "cents", "currency",
                         "payout", "payouts", "subtotal", "tax", "taxes", "ledger", "cost", "costs", "usd", "spend",
                         "spent", "budget", "payment", "payments"})
EXPIRY_WORDS = frozenset({"expires", "expiry", "expiration", "expired", "expire", "ttl", "revoked", "revocation"})
SYNC_WORDS = frozenset({"watermark", "watermarks", "checkpoint", "checkpoints", "synced", "highwater"})
SYNC_STRONG_WORDS = frozenset({"lamport", "crdt", "crdts", "reconcile", "reconciler", "reconciliation", "reconciles"})
_SQL_LOCK = re.compile(r"\bFOR\s+UPDATE\b|\bSKIP\s+LOCKED\b|advisory_(?:xact_)?(?:un)?lock(?:_shared)?|advisoryX?Lock|compare_?and_?swap|"
                       r"compareAndSwap|CompareAndSwap|\bIf-Match\b", re.IGNORECASE)
_ARITH = re.compile(r"(?<!\[)[\w)\]](?:[ \t]+(?:\*\*|[-+*/])=?[ \t]+|(?:\*\*|[-+*/])=?)[\w(]")
_ROUND = re.compile(r"\b(?:round|Decimal|quantize|BigInt|toFixed|Math\.(?:round|floor|ceil)|ceil|floor)\b")
_FLOAT = re.compile(r"\b(?:float|parseFloat|f64|f32|float64|float32|double)\b")
_NOW = re.compile(r"\b(?:now|utcnow|time\.time|Date\.now|Instant::now|SystemTime::now|time\.Now|monotonic|"
                  r"clock|today)\b")
# A comparison spaced as one: never ->, =>, <-, a generic's <T>
_COMPARE = re.compile(r"[ \t](?:<=?|>=?)[ \t]")


def ident_hits(text: str, words: frozenset[str], *, own: str = "") -> list[tuple[str, int]]:
    """``(identifier, offset)`` for each identifier in *text* that has one of *words* as a word (*own*, the unit's
    own name, aside: a function called ``with_retries`` is not evidence of itself)."""
    return [(m.group(0), m.start()) for m in _IDENT.finditer(text)
            if m.group(0) != own and words.intersection(_name_words(m.group(0)))]


# A write to an attribute or a subscript (never a bare local), or a delete or pop from one.
_MUTATION = re.compile(r"(?P<lhs>\b[A-Za-z_]\w*(?:\s*(?:\.|->)\s*\w+|\[[^\]\n]*\])+)\s*(?:[-+]?=(?!=)|\.(?:pop|remove|"
                       r"discard|delete|clear|insert|add|set|setdefault|update)\s*\()|\bdel\s+(?P<del>[\w.]+\[)")
_HANDLES_ONLY = frozenset({"error", "errors", "exception", "refused", "timeout", "unavailable", "failure", "failed",
                           "granted", "wait", "s", "ms", "kind"})


def _manages(ident: str) -> bool:
    """Whether a lease or key name is one the code works with, not an error it catches (``GpuLeaseTimeout``), a
    setting (``LEASE_WAIT_S``) or a constant (``LEASE``, ``CAS``): code that only handles a lease's failure has no
    lease logic to check."""
    words = _name_words(ident)
    # All-caps is a constant whatever the word count: ``LEASE`` is as much a constant as ``LEASE_WAIT_S``.
    return not ident.strip("_").isupper() and not (words and words[-1] in _HANDLES_ONLY)


def _sync_cursor(ident: str) -> bool:
    w = _name_words(ident)
    return "cursor" in w and bool({"next", "last", "page", "resume", "sync"} & set(w))


def _line_around(text: str, off: int) -> str:
    """The whole line of *text* that holds offset *off*."""
    end = text.find("\n", off)
    return text[text.rfind("\n", 0, off) + 1:end if end != -1 else len(text)]


def _line_at(text: str, off: int, base: int) -> int:
    return base + text.count("\n", 0, off)


def _py_return_type(bare: str) -> str:
    """The return annotation of the ``def`` that *bare* starts with: from the ``->`` after its balanced parameters to
    the header's own colon, the first outside brackets (never one in an annotation, a slice or the body)."""
    m = _PY_DEF.match(bare)
    at: int | None = m.end() if m else None
    if at is not None and bare[at:at + 1] == "[":  # type parameters: def f[T: (int, str)](...)
        at = _skip_group(bare, at)
    at = _skip_group(bare, at) if at is not None else None
    arrow = _PY_ARROW.match(bare, at) if at is not None else None
    j = start = arrow.end() if arrow else len(bare)
    while j < len(bare) and bare[j] != ":":
        past = _skip_group(bare, j) if bare[j] in _CLOSE else j + 1
        if past is None:
            return ""
        j = past
    return bare[start:j].strip()


def _trailing_return(tail: str) -> str:
    """The type after the ``->`` of a C++ signature's *tail* (what follows its parameters), or "". A ``->`` inside
    brackets (``noexcept(noexcept(a->b))``) is member access."""
    i = 0
    while i < len(tail):
        if tail.startswith("->", i):
            return tail[i + 2:]
        i = (_skip_group(tail, i) or len(tail)) if tail[i] in _CLOSE else i + 1
    return ""


def _brace_outside_types(head: str) -> bool:
    """Whether *head*, the text before a parameter list, opens a ``{`` outside its type parameters (``[...]`` or
    ``<...>``): that brace is a body's, so the ``(`` after it isn't the parameter list."""
    depth = 0
    for i, c in enumerate(head):
        if c in "[<":
            depth += 1
        elif c in "]>" and depth and head[i - 1] not in "-=":  # -> and => close nothing
            depth -= 1
        elif c == "{" and not depth:
            return True
    return False


def _return_type(u: Unit, lang: str) -> str:
    """The text of *u*'s declared return type ("" when it has none, or the signature can't be read)."""
    b = u.bare
    if lang == "python":
        return _py_return_type(b)
    go = _DEFS["go"][0].match(b) if lang == "go" else None
    paren = go.start("paren") if go else b.find("(")
    if paren < 0 or _brace_outside_types(b[:paren]):
        return ""
    after, body = _skip_group(b, paren), _body_open(b, paren)
    tail = b[after:body] if after is not None and body is not None else ""
    if lang in ("c", "cpp"):  # the type comes before the name, unless it trails (``auto f() -> T``)
        return _trailing_return(tail) or re.sub(rf"(?:\w+::)*~?{re.escape(u.name)}\s*$", "", b[:paren])
    return tail


def _is_state_type(name: str, enums: dict[str, int]) -> bool:
    return name in enums or bool(_STATE_TYPE.search(name))


def _returns_state(u: Unit, lang: str, enums: dict[str, int]) -> bool:
    """Whether *u* hands back a state: its return type names a state type, or it returns a state enum's member."""
    if any(_is_state_type(m.group(0), enums) for m in _IDENT.finditer(_return_type(u, lang))):
        return True
    return any(_is_state_type(re.split(r"\.|::", m.group("q"))[-1], enums) for m in _RETURN_MEMBER.finditer(u.bare))


def _field_write(code: str, *, after_line: int) -> bool:
    """Whether a state is given a state value as a literal's field or a keyword argument, below the unit's line
    *after_line* (0-based: the first switch's, so a parameter's type or default is never one)."""
    for i, ln in enumerate(code.split("\n")):
        if i > after_line and any(is_state_ref(m.group("ref")) and m.group("val").strip() not in _NON_VALUES
                                  and _STATE_VALUE.match(m.group("val").strip()) for m in _FIELD.finditer(ln)):
            return True
    return False


def unit_signals(u: Unit, lang: str, *, tables: dict[str, int], enums: dict[str, int]) -> list[Signal]:
    """Every signal in *u*. *tables* and *enums* are the file's transition tables and state enums by name."""
    out: list[Signal] = []
    b, c, base = u.bare, u.code, u.start
    switch_pats = [_SWITCH[lang]] if lang in _SWITCH else [_C_SWITCH]
    state_refs: set[str] = set()
    switches: list[tuple[int, str]] = []
    event_switch: Signal | None = None
    for pat in switch_pats:
        for m in pat.finditer(b):
            ref = m.group("ref")
            if is_state_ref(ref):
                state_refs.add(ref)
                switches.append((_line_at(b, m.start(), base), ref))
            elif event_switch is None and _is_event_ref(ref):
                event_switch = Signal("switch_on_event", STATE_MACHINE, 2, _line_at(b, m.start(), base),
                                      f"switch on the event `{ref}`")
    if lang == "python":
        ifs = [m for m in _PY_IF_STATE.finditer(b) if is_state_ref(m.group("ref"))]
        if len(ifs) >= 3 and not state_refs:
            out.append(Signal("if_chain_on_state", STATE_MACHINE, 2, _line_at(b, ifs[0].start(), base),
                              f"{len(ifs)} branches on `{ifs[0].group('ref')}`"))
    values: dict[str, set[str]] = {}
    first: dict[str, int] = {}
    attr_write = False  # a state attribute given any value (``self.state = nxt``): a write, though it names no state
    for m in _ASSIGN.finditer(c):
        ref, val = m.group("ref"), m.group("val").strip()
        before = c[:m.start()].rstrip()[-1:]
        if before in ("(", ",") or not is_state_ref(ref) or val in _NON_VALUES:
            continue
        attr_write = attr_write or bool(re.search(r"\.|->|::", ref))
        if not _STATE_VALUE.match(val):
            continue
        values.setdefault(ref, set()).add(val)
        first.setdefault(ref, _line_at(c, m.start(), base))
    for ref, vals in values.items():
        if len(vals) >= 2:
            out.append(Signal("state_writes", STATE_MACHINE, 3 if len(vals) >= 3 else 2, first[ref],
                              f"`{ref}` set to {len(vals)} states"))
    table_reads = [(name, line) for name, line in tables.items() if re.search(rf"\b{re.escape(name)}\b", b)]
    # A switch on a state is a state machine only where the state also moves. One that only reads it (a label, a
    # colour, a dispatch to handlers) has no transition a property could break, so it weighs too little to be a
    # target by itself, state enum or not.
    moves = bool(switches) and (bool(values) or attr_write or bool(table_reads) or _returns_state(u, lang, enums)
                                or _field_write(c, after_line=switches[0][0] - base))
    word = "match" if lang in ("python", "rust") else "switch"
    for line, ref in switches:
        out.append(Signal("switch_on_state", STATE_MACHINE, 3 if moves else 1, line,
                          f"{word} on `{ref}`" + ("" if moves else ", which only reads it")))
    if event_switch is not None and (values or moves):
        out.append(event_switch)
    for name, line in table_reads:
        out.append(Signal("transition_table", STATE_MACHINE, 3, line, f"reads the transition table `{name}`"))
    if any(s.kind == STATE_MACHINE for s in out):
        used = [n for n in enums if re.search(rf"\b{re.escape(n)}\b", b)]
        if used:
            out.append(Signal("state_enum", STATE_MACHINE, 1, enums[used[0]], f"states from the enum `{used[0]}`"))

    loop = _LOOP.get(lang, _LOOP["default"])
    retries = ident_hits(b, RETRY_WORDS, own=u.name)
    if retries and loop.search(b):
        sleep = _SLEEP.search(b)
        out.append(Signal("retry_loop", RETRY, 3 if sleep else 2, _line_at(b, retries[0][1], base),
                          f"a loop over `{retries[0][0]}`" + (" with a sleep or backoff" if sleep else "")))
    strong = ([(w, _line_at(b, o, base)) for w, o in ident_hits(b, CONC_WORDS, own=u.name) if _manages(w)]
              + [(m.group(0), _line_at(c, m.start(), base)) for m in _SQL_LOCK.finditer(c)])
    if strong:
        names = sorted({w for w, _ in strong})[:3]
        # code that takes a lease or passes a key along is weak; code that keeps them (writes or drops a lease held
        # in an attribute or a map, or locks rows) is where a protocol property can fail
        keeps = any(_SQL_LOCK.fullmatch(w) for w in names) or any(
            ident_hits(m.group("lhs") or m.group("del"), CONC_WORDS) for m in _MUTATION.finditer(b))
        weight = 3 if keeps else 2
        out.append(Signal("lease_or_idempotency", CONCURRENCY, weight, min(n for _, n in strong),
                          "uses " + ", ".join(f"`{n}`" for n in names)))
    # money counts only on lines that do arithmetic or rounding with it, never a name merely mentioned
    money_lines = [(i, hits) for i, ln in enumerate(b.split("\n"))
                   if (_ARITH.search(ln) or _ROUND.search(ln)) and (hits := ident_hits(ln, MONEY_WORDS))]
    money_hits = [(w, 0) for _, hits in money_lines for w, _ in hits]
    money = {w for w, _ in money_hits}
    if len(money) >= 2 and len(money_lines) >= 2:
        detail = f"arithmetic over {', '.join(f'`{w}`' for w in sorted(money)[:3])}"
        if _FLOAT.search(b):
            detail += " in floating point"
        out.append(Signal("money_arithmetic", MONEY, 3 if len(money) >= 4 else 2, base + money_lines[0][0], detail))
    exp = [(w, o) for w, o in ident_hits(b, EXPIRY_WORDS, own=u.name) if _COMPARE.search(_line_around(b, o))]
    if exp and _NOW.search(b):
        out.append(Signal("expiry_check", EXPIRY, 2, _line_at(b, exp[0][1], base),
                          f"compares `{exp[0][0]}` with the clock"))
    ss = ident_hits(b, SYNC_STRONG_WORDS, own=u.name)
    sy = ident_hits(b, SYNC_WORDS, own=u.name) or [(m.group(0), m.start()) for m in _IDENT.finditer(b)
                                                   if m.group(0) != u.name and _sync_cursor(m.group(0))]
    clocks = [(w, o) for w, o in ss if {"lamport", "crdt", "crdts"} & set(_name_words(w))]
    if clocks:
        out.append(Signal("logical_clock", SYNC, 3, _line_at(b, clocks[0][1], base), f"uses `{clocks[0][0]}`"))
    elif ss:  # a call to reconcile() is not reconciliation logic by itself
        out.append(Signal("reconcile", SYNC, 2, _line_at(b, ss[0][1], base), f"uses `{ss[0][0]}`"))
    if sy and loop.search(b):
        out.append(Signal("cursor_loop", SYNC, 2, _line_at(b, sy[0][1], base), f"advances `{sy[0][0]}` in a loop"))
    return out


# ── round trips: both halves defined side by side ───────────────────────────

ROUND_TRIP_PAIRS: tuple[tuple[str, str, int], ...] = (
    ("encode", "decode", 3), ("serialize", "deserialize", 3), ("marshal", "unmarshal", 3), ("pack", "unpack", 3),
    ("format", "parse", 3), ("stringify", "parse", 3), ("compress", "decompress", 3), ("encrypt", "decrypt", 3),
    ("escape", "unescape", 3), ("quote", "unquote", 3), ("encode", "parse", 2), ("to", "from", 2),
    ("dump", "load", 2), ("dumps", "loads", 2),
)
_MIN_PAIR_LINES = 6


def _name_words(name: str) -> list[str]:
    return [w for w in re.split(r"_+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower())
            if w]


def round_trips(us: list[Unit]) -> list[tuple[Unit, Unit, int]]:
    """Pairs of units (same owner, the same name but for the verb) that undo each other, strongest pair first."""
    out: list[tuple[Unit, Unit, int]] = []
    seen: set[frozenset[int]] = set()
    for a_verb, b_verb, weight in ROUND_TRIP_PAIRS:
        # (owner, the name with the verb taken out) -> verb -> units: encode_frame and decode_frame meet.
        # Several units can share a shape and a verb (overloads, or the same name twice); each must be able to pair.
        halves: dict[tuple[str, tuple[str, ...]], dict[str, list[Unit]]] = {}
        for u in us:
            words = _name_words(u.name)
            for verb in (a_verb, b_verb):
                if verb in words:
                    i = words.index(verb)
                    shape = (u.owner, tuple(words[:i] + ["*"] + words[i + 1:]))
                    bucket = halves.setdefault(shape, {}).setdefault(verb, [])
                    if not any(kept is u for kept in bucket):
                        bucket.append(u)
        for pair in halves.values():
            for ua in pair.get(a_verb, ()):
                for ub in pair.get(b_verb, ()):
                    if ua is ub or ua.lines + ub.lines < _MIN_PAIR_LINES:
                        continue
                    ids = frozenset((id(ua), id(ub)))
                    if ids not in seen:
                        seen.add(ids)
                        out.append((ua, ub, weight))
    return out


_RS_FROMSTR = re.compile(r"\bimpl(?:<[^>\n]*>)?\s+(?:std::str::|core::str::)?FromStr\s+for\s+(?P<t>\w+)")
_RS_DISPLAY = re.compile(r"\bimpl(?:<[^>\n]*>)?\s+(?:std::fmt::|core::fmt::|fmt::)?Display\s+for\s+(?P<t>\w+)")


# ── tools and properties per language ───────────────────────────────────────

STATEFUL = frozenset({STATE_MACHINE, RETRY, CONCURRENCY, SYNC})
SPEC_KINDS = frozenset({STATE_MACHINE, RETRY, CONCURRENCY, SYNC})
_ALGORITHM_NOTE = "Dafny or Lean only if this is a core algorithm that rarely changes (mentioned, never the default)"

_TOOLS: dict[str, dict[str, Any]] = {
    "python": {"name": "hypothesis", "property": "hypothesis `@given` property test",
               "stateful": "hypothesis.stateful `RuleBasedStateMachine`: one rule per event, an invariant per bad state",
               "also": []},
    "typescript": {"name": "fast-check", "property": "fast-check `fc.assert(fc.property(...))`",
                   "stateful": "fast-check model-based test (`fc.commands` with `fc.modelRun`) against a simple model",
                   "also": []},
    "rust": {"name": "proptest", "property": "proptest `proptest!` property test",
             "stateful": "proptest-state-machine (or a proptest over event vectors) against a reference model",
             "also": ["Kani `#[kani::proof]`: the same property checked for every input up to a bound"]},
    "go": {"name": "rapid", "property": "rapid `rapid.Check` property test",
           "stateful": "rapid state machine (`t.Repeat` with one action per event) checked after each step",
           "also": ["gopter, if the repo already uses it"]},
    "c": {"name": "CBMC", "property": "CBMC harness: nondeterministic inputs and `__CPROVER_assert` on the property",
          "stateful": "CBMC harness over a bounded sequence of nondeterministic events",
          "also": ["libFuzzer for parsers and decoders"]},
    "cpp": {"name": "CBMC", "property": "CBMC harness: nondeterministic inputs and `__CPROVER_assert` on the property",
            "stateful": "CBMC harness over a bounded sequence of nondeterministic events",
            "also": ["rapidcheck for property tests", "libFuzzer for parsers and decoders"]},
}
_TOOLS["javascript"] = _TOOLS["typescript"]


def suggest(lang: str, kind: str) -> dict[str, Any]:
    """The tool for *lang* and *kind*: ``{"name", "how", "also"}``."""
    t = _TOOLS[lang]
    also = list(t["also"])
    if kind in (ROUND_TRIP, MONEY):
        also.append(_ALGORITHM_NOTE)
    return {"name": t["name"], "how": t["stateful"] if kind in STATEFUL else t["property"], "also": also}


def property_for(kind: str, *, detail: dict[str, str]) -> str:
    """The property to state, in one line."""
    if kind == STATE_MACHINE:
        if f := detail.get("field"):
            return f"no sequence of events drives `{f}` into a state or transition the code doesn't allow"
        return "no sequence of events reaches a state or transition the code doesn't allow"
    if kind == ROUND_TRIP:
        if detail.get("property"):
            return detail["property"]
        return f"`{detail.get('back', 'decode')}({detail.get('forth', 'encode')}(x)) == x` for every valid x"
    if kind == RETRY:
        return ("for any sequence of failures, attempts stay within the limit, the delay never shrinks, and the "
                "first success stops the retries")
    if kind == CONCURRENCY:
        return ("the same request applied twice leaves the state it leaves applied once, and no two holders hold "
                "the lease at the same time")
    if kind == MONEY:
        return ("money is conserved: the parts sum to the total, rounding never drifts past one minor unit, and "
                "no balance goes negative")
    if kind == EXPIRY:
        return "a credential is accepted exactly when the clock is inside its validity window and it isn't revoked"
    return "replaying from any checkpoint ends in the same state: no item lost or applied twice"


# ── a file and a repo ────────────────────────────────────────────────────────

@dataclass
class Candidate:
    path: str
    line: int
    symbol: str
    language: str
    signals: list[Signal] = field(default_factory=list)
    detail: dict[str, str] = field(default_factory=dict)
    lines: int = 0

    def _by_kind(self) -> dict[str, int]:
        best: dict[tuple[str, str], int] = {}
        for s in self.signals:
            best[(s.kind, s.signal)] = max(best.get((s.kind, s.signal), 0), s.weight)
        weight: dict[str, int] = {}
        for (kind, _), w in best.items():
            weight[kind] = weight.get(kind, 0) + w
        return weight

    @property
    def score(self) -> int:
        """The strongest kind's signals, one more when a second kind is there too, less for a long unit: a
        function that does everything collects weak signals of every kind and is no place for one property."""
        by = sorted(self._by_kind().values(), reverse=True)
        if not by:
            return 0
        penalty = 3 if self.lines > LONG_UNIT_LINES * 2 else 1 if self.lines > LONG_UNIT_LINES else 0
        if TOOLING_DIRS & {d.lower() for d in PurePosixPath(self.path).parts[:-1]}:
            penalty += 1  # a maintenance script's retry is rarely where a property pays off
        return by[0] + (1 if len(by) > 1 and by[1] >= 2 else 0) - penalty

    @property
    def kinds(self) -> list[str]:
        weight = self._by_kind()
        return sorted(weight, key=lambda k: (-weight[k], KINDS.index(k)))

    def as_target(self) -> dict[str, Any]:
        kind = self.kinds[0]
        states = [s for s in self.signals if s.kind == STATE_MACHINE]
        named = any(s.signal in ("switch_on_state", "transition_table", "state_writes", "state_enum") for s in states)
        return {
            "path": self.path, "line": self.line, "symbol": self.symbol, "language": self.language,
            "kind": kind, "kinds": self.kinds, "score": self.score,
            "signals": [s.as_dict() for s in sorted(self.signals, key=lambda s: (-s.weight, s.line))],
            "tool": suggest(self.language, kind),
            "property": property_for(kind, detail=self.detail),
            "spec": ("TLA+ (or P): states, events and the invariant, checked over every interleaving"
                     if kind in SPEC_KINDS else None),
            "statechart": {"helps": named, "why": ("the code names its states: draw them and the events between them "
                                                   "so a reviewer can check the transitions")
                           if named else "the states aren't named in the code; a statechart would be a guess"},
        }


def file_candidates(path: str, text: str) -> list[Candidate] | None:
    """Every candidate in one file, scored (below ``MIN_SCORE`` included); None when it doesn't parse."""
    lang = language(path)
    got = units(text, lang)
    if got is None:
        return None
    every, code, _bare = got
    us = [u for u in every if u.lines >= MIN_UNIT_LINES]
    # a transition table is module- or class-level: a local named transitions inside a function is just a list
    tables = {}
    for m in _TABLE.finditer(code):
        ln = code.count("\n", 0, m.start()) + 1
        if not any(u.start <= ln <= u.end for u in every):
            tables[m.group("name")] = ln
    enums = {next(g for g in m.groups() if g): code.count("\n", 0, m.start()) + 1 for m in _ENUM.finditer(code)}
    out: list[Candidate] = []
    referenced: set[str] = set()
    # a constructor is wiring, not a property candidate, but a table only it reads is used, not an orphan.
    # scan every constructor, including those under MIN_UNIT_LINES, which never reach the loop below.
    for u in every:
        if u.name in CONSTRUCTORS:
            sig = unit_signals(u, lang, tables=tables, enums=enums)
            referenced |= {n for n in tables
                           if any(s.signal == "transition_table" and f"`{n}`" in s.detail for s in sig)}
    for u in us:
        if u.name in CONSTRUCTORS:  # wiring, not the logic a property would check
            continue
        sig = unit_signals(u, lang, tables=tables, enums=enums)
        if not sig:
            continue
        cand = Candidate(path, u.start, u.symbol, lang, sig, lines=u.lines)
        field_ = next((m for s in sig if s.signal in ("switch_on_state", "state_writes")
                       for m in [re.search(r"`([^`]+)`", s.detail)] if m), None)
        if field_:
            cand.detail["field"] = field_.group(1)
        referenced |= {n for n in tables
                       if any(s.signal == "transition_table" and f"`{n}`" in s.detail for s in sig)}
        out.append(cand)
    for name, line in tables.items():
        if name not in referenced:
            out.append(Candidate(path, line, name, lang,
                                 [Signal("transition_table", STATE_MACHINE, 3, line, f"the transition table `{name}`")]))
    for ua, ub, weight in round_trips(us):
        sym = f"{ua.symbol} / {ub.symbol}"
        out.append(Candidate(path, min(ua.start, ub.start), sym, lang,
                             [Signal("round_trip_pair", ROUND_TRIP, weight, min(ua.start, ub.start),
                                     f"`{ua.name}` and `{ub.name}` undo each other")],
                             {"forth": ua.name, "back": ub.name}))
    if lang == "rust":
        displays = {m.group("t") for m in _RS_DISPLAY.finditer(code)}
        for m in _RS_FROMSTR.finditer(code):
            if m.group("t") in displays:
                line = code.count("\n", 0, m.start()) + 1
                out.append(Candidate(path, line, f"{m.group('t')}: Display / FromStr", lang,
                                     [Signal("round_trip_pair", ROUND_TRIP, 3, line,
                                             f"`{m.group('t')}` implements both Display and FromStr")],
                                     {"property": f"`x.to_string().parse::<{m.group('t')}>() == Ok(x)` for every x"}))
    return out


def rank(cands: Iterable[Candidate], *, top: int = TOP_N) -> list[Candidate]:
    """The *top* candidates at ``MIN_SCORE`` or above: highest score, then the most kinds of signal; one per file."""
    if top <= 0:
        return []
    ordered = sorted((c for c in cands if c.score >= MIN_SCORE),
                     key=lambda c: (-c.score, -len(c.kinds), c.path, c.line))
    out: list[Candidate] = []
    files: set[str] = set()
    for c in ordered:
        if len(out) >= top:
            break
        if c.path in files:
            continue
        files.add(c.path)
        out.append(c)
    return out


def _vendoring(tree: Tree) -> tuple[vendored.Vendoring, vendored.Reader]:
    def read(rel: str) -> bytes | None:
        try:
            return tree.text(rel).encode("utf-8")
        except Unreadable:
            return None
    return vendored.load(vendored.manifests_in(tree.files), read), read


def assess(tree: Tree, *, exclude: Iterable[str] = (), top: int = TOP_N) -> dict[str, Any]:
    """The verification targets in one repo's *tree*, with what was read and what was skipped and why."""
    exclude = tuple(exclude)
    vend, read = _vendoring(tree)
    skips: dict[str, int] = {}
    languages: dict[str, int] = {}
    unparsed: list[str] = []
    unreadable: list[str] = []
    cands: list[Candidate] = []
    for path in sorted(tree.files):
        if not language(path) and not path.lower().endswith(UI_SUFFIXES):
            continue
        why = skip_reason(path)
        if not why and exclude and excluded(path, exclude):
            why = "excluded"
        if not why and vend.why(path, read):
            why = "fixture or vendored"
        if not why:
            try:
                text = tree.text(path)
            except Unreadable:
                unreadable.append(path)
                continue
            if generated_head(text):
                why = "generated"
            else:
                got = file_candidates(path, text)
                languages[language(path)] = languages.get(language(path), 0) + 1
                if got is None:
                    unparsed.append(path)
                else:
                    cands.extend(got)
                continue
        skips[why] = skips.get(why, 0) + 1
    picked = rank(cands, top=top)
    return {"dev_sha": tree.sha, "languages": languages, "files_read": sum(languages.values()),
            "skipped": dict(sorted(skips.items())), "unparsed": unparsed[:20], "unreadable": unreadable[:20],
            "candidates": sum(c.score >= MIN_SCORE for c in cands),
            "targets": [c.as_target() for c in picked]}


# ── run ──────────────────────────────────────────────────────────────────────

def _output_dir(output_dir: str | Path | None) -> Path:
    return Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")


def _excludes() -> dict[str, tuple[str, ...]]:
    from auditor.pack_gc import path_excludes

    return path_excludes()


def run(output_dir: str | Path | None = None, *, mirrors_path: str | Path | None = None,
        repos: list[str] | None = None, top: int = TOP_N, write: bool = True,
        excludes: dict[str, tuple[str, ...]] | None = None) -> dict[str, Any]:
    """Read every mirror's ``origin/dev`` (or *repos*'; the others keep their last result) and write the report.
    A mirror that can't be read is ``unknown`` with the reason, never a repo with no targets; a mirror set that can't
    be read raises :class:`MirrorsUnreadable` and writes nothing, so the last report stands."""
    out = _output_dir(output_dir)
    suite_repos(mirrors_path)  # MirrorsUnreadable: refuse, and keep the last report, rather than write none
    paths = mirror_paths(mirrors_path)
    if unknown := sorted(set(repos or ()) - set(paths)):
        raise ValueError(f"no mirror configured for: {', '.join(unknown)}")
    globs = _excludes() if excludes is None else excludes
    prev = ((load_report(out) or {}).get("repos") or {}) if repos else {}
    results: dict[str, dict[str, Any]] = {}
    for name in sorted(paths):
        if repos and name not in repos:
            if name in prev:
                results[name] = prev[name]
            continue
        try:
            results[name] = {"status": "read", **assess(MirrorTree(paths[name]), exclude=globs.get(name, ()),
                                                        top=top)}
        except Unreadable as exc:
            results[name] = {"status": "unknown", "reason": str(exc)[:300], "targets": []}
    report = {"generated_at": datetime.now(UTC).isoformat(),
              "report_only": "suggestions for people: not read by any gate, autonomy, or anything that opens, "
                             "resolves or closes packs (#917)",
              "summary": summarize(results), "repos": results}
    if write:
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1, default=str))
    return report


def summarize(results: dict[str, dict[str, Any]]) -> dict[str, Any]:
    by_kind: dict[str, int] = {}
    for r in results.values():
        for t in r.get("targets") or []:
            by_kind[t["kind"]] = by_kind.get(t["kind"], 0) + 1
    return {"repos": len(results), "targets": sum(by_kind.values()),
            "repos_with_targets": sum(bool(r.get("targets")) for r in results.values()),
            "by_kind": dict(sorted(by_kind.items())),
            "unknown": sorted(n for n, r in results.items() if r.get("status") == "unknown")}


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def render(report: dict[str, Any], repos: Iterable[str] = ()) -> str:
    """The report as text: each repo's targets, the tool and the property to state."""
    want = set(repos)
    lines: list[str] = []
    for name, r in report.get("repos", {}).items():
        if want and name not in want:
            continue
        if r.get("status") == "unknown":
            lines.append(f"{name}: unknown ({r.get('reason', '')[:120]})")
            continue
        lines.append(f"{name}: {len(r['targets'])} target(s) of {r.get('candidates', 0)} candidate(s), "
                     f"{r.get('files_read', 0)} file(s) read")
        for i, t in enumerate(r["targets"], 1):
            lines.append(f"  {i}. {t['path']}:{t['line']} {t['symbol']} [{t['kind']}, score {t['score']}]")
            lines.append("     why: " + "; ".join(s["detail"] for s in t["signals"][:4]))
            lines.append(f"     tool: {t['tool']['how']}")
            lines.append(f"     property: {t['property']}")
            if t.get("spec"):
                lines.append(f"     spec: {t['spec']}" + ("; draw a statechart" if t["statechart"]["helps"] else ""))
    s = report.get("summary") or {}
    lines.append(f"\n{s.get('targets', 0)} target(s) in {s.get('repos_with_targets', 0)} of {s.get('repos', 0)} "
                 "repo(s)" + (f"; unknown: {', '.join(s['unknown'])}" if s.get("unknown") else ""))
    return "\n".join(lines)
