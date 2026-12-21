"""Blind-except guard (ai-code-auditor#241): every catch-all ``except`` names why it catches everything.

CI runs ruff ``BLE001`` over the repo (``.github/workflows/lint.yml``). This test is the same rule in
stdlib, so it holds without ruff, plus what ruff doesn't check: a ``noqa`` for it must give a reason.

* An ``except Exception`` or ``except BaseException`` (alone or in a tuple) is blind unless its handler
  re-raises (a bare ``raise``, ``raise exc`` or ``raise ... from exc`` naming the caught exception) or
  logs the traceback (``logger.exception(...)``, or ``logger.error(..., exc_info=<truthy>)`` and the other
  levels). As in ruff, a ``raise`` or log call inside a nested ``try``, function or class doesn't count,
  only a log call that is a statement of its own does, and a "logger" is ``logging`` (or
  ``logging.getLogger(...)``) or a local name whose last part starts with ``log`` or ends with
  ``logger``/``logging``; an imported one other than ``logging`` doesn't count.
* Narrow it to what the code expects, or mark the ``except`` line ``# noqa: BLE001 <why everything>``:
  one bad repo must not stop the nightly pass, a pipeline tail never fails its caller, and so on.
* Every ``# noqa: BLE001`` gives a reason of at least 10 characters, on its line or in comment lines
  just under it (up to 3).

It fires on ``fixtures/blind_except_guard/blind.py``, stays quiet on ``guarded.py``, and finds nothing
in the repo's own code.
"""

from __future__ import annotations

import ast
import io
import re
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

from tests.test_silent_failure_guard import MIN_REASON, REPO, _reasoned_noqa, repo_files

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "blind_except_guard"
_BROAD = {"Exception", "BaseException"}
_LEVELS = {"debug", "info", "warn", "warning", "error", "critical", "log"}
_NOQA_BLE = re.compile(r"#\s*noqa:\s*(?:[A-Z]+[0-9]+[,\s]*)*\bBLE001\b")
REASON_LINES = 3


def _broad(handler: ast.ExceptHandler) -> ast.Name | None:
    """The ``Exception``/``BaseException`` caught, alone or in a tuple. A bare ``except`` is E722's."""
    t = handler.type
    if t is None:
        return None
    elts = t.elts if isinstance(t, ast.Tuple) else [t]
    return next((e for e in elts if isinstance(e, ast.Name) and e.id in _BROAD), None)


def _imported(tree: ast.Module) -> set[str]:
    """Names bound by an import anywhere in the module: ruff resolves those rather than guessing."""
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            out.update(a.asname or a.name for a in node.names)
    return out


def _is_logger(value: ast.expr, imported: set[str]) -> bool:
    """``logging``, ``logging.getLogger(...)``, or a local ``log``/``…logger``-style name or attribute."""
    if isinstance(value, ast.Call):
        f = value.func
        return (isinstance(f, ast.Attribute) and f.attr == "getLogger"
                and isinstance(f.value, ast.Name) and f.value.id == "logging")
    parts: list[str] = []
    while isinstance(value, ast.Attribute):
        parts.append(value.attr)
        value = value.value
    if not isinstance(value, ast.Name):
        return False
    parts.append(value.id)
    if value.id in imported:
        return parts == ["logging"]
    tail = parts[0].lower()
    return tail.startswith("log") or tail.endswith(("logger", "logging"))


def _falsy(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return not value.value
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
        return not value.elts
    return isinstance(value, ast.Dict) and not value.keys


def _logs_traceback(call: ast.Call, imported: set[str]) -> bool:
    f = call.func
    if not isinstance(f, ast.Attribute) or not _is_logger(f.value, imported):
        return False
    if f.attr == "exception":
        return True
    exc_info = next((k.value for k in call.keywords if k.arg == "exc_info"), None)
    return f.attr in _LEVELS and exc_info is not None and not _falsy(exc_info)


def _handled(body: list[ast.stmt], name: str | None, imported: set[str]) -> bool:
    """The handler re-raises what it caught or logs its traceback (nested try/def/class don't count)."""
    for stmt in body:
        if isinstance(stmt, (ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))\
                or type(stmt).__name__ == "TryStar":
            continue
        if isinstance(stmt, ast.Raise):
            if stmt.cause is not None:
                if isinstance(stmt.cause, ast.Name) and stmt.cause.id == name:
                    return True
            elif stmt.exc is None or (isinstance(stmt.exc, ast.Name) and stmt.exc.id == name):
                return True
        elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            if _logs_traceback(stmt.value, imported):
                return True
        for field in ("body", "orelse", "finalbody"):
            if _handled(getattr(stmt, field, None) or [], name, imported):
                return True
        if isinstance(stmt, ast.Match) and any(_handled(c.body, name, imported) for c in stmt.cases):
            return True
    return False


def _reason_below(lines: list[str], lineno: int) -> bool:
    """A reason in the comment lines just under *lineno*, for a marker whose line has no room."""
    text = []
    for line in lines[lineno:lineno + REASON_LINES]:
        stripped = line.strip()
        if not stripped.startswith("#"):
            break
        text.append(stripped.lstrip("#").strip())
    return len(" ".join(text).strip(" —-:")) >= MIN_REASON


def _comments(source: str) -> dict[int, str]:
    """``lineno -> comment`` for every Python comment token in *source*."""
    return {
        tok.start[0]: tok.string
        for tok in tokenize.generate_tokens(io.StringIO(source).readline)
        if tok.type == tokenize.COMMENT
    }


def findings(path: Path) -> list[str]:
    """``file:line`` for each blind except without a ``# noqa: BLE001``, and each such noqa with no reason."""
    return _scan(path.read_text(encoding="utf-8"), path, path.relative_to(REPO))


def _scan(source: str, path: Path, rel: Path) -> list[str]:
    # split on "\n" only: splitlines() also breaks on \f, \v, \x85, \u2028 ..., which ast and tokenize don't
    lines = source.split("\n")
    tree = ast.parse(source, filename=str(path))
    imported = _imported(tree)
    comments = _comments(source)
    out: list[str] = []
    for node in ast.walk(tree):
        # ruff reports (and reads the noqa) on the line of the broad name, as here
        if (isinstance(node, ast.ExceptHandler) and (broad := _broad(node))
                and not _handled(node.body, node.name, imported)
                and not _NOQA_BLE.search(comments.get(broad.lineno, ""))):
            out.append(f"{rel}:{broad.lineno} BLE001 blind except")
    for i, comment in comments.items():
        if _NOQA_BLE.search(comment) and not _reasoned_noqa(comment, "BLE001") and not _reason_below(lines, i):
            out.append(f"{rel}:{i} BLE001 noqa without a reason")
    return out


def test_line_numbers_survive_exotic_line_breaks() -> None:
    src = ("x = '\x0c\u2028'\n"
           "try:\n    pass\nexcept Exception:  # noqa: BLE001\n"
           "    # a long enough reason sits on the line below the marker\n    pass\n")
    assert _scan(src, Path("t.py"), Path("t.py")) == []


def test_fires_on_the_blind_fixture() -> None:
    hits = findings(FIXTURES / "blind.py")
    lines = (FIXTURES / "blind.py").read_text(encoding="utf-8").splitlines()
    expected = sorted(i for i, line in enumerate(lines, 1)
                      if "# expect: BLE001" in line or line.endswith(("# noqa: BLE001", "# noqa: S110, BLE001")))
    assert sorted(int(h.split(":")[1].split()[0]) for h in hits) == expected, hits


def test_silent_on_the_guarded_fixture() -> None:
    assert findings(FIXTURES / "guarded.py") == []


def test_ruff_agrees_on_the_fixtures() -> None:
    """Ruff reports exactly the ``expect`` lines (it accepts a bare marker), when it is installed."""
    ruff = shutil.which("ruff") or shutil.which("ruff", path=str(Path(sys.executable).parent))
    if not ruff:
        pytest.skip("ruff is not installed")
    r = subprocess.run([ruff, "check", "--isolated", "--select", "BLE001", "--output-format", "concise",
                        "blind.py", "guarded.py"], cwd=FIXTURES, capture_output=True, text=True, timeout=60)
    got = sorted(line.split(":")[:2] for line in r.stdout.splitlines() if ": BLE001 " in line)
    lines = (FIXTURES / "blind.py").read_text(encoding="utf-8").splitlines()
    expected = sorted(["blind.py", str(i)] for i, line in enumerate(lines, 1) if "# expect: BLE001" in line)
    assert got == expected, r.stdout


@pytest.mark.parametrize(("line", "ok"), [
    ("except Exception:  # noqa: BLE001", False),
    ("except Exception:  # noqa: BLE001 — ok", False),
    ("except Exception:  # noqa: S110, BLE001", False),
    ("except Exception:  # noqa: BLE001 — one bad repo must not stop the nightly pass", True),
    ("except Exception:  # noqa: BLE001, S110 - best-effort cleanup only", True),
])
def test_a_noqa_needs_a_reason(line: str, ok: bool) -> None:
    assert _reasoned_noqa(line, "BLE001") is ok


def test_ignores_noqa_in_strings_and_docstrings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        '"""Example mentioning # noqa: BLE001"""\n'
        'MARKER = "# noqa: BLE001"\n'
        'def doc():\n'
        '    """Multi-line docstring:\n'
        '    # noqa: BLE001\n'
        '    """\n'
        '    try:\n'
        '        f()\n'
        '    except Exception: x = "# noqa: BLE001"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    assert findings(sample) == ["sample.py:9 BLE001 blind except"]


def test_repo_has_no_unexplained_blind_except() -> None:
    files = repo_files()
    assert len(files) > 100, "the scan found too few files: REPO moved?"
    hits = [h for f in files for h in findings(f)]
    assert hits == [], ("narrow the except to what the code expects, re-raise or log the traceback, "
                        "or add '# noqa: BLE001 <why catching everything is right here>'")
