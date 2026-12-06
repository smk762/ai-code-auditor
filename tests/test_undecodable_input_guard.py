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
from collections import Counter
from pathlib import Path

from tests.test_silent_failure_guard import REPO, repo_files

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "undecodable_input_guard"
BASELINE = FIXTURES / "baseline.txt"
CODE = "UDI001"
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
        here = covered or any(_covers(h) for h in node.handlers)  # type: ignore[attr-defined]
        for stmt in node.body:  # type: ignore[attr-defined]
            _walk(stmt, True, here, out)
        for part in (*node.handlers, *node.orelse, *node.finalbody):  # type: ignore[attr-defined]
            _walk(part, in_try, covered, out)
        return
    if isinstance(node, _SCOPES):
        in_try, covered = False, False
    if isinstance(node, ast.Call) and in_try and not covered and strict_decode(node):
        out.append(node)
    for child in ast.iter_child_nodes(node):
        _walk(child, in_try, covered, out)


def hits(path: Path) -> list[tuple[int, str]]:
    """``(line, stripped source line)`` for each UDI001 hit in *path*."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines()
    out: list[ast.Call] = []
    _walk(ast.parse(source, filename=str(path)), False, False, out)
    return sorted((c.lineno, lines[c.lineno - 1].strip()) for c in out)


def _expected(path: Path) -> list[int]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [i for i, line in enumerate(lines, 1) if f"# expect: {CODE}" in line]


def test_fires_on_the_unguarded_fixture() -> None:
    path = FIXTURES / "unguarded.py"
    got = [line for line, _ in hits(path)]
    assert got == _expected(path) and len(got) >= 8, got


def test_silent_on_the_guarded_fixture() -> None:
    assert hits(FIXTURES / "guarded.py") == []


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
    return Counter(f"{f.relative_to(REPO)}: {text}" for f in files for _, text in hits(f))


def test_no_new_strict_decode_in_a_try_that_misses_it() -> None:
    """The ratchet: every hit is baselined, and every baseline entry still fires (the list only shrinks)."""
    now, base = repo_hits(), _baseline()
    new, gone = now - base, base - now
    assert not new, ("a strict decode inside a try that doesn't catch UnicodeDecodeError: use "
                     "auditor.textio (read_text_lenient / decode_lenient / **LENIENT_TEXT) or catch "
                     f"UnicodeDecodeError/ValueError where the failure should be reported:\n{sorted(new)}")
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
