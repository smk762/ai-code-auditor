"""One page-section helper (#922): ``auditor.page_section.section``, and no local copy of it (#771's rule).

A page built from several sources loads each in a section that falls back to a default when its source raises.
``auditor/ui.py`` and ``auditor/ui_repos.py`` each had their own ``_try(section, fn)`` and ``wiki/findings.py``
inlined it three times, each with its own waiver for the catch-all. This check refuses a new copy, read from the AST:

* a local helper: a function whose ``try`` body is just ``return <one of its parameters>(...)`` under a catch-all
  (``except Exception``, ``BaseException`` or bare) that doesn't re-raise, anywhere in first-party code but the
  helper's home and ``ALLOWED``;
* an inlined section on a page module (``auditor/ui*.py``, ``wiki/*.py``): a catch-all that doesn't re-raise and
  falls back (assigns, or returns a value) while recording the error (a log call, an ``append``/``extend``,
  a ``+=``). A string that only says ``unavailable`` is neither a fallback nor a record.

``ALLOWED`` names each function that holds a look-alike which isn't a page section (a retry, a fail-closed read, one
repo's isolation in a wiki build), with how many and why. A count above it fails, and so does one below it or an
entry that no longer matches, so the list only shrinks.
"""
from __future__ import annotations

import ast
import functools
import logging
from collections import Counter
from pathlib import Path

import pytest

from auditor.page_section import section
from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
HOME = "auditor/page_section.py"
SKIP_DIRS = {"fixtures", ".claude", "reports"}
_BROAD = {"Exception", "BaseException"}

ALLOWED: dict[tuple[str, str], tuple[int, str]] = {
    ("auditor/model_outage.py", "send_safely"): (1, "a retry, not a section: the last error is raised"),
    ("auditor/retry.py", "with_retries"): (1, "a retry, not a section: the last error is raised"),
    ("auditor/server_tag.py", "_read"): (1, "fail closed at the tag route: an unreadable forge refuses the tag"),
    ("auditor/ui_wiki.py", "_missing_reason"): (1, "one repo's mirror scan, isolated so the index lists the rest"),
    ("wiki/batch.py", "_charge"): (1, "a ledger failure keeps the stored reply: spend bookkeeping, not a section"),
    ("wiki/build.py", "build"): (1, "one repo that can't be scanned is skipped; the other repos build"),
    ("wiki/refresh.py", "plan"): (1, "one repo that can't be scanned is skipped from the plan"),
    ("wiki/refresh.py", "refresh"): (2, "the RAG ingest and the publish after the pages are built, best-effort"),
}
_LOG = {"debug", "info", "warning", "warn", "error", "critical", "exception", "log"}


def _broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    names = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return any((isinstance(n, ast.Name) and n.id in _BROAD) or (isinstance(n, ast.Attribute) and n.attr in _BROAD)
               for n in names)


def _swallows(h: ast.ExceptHandler) -> bool:
    # A raise counts only when the handler reaches it on every path: a direct statement in its
    # body. ``if cond: raise`` still swallows when cond is false, and a raise inside a nested
    # function, async function, lambda or class is not this handler's code. Walking the body
    # would treat both as a re-raise.
    return _broad(h) and not any(isinstance(s, ast.Raise) for s in h.body)


def _page(rel: str) -> bool:
    parts = rel.split("/")
    return (parts[0] == "auditor" and len(parts) == 2 and parts[1].startswith("ui")) or parts[0] == "wiki"


def _falls_back_and_records(h: ast.ExceptHandler) -> bool:
    nodes = [n for s in h.body for n in ast.walk(s)]
    default = (any(isinstance(n, (ast.Assign, ast.AnnAssign)) for n in nodes)
               or any(isinstance(s, ast.Return) and s.value is not None for s in h.body))
    records = any(isinstance(n, ast.AugAssign) or (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                                                   and n.func.attr in _LOG | {"append", "extend"}) for n in nodes)
    # "unavailable" in a message is not a substitute: a re-raise or a bare mention records nothing and assigns no default.
    return default and records


def _innermost(mod: ast.Module) -> dict[int, str]:
    """Each handler's line -> the innermost function holding it (``<module>`` at the top)."""
    owner: dict[int, str] = {}

    def visit(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else name
            if isinstance(child, ast.ExceptHandler):
                owner[child.lineno] = name
            visit(child, inner)

    visit(mod, "<module>")
    return owner


def copies(source: str, rel: str) -> list[str]:
    """The function holding each local helper, and each inlined page section, in *source* (one entry each)."""
    out: list[str] = []
    mod = ast.parse(source)
    for fn in ast.walk(mod):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        a = fn.args
        params = {p.arg for p in a.posonlyargs + a.args + a.kwonlyargs}
        for t in ast.walk(fn):
            if not isinstance(t, ast.Try) or len(t.body) != 1 or not any(_swallows(h) for h in t.handlers):
                continue
            ret = t.body[0]
            if (isinstance(ret, ast.Return) and isinstance(ret.value, ast.Call)
                    and isinstance(ret.value.func, ast.Name) and ret.value.func.id in params):
                out.append(fn.name)
                break
    if _page(rel):
        owner = _innermost(mod)
        out += [owner[h.lineno] for h in ast.walk(mod)
                if isinstance(h, ast.ExceptHandler) and _swallows(h) and _falls_back_and_records(h)]
    return out


@functools.cache  # one scan for the tests that read it
def _found() -> Counter[tuple[str, str]]:
    found: Counter[tuple[str, str]] = Counter()
    for p in tree.repo_files("*.py", root=REPO):
        rel = p.relative_to(REPO).as_posix()
        if rel == HOME or SKIP_DIRS.intersection(rel.split("/")[:-1]):
            continue
        found.update((rel, what) for what in copies(p.read_text(encoding="utf-8"), rel))
    return found


def test_no_local_copy_of_the_page_section_helper() -> None:
    new = sorted(f"{rel}: {what} x{n}" for (rel, what), n in _found().items()
                 if n > ALLOWED.get((rel, what), (0, ""))[0])
    assert not new, ("a local page-section helper or inlined section: call auditor.page_section.section instead "
                     f"(or, if it isn't a page section, add it to ALLOWED with why): {new}")


def test_every_allowed_entry_still_matches() -> None:
    found = _found()
    stale = sorted(f"{rel}: {what} x{found[(rel, what)]} (allowed {n})" for (rel, what), (n, _why) in ALLOWED.items()
                   if found[(rel, what)] < n)
    assert not stale, f"ALLOWED entries that match fewer than they allow: lower or remove them: {stale}"


LOCAL_HELPER = '''
def page(out):
    def _try(name, fn, default):
        try:
            return fn()
        except Exception as exc:
            out.append(f"{name}: {exc}")
            return default
    return _try("runs", list, [])
'''

INLINED = '''
def build(lines):
    try:
        packs = load()
    except Exception as exc:
        packs = None
        lines += [f"_Packs unavailable: {type(exc).__name__}._"]
    return packs
'''

CLEAN = '''
from auditor.page_section import section

def build(lines, errors):
    packs = section("packs", load, None, errors, page="wiki")
    try:
        return int(lines[0])
    except ValueError:
        return 0
'''


LOGGED_DEFAULT = '''
def build(errors):
    try:
        return load()
    except Exception as exc:
        logger.warning("packs: %s", exc)
        return []
'''

LOG_ONLY = '''
def build():
    spend = None
    try:
        spend = load()
    except Exception as exc:
        logger.warning("night: spend unavailable: %s", exc)
    return spend
'''


def test_the_flagged_forms_are_caught() -> None:
    assert copies(LOCAL_HELPER, "auditor/anything.py") == ["_try"]
    assert copies(INLINED, "wiki/findings.py") == ["build"]
    assert copies(INLINED, "auditor/ui_night.py") == ["build"]
    assert copies(LOGGED_DEFAULT, "auditor/ui_repos.py") == ["build"]  # no "unavailable": the fallback is enough
    assert copies(LOG_ONLY, "auditor/ui_night.py") == []  # a log that only says "unavailable" assigns no default
    assert copies(INLINED.replace("        packs = None\n", "        raise\n"), "wiki/findings.py") == []


# A raise that is not reached on every path is not a re-raise: the handler still swallows when the
# branch is skipped, and a raise inside a nested def/class never runs as the handler.
SWALLOWING_NESTED_RAISE = '''
def build(lines):
    try:
        packs = load()
    except Exception as exc:
        if exc:
            raise
        def later():
            raise
        async def later_async():
            raise
        class Later:
            def boom(self):
                raise
        packs = None
        lines.append(type(exc).__name__)
    return packs
'''


def test_a_conditional_or_nested_raise_still_swallows() -> None:
    handler = next(n for n in ast.walk(ast.parse(SWALLOWING_NESTED_RAISE)) if isinstance(n, ast.ExceptHandler))
    assert _swallows(handler)
    assert copies(SWALLOWING_NESTED_RAISE, "wiki/findings.py") == ["build"]
    assert copies(SWALLOWING_NESTED_RAISE, "auditor/ui_night.py") == ["build"]


WORD_ONLY = '''
def build():
    try:
        return load()
    except OSError:
        raise RuntimeError("backend unavailable")
'''

SILENT_WORD = '''
def build():
    try:
        return load()
    except Exception:
        "section unavailable"
'''


def test_unavailable_wording_alone_is_not_a_fallback_or_a_record() -> None:
    handler = next(n for n in ast.walk(ast.parse(WORD_ONLY)) if isinstance(n, ast.ExceptHandler))
    assert not _falls_back_and_records(handler)
    assert copies(SILENT_WORD, "wiki/findings.py") == []
    assert copies(WORD_ONLY, "wiki/findings.py") == []


def test_the_clean_form_and_a_non_page_module_pass() -> None:
    assert copies(CLEAN, "wiki/findings.py") == []
    assert copies(INLINED, "auditor/diff_auditor.py") == []  # "unavailable" off a page is not a page section


def test_a_section_falls_back_records_and_logs_its_traceback(caplog: pytest.LogCaptureFixture) -> None:
    def boom() -> int:
        raise KeyError("gone")

    errors: list[str] = []
    seen: list[str] = []
    with caplog.at_level(logging.WARNING, logger="auditor.page_section"):
        got = section("runs", boom, -1, errors, page="summary", on_error=lambda e: seen.append(type(e).__name__))
    assert got == -1
    assert errors == ["runs: KeyError: 'gone'"] and seen == ["KeyError"]
    rec = caplog.records[-1]
    assert rec.getMessage() == "summary: runs unavailable: 'gone'" and rec.exc_info is not None
    assert section("runs", lambda: 3, -1, errors) == 3 and len(errors) == 1
    errors.clear()
    section("x" * 400, boom, None, errors)
    assert len(errors[0]) == 300
