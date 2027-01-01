"""Undecodable-input class guard (``pack-class-undecodable-input``, CWE-172).

The class: bytes that aren't valid UTF-8 (a partial multi-byte write, a Latin-1 file, a stray byte in git
output) make a strict decode raise ``UnicodeDecodeError``. That is a ``ValueError``, not an ``OSError`` or a
``json.JSONDecodeError``, so code that wraps a read in ``try: … except (OSError, json.JSONDecodeError)`` to
skip, rebuild or report a damaged file lets it escape and crashes the caller instead.

The rule (``UDI001``) flags a strict decode inside a ``try`` body when no enclosing ``try`` in the same
function catches the decode error (``UnicodeDecodeError``, ``UnicodeError``, ``ValueError``, ``Exception``,
``BaseException`` or a bare ``except``): the code means to handle a bad read, and this one gets past it.
A strict decode is

* ``<path>.read_text(…)``, ``open(…)`` or ``<path>.open(…)`` in text mode, or ``<bytes>.decode(…)``,
  with no ``errors=``;
* ``subprocess.run`` / ``check_output`` / ``Popen`` decoding its output (``text=True``,
  ``universal_newlines=True`` or ``encoding=``) with no ``errors=``.

Three more rules cover what that one can't see. They run on product code only, not on ``tests/`` (#771):

* ``UDI002``: a file decoded whole, then parsed line by line with ``json.loads`` in a ``try`` inside the loop whose
  handler catches ``ValueError`` or ``json.JSONDecodeError`` and does not re-raise. The loop means to lose one bad
  line, but one bad byte loses every line (caught outside) or crashes the caller.
* ``UDI003``: a ``git`` process decoded strictly while it may print repo content (a subcommand in
  ``_GIT_CONTENT``, or one only known at run time), or a runner that decodes whatever command its caller passes
  (``args`` or ``*args``). A command built in a local name is followed to the list assigned to it.
  ``git rev-parse`` and the like print ASCII and aren't flagged.
* ``UDI004``: ``read_text`` or a text-mode ``open`` with no ``encoding=``: the host's locale picks the decoder.

A call is reported once, under the first rule it breaks. Some reads must stay strict: in a record that grants or
withholds authority, a skipped line could be a revocation. Say so on the line or just above it, with
``# strict-decode: <why>``.

Fix it with the shared helper ``auditor.textio`` (``read_text_lenient``, ``decode_lenient``,
``LENIENT_TEXT`` for subprocess), which replaces bad bytes so one damaged line spoils only itself, or
catch ``UnicodeDecodeError`` (or ``ValueError``) where the failure should be reported.

Hits that predate the guard are listed in ``fixtures/undecodable_input_guard/baseline.txt`` (by file and
source line, so they survive line shifts). The ratchet: no hit outside the baseline, and no baseline entry
that no longer fires (delete it when you fix one). It fires on ``unguarded.py``, stays quiet on
``guarded.py``.
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from tests.test_silent_failure_guard import REPO, repo_files

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "undecodable_input_guard"
BASELINE = FIXTURES / "baseline.txt"
CODE = "UDI001"
MIN_REASON = 10
_COVERS = {"UnicodeDecodeError", "UnicodeError", "ValueError", "Exception", "BaseException"}
_SUBPROCESS = {"run", "check_output", "Popen"}
_NOT_TEXT_OPEN = {"os", "tarfile", "zipfile", "gzip", "bz2", "lzma", "webbrowser", "Image"}  # <module>.open
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _true(value: ast.expr | None) -> bool:
    return isinstance(value, ast.Constant) and value.value is True


def _text_read_mode(mode: ast.expr | None) -> bool:
    """A mode that reads text: none, or a constant without ``b`` that reads (``r`` or ``+``). Writing only
    encodes, and a computed mode might be binary: neither is flagged."""
    if mode is None:
        return True
    return (isinstance(mode, ast.Constant) and isinstance(mode.value, str) and "b" not in mode.value
            and ("r" in mode.value or "+" in mode.value))


def strict_decode(call: ast.Call) -> bool:
    """Whether *call* decodes bytes strictly (raises on a bad byte)."""
    if _kw(call, "errors") is not None:
        return False
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if name == "read_text" and isinstance(f, ast.Attribute):
        return len(call.args) < 2  # read_text(encoding, errors)
    if name == "decode" and isinstance(f, ast.Attribute):
        return len(call.args) < 2  # decode(encoding, errors)
    if name == "open":
        if isinstance(f, ast.Name) or (isinstance(f.value, ast.Name) and f.value.id == "io"):
            # open(file, mode, buffering, encoding, errors)
            mode = call.args[1] if len(call.args) > 1 else _kw(call, "mode")
            return len(call.args) < 5 and _text_read_mode(mode)
        if not (isinstance(f.value, ast.Name) and f.value.id in _NOT_TEXT_OPEN):
            mode = call.args[0] if call.args else _kw(call, "mode")  # Path.open(mode, buffering, encoding, errors)
            return len(call.args) < 4 and _text_read_mode(mode)
        return False
    if name in _SUBPROCESS:
        return (_true(_kw(call, "text")) or _true(_kw(call, "universal_newlines"))
                or _kw(call, "encoding") is not None)
    return False


def _covers(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    elts = t.elts if isinstance(t, ast.Tuple) else [t]
    return any((isinstance(e, ast.Name) and e.id in _COVERS) or (isinstance(e, ast.Attribute) and e.attr in _COVERS)
               for e in elts)


def _walk(node: ast.AST, in_try: bool, covered: bool, out: list[ast.Call]) -> None:
    """Collect strict decodes in a try body that no enclosing try (in this scope) covers."""
    if isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
        here = covered or any(_covers(h) for h in node.handlers)
        for stmt in node.body:
            _walk(stmt, True, here, out)
        for part in (*node.handlers, *node.orelse, *node.finalbody):
            _walk(part, in_try, covered, out)
        return
    if isinstance(node, _SCOPES):
        in_try, covered = False, False
    if isinstance(node, ast.Call) and in_try and not covered and strict_decode(node):
        out.append(node)
    for child in ast.iter_child_nodes(node):
        _walk(child, in_try, covered, out)


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_GIT_CONTENT = {"apply", "blame", "branch", "cat-file", "diff", "diff-tree", "for-each-ref", "grep", "log", "ls-files",
                "ls-tree", "shortlog", "show", "status", "tag"}
_GIT_VALUE_OPTIONS = {"-C", "-c", "--git-dir", "--work-tree"}


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """The nodes of *scope* itself, not those of a function or class defined in it."""
    for child in ast.iter_child_nodes(scope):
        yield child
        if not isinstance(child, _SCOPES):
            yield from _own(child)


def _binding(n: ast.AST) -> tuple[str, ast.expr] | None:
    """``(name, value)`` when *n* assigns a value to one plain name, annotated or not."""
    if isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name):
        return n.targets[0].id, n.value
    if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.value is not None:
        return n.target.id, n.value
    return None


def _json_loads(node: ast.AST) -> bool:
    """``json.loads(...)`` exactly: not ``pickle.loads``, ``yaml.loads``, or a bare ``loads``."""
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "loads"
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "json")


def _reraises(node: ast.AST) -> bool:
    """A ``raise`` that leaves *node*. One inside a nested function or class does not."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _SCOPES):
            continue
        if isinstance(child, ast.Raise) or _reraises(child):
            return True
    return False


def _swallows_json_error(handler: ast.ExceptHandler) -> bool:
    """Catches ``ValueError`` or ``json.JSONDecodeError`` and does not re-raise."""
    t = handler.type
    if t is None:
        return False
    elts = t.elts if isinstance(t, ast.Tuple) else [t]
    catches = any((isinstance(e, ast.Name) and e.id in {"ValueError", "JSONDecodeError"})
                  or (isinstance(e, ast.Attribute) and e.attr == "JSONDecodeError"
                      and isinstance(e.value, ast.Name) and e.value.id == "json")
                  for e in elts)
    return catches and not _reraises(handler)


def _parses_lines_in_a_try(stmts: list[ast.stmt]) -> bool:
    """The block means to lose one bad JSON line: ``json.loads`` in a ``try`` that swallows the decode error."""
    tries = [t for stmt in stmts for t in _own(stmt) if isinstance(t, ast.Try)] + [
        stmt for stmt in stmts if isinstance(stmt, ast.Try)
    ]
    return any(any(_swallows_json_error(h) for h in t.handlers)
               and any(_json_loads(c) for stmt in t.body for c in ast.walk(stmt))
               for t in tries)


def _whole_doc_parse(node: ast.AST) -> bool:
    """A call that parses a whole document at once (not line-by-line JSONL), so its output is already structured."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    return (isinstance(node.func.value, ast.Name)
            and ((node.func.value.id == "json" and node.func.attr in ("loads", "load"))
                 or (node.func.value.id in ("yaml", "yamlio", "tomllib") and node.func.attr in ("safe_load", "loads", "load"))))


def _line_strict_in(node: ast.AST) -> list[ast.Call]:
    """Strict decodes in *node* that yield unparsed text/lines (stopping at whole-document parsers like ``json.loads``)."""
    out: list[ast.Call] = []

    def _visit(cur: ast.AST) -> None:
        if _whole_doc_parse(cur):
            return
        if isinstance(cur, ast.Call) and strict_decode(cur):
            out.append(cur)
        for child in ast.iter_child_nodes(cur):
            if not isinstance(child, _SCOPES):
                _visit(child)

    _visit(node)
    return out


def _line_names_in(node: ast.AST) -> list[str]:
    """Referenced ``ast.Name`` ids in *node* outside whole-document parsers."""
    out: list[str] = []

    def _visit(cur: ast.AST) -> None:
        if _whole_doc_parse(cur):
            return
        if isinstance(cur, ast.Name):
            out.append(cur.id)
        for child in ast.iter_child_nodes(cur):
            if not isinstance(child, _SCOPES):
                _visit(child)

    _visit(node)
    return out


def _target_names(target: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}


def _calls_helper(nodes: list[ast.AST], helpers: set[str], targets: set[str]) -> bool:
    if not helpers or not targets:
        return False
    for root in nodes:
        for n in [root, *_own(root)]:
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in helpers
                    and any(isinstance(x, ast.Name) and x.id in targets
                            for a in (*n.args, *(k.value for k in n.keywords))
                            for x in ast.walk(a))):
                return True
    return False


def _map_over_tolerant_helper(expr: ast.expr, helpers: set[str]) -> ast.expr | None:
    """When *expr* is ``map(helper, iterable)`` with *helper* in *helpers*, return ``iterable``."""
    if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "map"
            and len(expr.args) == 2 and isinstance(expr.args[0], ast.Name) and expr.args[0].id in helpers):
        return expr.args[1]
    return None


def _whole_file_jsonl(scope: ast.AST, outer_helpers: set[str] | None = None) -> list[ast.Call]:
    """UDI002 in one scope: the decodes a tolerant per-line loop/comprehension/map iterates, directly or via a name."""
    named: dict[str, list[ast.Call]] = {}
    nodes = list(_own(scope))
    helpers = set(outer_helpers or ())
    for n in nodes:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _parses_lines_in_a_try(n.body):
            helpers.add(n.name)
    for n in nodes:
        if (bound := _binding(n)) is not None:
            name, value = bound
            via = [c for x in _line_names_in(value) for c in named.get(x, [])]
            named[name] = _line_strict_in(value) + via  # text = read_text(); lines = text.splitlines(); last binding wins
        elif isinstance(n, (ast.With, ast.AsyncWith)):
            for item in n.items:
                if isinstance(item.optional_vars, ast.Name):
                    named[item.optional_vars.id] = _line_strict_in(item.context_expr)

    def _from_iter(it: ast.expr) -> list[ast.Call]:
        return _line_strict_in(it) + [c for x in _line_names_in(it) for c in named.get(x, [])]

    out: list[ast.Call] = []
    seen_maps: set[int] = set()
    for n in nodes:
        if isinstance(n, (ast.For, ast.AsyncFor)):
            mapped = _map_over_tolerant_helper(n.iter, helpers)
            if mapped is not None:
                seen_maps.add(id(n.iter))
                out += _from_iter(mapped)
            elif _parses_lines_in_a_try(n.body) or _calls_helper(list(n.body), helpers, _target_names(n.target)):
                out += _from_iter(n.iter)
        elif isinstance(n, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            body_exprs = [n.key, n.value] if isinstance(n, ast.DictComp) else [n.elt]
            for gen in n.generators:
                mapped = _map_over_tolerant_helper(gen.iter, helpers)
                if mapped is not None:
                    seen_maps.add(id(gen.iter))
                    out += _from_iter(mapped)
                elif _calls_helper([*body_exprs, *gen.ifs], helpers, _target_names(gen.target)):
                    out += _from_iter(gen.iter)
        elif isinstance(n, ast.Call) and id(n) not in seen_maps:
            mapped = _map_over_tolerant_helper(n, helpers)
            if mapped is not None:
                out += _from_iter(mapped)
    return out


def _git_subcommand(args: list[ast.expr]) -> str | None:
    """The subcommand of a ``["git", …]`` command, or None when only the run knows it."""
    i = 1
    while i < len(args):
        a = args[i]
        if not (isinstance(a, ast.Constant) and isinstance(a.value, str)):
            # an f-string option ("--git-dir={x}") isn't the subcommand; anything else computed may be
            if isinstance(a, ast.JoinedStr) and a.values and isinstance(a.values[0], ast.Constant) \
                    and str(a.values[0].value).startswith("-"):
                i += 1
                continue
            return None
        if a.value in _GIT_VALUE_OPTIONS:
            i += 2
        elif a.value.startswith("-"):
            i += 1
        else:
            return a.value
    return None


def _is_content_subprocess(c: ast.AST, params: set[str], lists: dict[str, list[ast.List]]) -> bool:
    if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr in _SUBPROCESS):
        return False
    cmd = c.args[0] if c.args else _kw(c, "args")
    if cmd is None:
        return False
    return (isinstance(cmd, ast.Name) and cmd.id in params) or any(_prints_content(e) for e in _commands(cmd, lists))


def _raw_content_subprocess(c: ast.AST, params: set[str], lists: dict[str, list[ast.List]]) -> bool:
    """A binary content subprocess call (returns raw bytes, not decoded text)."""
    return (isinstance(c, ast.Call) and _is_content_subprocess(c, params, lists)
            and not strict_decode(c) and _kw(c, "errors") is None)


def _is_raw_proc_bytes(expr: ast.AST, raw_procs: set[str], raw_bytes: set[str],
                       params: set[str], lists: dict[str, list[ast.List]]) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in raw_bytes
    if isinstance(expr, ast.Call):
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "check_output":
            return _raw_content_subprocess(expr, params, lists)
        if isinstance(expr.func, ast.Attribute) and expr.func.attr == "communicate":
            base = expr.func.value
            return (isinstance(base, ast.Name) and base.id in raw_procs) or _raw_content_subprocess(base, params, lists)
        return False
    if isinstance(expr, ast.Attribute) and expr.attr in ("stdout", "stderr"):
        base = expr.value
        return (isinstance(base, ast.Name) and base.id in raw_procs) or _raw_content_subprocess(base, params, lists)
    if isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Call):
        return _is_raw_proc_bytes(expr.value, raw_procs, raw_bytes, params, lists)
    return False


def _covered_decodes(scope: ast.AST) -> set[int]:
    """``id(call)`` for decodes inside a ``try`` in *scope* whose handler catches ``UnicodeDecodeError``."""
    covered_ids: set[int] = set()

    def _visit(node: ast.AST, is_cov: bool) -> None:
        if isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            here = is_cov or any(_covers(h) for h in node.handlers)
            for stmt in node.body:
                _visit(stmt, here)
            for part in (*node.handlers, *node.orelse, *node.finalbody):
                _visit(part, is_cov)
            return
        if isinstance(node, _SCOPES) and node is not scope:
            return
        if is_cov and isinstance(node, ast.Call):
            covered_ids.add(id(node))
        for child in ast.iter_child_nodes(node):
            _visit(child, is_cov)

    _visit(scope, False)
    return covered_ids


def _strict_process_output(scope: ast.AST) -> list[ast.Call]:
    """UDI003 in one scope: strict text-mode git/param subprocess calls, or raw bytes from one strictly decoded."""
    params: set[str] = set()
    if isinstance(scope, _FUNCTIONS):
        params = {a.arg for a in (*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs)}
        if scope.args.vararg:
            params.add(scope.args.vararg.arg)
    nodes = list(_own(scope))
    lists: dict[str, list[ast.List]] = {}
    for n in nodes:
        if (bound := _binding(n)) is not None and isinstance(bound[1], ast.List):
            lists.setdefault(bound[0], []).append(bound[1])
    raw_procs: set[str] = set()
    raw_bytes: set[str] = set()
    for n in nodes:
        if (bound := _binding(n)) is not None:
            name, value = bound
            if _raw_content_subprocess(value, params, lists) and isinstance(value, ast.Call) \
                    and isinstance(value.func, ast.Attribute) and value.func.attr in ("run", "Popen"):
                raw_procs.add(name)
                raw_bytes.discard(name)
            elif _is_raw_proc_bytes(value, raw_procs, raw_bytes, params, lists):
                raw_bytes.add(name)
                raw_procs.discard(name)
            else:
                raw_procs.discard(name)
                raw_bytes.discard(name)
        elif isinstance(n, ast.Assign) and len(n.targets) == 1 and isinstance(n.targets[0], ast.Tuple):
            is_tainted = _is_raw_proc_bytes(n.value, raw_procs, raw_bytes, params, lists)
            for elt in n.targets[0].elts:
                if isinstance(elt, ast.Name):
                    raw_procs.discard(elt.id)
                    if is_tainted:
                        raw_bytes.add(elt.id)
                    else:
                        raw_bytes.discard(elt.id)
    covered = _covered_decodes(scope)
    out = []
    for c in nodes:
        if not isinstance(c, ast.Call) or not strict_decode(c):
            continue
        if _is_content_subprocess(c, params, lists):
            out.append(c)
        elif (id(c) not in covered and isinstance(c.func, ast.Attribute) and c.func.attr == "decode"
              and _is_raw_proc_bytes(c.func.value, raw_procs, raw_bytes, params, lists)):
            out.append(c)
    return out


def _commands(cmd: ast.expr, lists: dict[str, list[ast.List]]) -> list[list[ast.expr]]:
    """The argument lists *cmd* can be: a list literal, a local name bound to one, or ``[*name, …]``."""
    if isinstance(cmd, ast.Name):
        return [v.elts for v in lists.get(cmd.id, [])]
    if not isinstance(cmd, ast.List):
        return []
    if cmd.elts and isinstance(cmd.elts[0], ast.Starred) and isinstance(cmd.elts[0].value, ast.Name):
        return [[*v.elts, *cmd.elts[1:]] for v in lists.get(cmd.elts[0].value.id, [])]
    return [cmd.elts]


def _prints_content(args: list[ast.expr]) -> bool:
    if not (args and isinstance(args[0], ast.Constant) and args[0].value == "git"):
        return False
    sub = _git_subcommand(args)
    return sub is None or sub in _GIT_CONTENT


def _locale_decode(c: ast.Call) -> bool:
    """UDI004: ``read_text()`` or a text-mode ``open`` that names no encoding."""
    name = c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", "")
    if name not in {"read_text", "open"} or _kw(c, "encoding") is not None or not strict_decode(c):
        return False
    # where encoding sits positionally: read_text(encoding), Path.open(mode, buffering, encoding), open(f, m, b, enc)
    builtin = isinstance(c.func, ast.Name) or (isinstance(c.func.value, ast.Name) and c.func.value.id == "io")
    return len(c.args) <= (0 if name == "read_text" else 3 if builtin else 2)


def _waived(lines: list[str], lineno: int) -> bool:
    """``# strict-decode: <why>`` in a comment (not a string) on the line, or in the comment block right above it."""
    comments = {t.start[0]: t for t in tokenize.generate_tokens(io.StringIO("\n".join(lines) + "\n").readline)
                if t.type == tokenize.COMMENT}
    texts = [comments[lineno].string] if lineno in comments else []
    i = lineno - 1
    while i in comments and not comments[i].line[:comments[i].start[1]].strip():
        texts.append(comments[i].string)
        i -= 1
    return any((m := re.search(r"# strict-decode:(.*)", t)) and len(m.group(1).strip()) >= MIN_REASON for t in texts)


def hits(path: Path, *, product: bool = True) -> list[tuple[int, str, str]]:
    """``(line, code, stripped source line)`` for each hit in *path*, one per call. Only UDI001 runs on a file that
    isn't *product* code."""
    source = path.read_text(encoding="utf-8")
    lines = source.split("\n")  # as ast and tokenize count them: a string can hold a raw U+2028
    tree = ast.parse(source, filename=str(path))
    escaping: list[ast.Call] = []
    _walk(tree, False, False, escaping)
    found = [(CODE, c) for c in escaping]
    if product:
        module_helpers = {
            n.name
            for n in _own(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and _parses_lines_in_a_try(n.body)
        }
        scopes = [tree, *(n for n in ast.walk(tree) if isinstance(n, _SCOPES))]
        found += [("UDI002", c) for s in scopes for c in _whole_file_jsonl(s, module_helpers)]
        found += [("UDI003", c) for s in scopes for c in _strict_process_output(s)]
        found += [("UDI004", c) for c in ast.walk(tree) if isinstance(c, ast.Call) and _locale_decode(c)]
    first: dict[int, tuple[str, ast.Call]] = {}
    for code, c in found:
        first.setdefault(id(c), (code, c))
    return sorted((c.lineno, code, lines[c.lineno - 1].strip()) for code, c in first.values()
                  if not _waived(lines, c.lineno))


def _expected(path: Path) -> list[tuple[int, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(i, m.group(1)) for i, line in enumerate(lines, 1) if (m := re.search(r"# expect: (UDI\d+)", line))]


def test_fires_on_the_unguarded_fixture() -> None:
    path = FIXTURES / "unguarded.py"
    got = [(line, code) for line, code, _ in hits(path)]
    assert got == _expected(path), got
    assert Counter(code for _, code in got) == {"UDI001": 8, "UDI002": 6, "UDI003": 10, "UDI004": 3}


def test_silent_on_the_guarded_fixture() -> None:
    assert hits(FIXTURES / "guarded.py") == []


def test_a_line_loop_is_udi002_only_when_json_loads_is_swallowed(tmp_path: Path) -> None:
    """A whole-file decode is UDI002 only when the loop skips one bad JSON line. ``pickle.loads``, a handler for
    another error, or a handler that re-raises is not that loop, so the strict read it iterates must not be flagged."""
    src = tmp_path / "rows.py"
    src.write_text(
        "import json\n"
        "import pickle\n"
        "\n"
        "def pickle_rows(path):\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():\n"
        "        try:\n"
        "            pickle.loads(line)\n"
        "        except ValueError:\n"
        "            continue\n"
        "\n"
        "def wrong_error(path):\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():\n"
        "        try:\n"
        "            json.loads(line)\n"
        "        except OSError:\n"
        "            continue\n"
        "\n"
        "def reraises(path):\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():\n"
        "        try:\n"
        "            json.loads(line)\n"
        "        except json.JSONDecodeError:\n"
        "            raise\n"
        "\n"
        "def raises_other(path):\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():\n"
        "        try:\n"
        "            json.loads(line)\n"
        "        except ValueError:\n"
        "            raise RuntimeError('bad line')\n"
        "\n"
        "def skips(path):\n"
        "    out = []\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():  # expect: UDI002\n"
        "        try:\n"
        "            out.append(json.loads(line))\n"
        "        except (OSError, json.JSONDecodeError):\n"
        "            continue\n"
        "    return out\n"
        "\n"
        "def skips_value_error(path):\n"
        "    for line in path.read_text(encoding='utf-8').splitlines():  # expect: UDI002\n"
        "        try:\n"
        "            json.loads(line)\n"
        "        except ValueError:\n"
        "            continue\n",
        encoding="utf-8",
    )
    assert [(line, code) for line, code, _ in hits(src)] == _expected(src)


def test_a_rebound_name_drops_the_strict_decode_it_no_longer_holds(tmp_path: Path) -> None:
    """The last binding decides what a name holds. A name first bound to a strict whole-file decode and then
    rebound to a value that isn't one must not keep that taint, or the loop over it is a false UDI002."""
    src = tmp_path / "rebound.py"
    src.write_text(
        "import json\n"
        "\n"
        "def rebound(path):\n"
        "    text = path.read_text(encoding='utf-8')\n"
        "    text = safe_source()\n"
        "    for line in text.splitlines():\n"
        "        try:\n"
        "            json.loads(line)\n"
        "        except ValueError:\n"
        "            continue\n",
        encoding="utf-8",
    )
    assert [(line, code) for line, code, _ in hits(src)] == []


def test_only_the_first_rule_runs_on_test_code() -> None:
    assert {code for _, code, _ in hits(FIXTURES / "unguarded.py", product=False)} == {CODE}


def test_a_waiver_needs_a_reason() -> None:
    call = "x = p.read_text()"
    assert _waived([f"{call}  # strict-decode: a dropped line could be a revocation"], 1)
    assert _waived(["# strict-decode: a dropped line", "# could be a revocation", call], 3)
    assert not _waived([f"{call}  # strict-decode: ok"], 1)
    assert not _waived(["# strict-decode: a dropped line could be a revocation", "y = 1", call], 3)
    assert not _waived([f"{call} or '# strict-decode: a string, not a comment'"], 1)


def test_source_the_scan_must_not_trip_on(tmp_path: Path) -> None:
    """A raw U+2028 in a string isn't a line end, and an empty f-string in a command has no first part."""
    src = tmp_path / "odd.py"
    src.write_text('import subprocess\nSEP = "a\u2028b"\nsubprocess.run(["git", f"", "log"], text=True)\n', encoding="utf-8")
    assert [(line, code) for line, code, _ in hits(src)] == [(3, "UDI003")]


def test_keyword_args_subprocess_calls_are_flagged(tmp_path: Path) -> None:
    src = tmp_path / "kw_subprocess.py"
    src.write_text(
        "import subprocess\n"
        "\n"
        "def run_git(cmd):\n"
        "    subprocess.run(args=cmd, text=True)\n"
        "    local = [\"git\", \"status\"]\n"
        "    subprocess.run(args=local, text=True)\n",
        encoding="utf-8",
    )
    assert [(line, code) for line, code, _ in hits(src)] == [
        (4, "UDI003"),
        (6, "UDI003"),
    ]


def test_literal_keyword_args_subprocess_calls_are_flagged(tmp_path: Path) -> None:
    src = tmp_path / "literal_kw_subprocess.py"
    src.write_text(
        "import subprocess\n"
        "subprocess.Popen(args=[\"git\", \"log\"], text=True)\n"
        "subprocess.check_output(args=[\"git\", \"diff\"], text=True)\n",
        encoding="utf-8",
    )
    assert [(line, code) for line, code, _ in hits(src)] == [
        (2, "UDI003"),
        (3, "UDI003"),
    ]


def test_rev_parse_literal_keyword_args_are_exempt(tmp_path: Path) -> None:
    src = tmp_path / "rev_parse.py"
    src.write_text(
        "import subprocess\n"
        "subprocess.run(args=[\"git\", \"rev-parse\", \"HEAD\"], text=True)\n",
        encoding="utf-8",
    )
    assert hits(src) == []


def test_the_helper_replaces_instead_of_raising(tmp_path: Path) -> None:
    from auditor.textio import LENIENT_TEXT, decode_lenient, read_text_lenient

    bad = tmp_path / "history.jsonl"
    bad.write_bytes(b'{"a": 1}\n\xff\xfe{"b": 2\n\xef\xbb\xbf')
    text = read_text_lenient(bad)
    assert text.splitlines()[0] == '{"a": 1}' and "�" in text
    assert read_text_lenient(tmp_path / "missing", default="") == ""
    (tmp_path / "bom.json").write_bytes(b'\xef\xbb\xbf{"x": 1}')
    assert read_text_lenient(tmp_path / "bom.json") == '{"x": 1}'  # a leading BOM is dropped
    assert decode_lenient(b"caf\xe9") == "caf�"
    assert LENIENT_TEXT == {"encoding": "utf-8", "errors": "replace"}


def _baseline() -> Counter[str]:
    rows = [r for r in BASELINE.read_text(encoding="utf-8").splitlines() if r.strip() and not r.startswith("#")]
    return Counter(rows)


def repo_hits() -> Counter[str]:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    out: Counter[str] = Counter()
    for f in files:
        rel = f.relative_to(REPO)
        for _, code, text in hits(f, product=rel.parts[0] != "tests"):
            out[f"{rel}: {text}" if code == CODE else f"{code} {rel}: {text}"] += 1
    return out


def test_no_new_strict_decode_in_a_try_that_misses_it() -> None:
    """The ratchet: every hit is baselined, and every baseline entry still fires (the list only shrinks)."""
    now, base = repo_hits(), _baseline()
    new, gone = now - base, base - now
    assert not new, ("a strict decode one bad byte can break (rules in this file's docstring): use "
                     "auditor.textio (read_text_lenient / decode_lenient / **LENIENT_TEXT), catch "
                     "UnicodeDecodeError/ValueError where the failure should be reported, name the encoding, or "
                     f"say why it must stay strict with '# strict-decode: <why>':\n{sorted(new)}")
    assert not gone, f"fixed hits: delete them from {BASELINE.relative_to(REPO)}:\n{sorted(gone)}"


# ── the migrated call sites: one bad byte is skipped, replaced or reported, never an escaped decode error ──

_TORN = b'{"ok": 1}\n{"bad": "\xff\xfe"}\n{"ok": 2}\n\xe2\x82'  # a stray byte, then an append cut mid-character


def test_history_readers_skip_only_the_damaged_line(tmp_path: Path) -> None:
    from auditor import guard_hook, pack_savings, work

    (tmp_path / guard_hook.HISTORY_NAME).write_bytes(_TORN)
    assert [r.get("ok") for r in guard_hook.load_history(tmp_path)] == [1, None, 2]
    work_file = tmp_path / "work.jsonl"
    work_file.write_bytes(b'{"date": "2026-12-01", "repo": "a"}\n\xff\n{"date": "2026-12-02", "repo": "b"}\n\xe2\x82')
    assert [r["repo"] for r in work._read_history(work_file)] == ["a", "b"]
    pack_savings.history_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    pack_savings.history_path(tmp_path).write_bytes(_TORN)
    assert [r.get("ok") for r in pack_savings.load_history(tmp_path)] == [1, None, 2]


def test_a_transcript_ending_mid_character_keeps_its_intact_lines(tmp_path: Path) -> None:
    from auditor.stranded import session_inputs

    t = tmp_path / "session.jsonl"
    t.write_bytes(b'{"message": {"content": [{"type": "tool_use", "input": {"command": "git status"}}]}}\n'
                  b'{"type": "tool_use", "x": "\xe2\x82')
    assert session_inputs(str(t)) == ["git status"]


def test_undecodable_state_files_take_their_documented_fallback(tmp_path: Path) -> None:
    import pytest

    from auditor import agent_pack, profile
    from conductor import rotation

    rec = rotation.state_path(tmp_path)
    rec.parent.mkdir(parents=True)
    rec.write_bytes(b'{"repo": "\xff"}')
    assert rotation.load(tmp_path) == {}

    bad = tmp_path / "profile.yaml"
    bad.write_bytes(b"name: caf\xe9\n")
    with pytest.raises(profile.ProfileError, match="profile.yaml"):
        profile._yaml(bad)

    pack = agent_pack.pack_file_path(tmp_path, "pack-x")
    pack.parent.mkdir(parents=True, exist_ok=True)
    pack.write_bytes(b"id: pack-x\ntitle: caf\xe9\n")
    assert agent_pack.load_pack(tmp_path, "pack-x") is None


def test_pinned_ref_scan_survives_a_non_utf8_file_name(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    if sys.platform != "linux":
        import pytest
        pytest.skip("needs a filesystem that takes arbitrary bytes in names")
    sys.path.insert(0, str(REPO / "scripts"))
    import check_pinned_refs

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / os.fsdecode(b"caf\xe9.yml")).write_text("x: 1\n", encoding="utf-8")
    assert [p.name for p in check_pinned_refs._files(tmp_path)] == [os.fsdecode(b"caf\xe9.yml")]


def test_settings_file_with_a_bad_byte_is_skipped_not_rewritten(tmp_path: Path) -> None:
    from auditor import pack_awareness

    (tmp_path / ".git" / "info").mkdir(parents=True)
    settings = tmp_path / pack_awareness.CLAUDE_SETTINGS_RELPATH
    settings.parent.mkdir(parents=True)
    raw = b'{"hooks": {}, "note": "caf\xe9"}\n'
    settings.write_bytes(raw)
    out = pack_awareness._install_guard_hook(tmp_path, python=None, dry_run=False)
    assert any("skipped" in line for line in out), out
    assert settings.read_bytes() == raw


def test_record_readers_skip_only_the_damaged_line(tmp_path: Path) -> None:
    from auditor import action_record, agent_usage, judge_eval, pack_feedback, server_merge

    loop = tmp_path / "pack_loop"
    loop.mkdir()
    for name in ("2026-12-01.jsonl", "ci-2026-12-01.jsonl"):
        (loop / name).write_bytes(_TORN)
    (tmp_path / server_merge.LOG_NAME).write_bytes(_TORN)
    for rows in (agent_usage.load_loop_runs(tmp_path), action_record.load_ci_runs(tmp_path),
                 server_merge.read_log(tmp_path)):
        assert [r.get("ok") for r in rows] == [1, None, 2]

    pack_feedback.record(tmp_path, "pack-x", category="false_positive",
                         message="every caller already checks this path before it calls, so the input can never get here")
    (log,) = (tmp_path / pack_feedback.DIR_NAME).glob("*.jsonl")
    log.write_bytes(log.read_bytes() + b"\xe2\x82")  # the next append, cut mid-character
    assert [r["category"] for r in pack_feedback.for_pack(tmp_path, "pack-x")] == ["false_positive"]
    assert judge_eval.known_false(tmp_path, {})[1] == {"pack missing": 1}  # the row was read


def test_a_damaged_authority_record_is_never_read_in_part(tmp_path: Path) -> None:
    """The bad byte sits in the row that takes authority away: skipping it would leave the grant, or lift the
    suspension (``auditor/authority_log.py``; the validated-run record's read is waived with ``# strict-decode:``)."""
    from datetime import UTC, datetime, timedelta

    from auditor import merge_grants, merge_trust, suspension

    merge_grants.add(agent="*", repos=["r"], reason="a grant this test then revokes", by="a person",
                     expires=datetime.now(UTC) + timedelta(days=1), output_dir=tmp_path)
    assert len(merge_grants.live(tmp_path)) == 1
    with (tmp_path / merge_grants.LOG_NAME).open("ab") as fh:
        fh.write(b'{"action": "revoke\xff"}\n')
    assert merge_grants.live(tmp_path) == []
    (tmp_path / merge_trust.RECORD_NAME).write_bytes(b'{"repo": "r", "fingerprint": "f", "context_fingerprint": "c"}\n\xff\n')
    assert merge_trust.matching(tmp_path, "r", "f", "c") == []
    (tmp_path / suspension.LOG_NAME).write_bytes(b'{"action": "suspend\xff", "id": "s"}\n')
    assert [s["id"] for s in suspension.active(tmp_path)] == [suspension.UNREADABLE]


def test_a_message_holding_a_unicode_line_separator_is_one_row(tmp_path: Path) -> None:
    """``json.dumps(ensure_ascii=False)`` writes U+2028 raw, and ``str.splitlines`` would cut the row there."""
    from auditor import judge_eval, pack_feedback

    pack_feedback.record(tmp_path, "pack-x", category="false_positive",
                         message="every caller already checks this path\u2028so the input can never get here\x85at all")
    assert [r["category"] for r in pack_feedback.for_pack(tmp_path, "pack-x")] == ["false_positive"]
    assert judge_eval.known_false(tmp_path, {})[1] == {"pack missing": 1}


def test_merge_credit_reads_a_subject_holding_a_line_separator(tmp_path: Path) -> None:
    import subprocess

    from auditor.merge_credit import prs_in_range

    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-F", "-"], check=True, input="a\u2028b (#7)\n".encode())
    sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True).stdout.decode().strip()
    assert prs_in_range(tmp_path, "", sha) == ([7], {sha: 7})


def test_merge_credit_reads_a_commit_subject_that_is_not_utf8(tmp_path: Path) -> None:
    import subprocess

    from auditor.merge_credit import prs_in_range

    def git(*args: str, **kw) -> bytes:
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               *args], check=True, capture_output=True, **kw).stdout

    git("init", "-q")
    # an encoding git can't convert from, so `git log` prints the raw byte
    git("-c", "i18n.commitEncoding=x-unknown", "commit", "-q", "--allow-empty", "-F", "-", input=b"caf\xe9 (#7)\n")
    sha = git("rev-parse", "HEAD").decode().strip()
    assert prs_in_range(tmp_path, "", sha) == ([7], {sha: 7})
