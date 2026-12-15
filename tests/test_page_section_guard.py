"""One page-section helper (#922): ``auditor.page_section.section``, and no local copy of it (#771's rule).

A page built from several sources loads each in a section that falls back to a default when its source raises.
``auditor/ui.py`` and ``auditor/ui_repos.py`` each had their own ``_try(section, fn)`` and ``wiki/findings.py``
inlined it three times, each with its own waiver for the catch-all. This check refuses a new copy, read from the AST:

* a local helper: a function whose ``try`` body is just ``return <one of its parameters>(...)`` under a catch-all
  (``except Exception``, ``BaseException`` or bare) that doesn't re-raise, anywhere in first-party code but the
  helper's home and ``ALLOWED``;
* an inlined section on a page (``auditor/ui*.py``, ``wiki/*.py``): a catch-all that doesn't re-raise and says
  the section is ``unavailable``.

``ALLOWED`` names the functions that look like a helper but aren't a page section, with why; an entry that no longer
matches fails, so the list only shrinks.
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from auditor.page_section import section
from tests import repo_files as tree

REPO = Path(__file__).resolve().parents[1]
HOME = "auditor/page_section.py"
SKIP_DIRS = {"fixtures", ".claude", "reports"}
_BROAD = {"Exception", "BaseException"}

ALLOWED: dict[tuple[str, str], str] = {
    ("auditor/retry.py", "with_retries"): "a retry, not a section: the last error is raised",
    ("auditor/server_tag.py", "_read"): "fail closed at the tag route: an unreadable forge refuses the tag",
}


def _broad(h: ast.ExceptHandler) -> bool:
    if h.type is None:
        return True
    names = h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]
    return any((isinstance(n, ast.Name) and n.id in _BROAD) or (isinstance(n, ast.Attribute) and n.attr in _BROAD)
               for n in names)


def _swallows(h: ast.ExceptHandler) -> bool:
    return _broad(h) and not any(isinstance(n, ast.Raise) for s in h.body for n in ast.walk(s))


def _page(rel: str) -> bool:
    parts = rel.split("/")
    return (parts[0] == "auditor" and len(parts) == 2 and parts[1].startswith("ui")) or parts[0] == "wiki"


def copies(source: str, rel: str) -> list[str]:
    """``<function>`` for each local helper and ``line <n>`` for each inlined page section in *source*."""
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
        for h in ast.walk(mod):
            if (isinstance(h, ast.ExceptHandler) and _swallows(h)
                    and any(isinstance(n, ast.Constant) and isinstance(n.value, str) and "unavailable" in n.value.lower()
                            for s in h.body for n in ast.walk(s))):
                out.append(f"line {h.lineno}")
    return out


def _found() -> dict[tuple[str, str], str]:
    found: dict[tuple[str, str], str] = {}
    for p in tree.repo_files("*.py", root=REPO):
        rel = p.relative_to(REPO).as_posix()
        if rel == HOME or SKIP_DIRS.intersection(rel.split("/")[:-1]):
            continue
        for what in copies(p.read_text(encoding="utf-8"), rel):
            found[(rel, what)] = rel
    return found


def test_no_local_copy_of_the_page_section_helper() -> None:
    new = sorted(f"{rel}: {what}" for (rel, what) in _found() if (rel, what) not in ALLOWED)
    assert not new, ("a local page-section helper or inlined section: call auditor.page_section.section instead "
                     f"(or, if it isn't a page section, add it to ALLOWED with why): {new}")


def test_every_allowed_entry_still_matches() -> None:
    found = _found()
    stale = sorted(f"{rel}: {what}" for (rel, what) in ALLOWED if (rel, what) not in found)
    assert not stale, f"ALLOWED entries that no longer match: remove them: {stale}"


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


def test_the_flagged_forms_are_caught() -> None:
    assert copies(LOCAL_HELPER, "auditor/anything.py") == ["_try"]
    assert copies(INLINED, "wiki/findings.py") == ["line 5"]
    assert copies(INLINED, "auditor/ui_night.py") == ["line 5"]
    assert copies(INLINED.replace("        packs = None\n", "        raise\n"), "wiki/findings.py") == []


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
