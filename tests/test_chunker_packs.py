"""Regression tests for auditor/chunker.py Python unit extraction."""
from __future__ import annotations

import ast

import pytest

from auditor import chunker


def _units(tmp_path, src: str, name: str = "m.py"):
    f = tmp_path / name
    f.write_bytes(src.encode("utf-8"))
    return chunker.extract_code_units("r", f)


def test_decorators_are_part_of_the_unit(tmp_path):
    src = (
        "import x\n"
        "\n"
        "@app.get('/admin')\n"
        "@requires_auth\n"
        "def admin():\n"
        "    return 1\n"
    )
    (u,) = [u for u in _units(tmp_path, src) if u.symbol == "admin"]
    assert u.start_line == 3 and u.end_line == 6
    assert u.raw_text.startswith("@app.get('/admin')\n@requires_auth\ndef admin():")


def test_module_level_code_is_its_own_unit(tmp_path):
    src = (
        '"""Doc."""\n'
        "import os\n"
        "API_KEY = 'sk-live-123'\n"
        "\n"
        "def f():\n"
        "    return 1\n"
        "\n"
        "app.include_router(r)\n"
        "if __name__ == '__main__':\n"
        "    os.system('x')\n"
    )
    units = _units(tmp_path, src)
    mod = [u for u in units if u.kind == "module"]
    assert len(mod) == 1
    m = mod[0]
    assert (m.start_line, m.end_line) == (3, 10)
    assert "API_KEY = 'sk-live-123'" in m.raw_text
    assert "app.include_router(r)" in m.raw_text
    assert "os.system('x')" in m.raw_text
    assert "def f" not in m.raw_text and "import os" not in m.raw_text and "Doc." not in m.raw_text


def test_no_module_unit_for_imports_and_docstring_only(tmp_path):
    src = '"""Doc."""\nimport os\n\ndef f():\n    return 1\n'
    assert [u.kind for u in _units(tmp_path, src)] == ["function"]


def test_line_numbers_survive_form_feeds_and_unicode_separators(tmp_path):
    src = (
        "# a\x0cb\n"            # form feed: not a line break for the AST
        "s = 'x\u2028y'\n"      # line separator inside a string
        "def g():\n"
        "    return 2\n"
    )
    (g,) = [u for u in _units(tmp_path, src) if u.symbol == "g"]
    assert (g.start_line, g.end_line) == (3, 4)
    assert g.raw_text == "def g():\n    return 2"


@pytest.mark.parametrize("exc", [ValueError, RecursionError, MemoryError])
def test_parse_errors_fall_back_to_whole_file(tmp_path, monkeypatch, exc):
    real_parse = ast.parse

    def parse(source, filename="<unknown>", *a, **k):
        if str(filename).endswith("bad.py"):
            raise exc("boom")
        return real_parse(source, filename, *a, **k)

    monkeypatch.setattr(chunker.ast, "parse", parse)
    (u,) = _units(tmp_path, "def f():\n    return 1\n", name="bad.py")
    assert u.kind == "module" and u.start_line == 1


@pytest.mark.parametrize("bom,codec", [
    (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"),
    (b"\xff\xfe\x00\x00", "utf-32-le"), (b"\x00\x00\xfe\xff", "utf-32-be"),
])
def test_bom_marked_utf16_and_utf32_text_is_audited_not_skipped_as_binary(tmp_path, bom, codec):
    # A Windows editor or PowerShell saves UTF-16 LE with a BOM: a NUL beside every ASCII character, but text.
    path = tmp_path / "tool.py"
    path.write_bytes(bom + "def run(cmd):\r\n    return eval(cmd)\r\n".encode(codec))
    units = chunker.extract_code_units("repo", path)
    assert [u.symbol for u in units] == ["run"]
    assert units[0].raw_text == "def run(cmd):\n    return eval(cmd)"


def test_nul_without_a_bom_is_still_binary(tmp_path):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    assert chunker.extract_code_units("repo", path) == []


def test_binary_file_reads_only_sniff_bytes_via_diff_audit(tmp_path, monkeypatch):
    """pack-ai-code-auditor-75e4cb714f: binary files must not be read whole into memory before the NUL sniff."""
    import subprocess
    from pathlib import Path

    from auditor import diff_auditor
    from auditor.config import RepoConfig
    from auditor.llm_client import LLMClient

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    big_bin = tmp_path / "teaser.mp4"
    big_bin.write_bytes(b"\x00\x00\x00\x20ftypisom" + b"frame data\n" * 10_000)
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    git("add", ".")
    git("commit", "-q", "-m", "add")

    real_open = Path.open
    bytes_read = 0

    def tracked_open(self, mode="r", *args, **kwargs):
        fh = real_open(self, mode, *args, **kwargs)
        if self.resolve() == big_bin.resolve() and "b" in mode:
            class _CountingReader:
                def __init__(self, inner):
                    self._inner = inner

                def read(self, size=-1):
                    nonlocal bytes_read
                    chunk = self._inner.read(size)
                    bytes_read += len(chunk)
                    return chunk

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

            return _CountingReader(fh)
        return fh

    monkeypatch.setattr(Path, "open", tracked_open)
    sent: list[str] = []
    monkeypatch.setattr(LLMClient, "analyze_code", lambda self, unit, repo_path="": sent.append(Path(unit.file_path).name) or [])
    monkeypatch.setattr(diff_auditor, "run_static_checks_on_files", lambda *a, **k: [])

    res = diff_auditor.run_diff_audit(
        RepoConfig(name="r", path=str(tmp_path), provider="local"),
        git("diff", "HEAD~1", "HEAD"),
    )
    assert bytes_read == chunker.BINARY_SNIFF_BYTES
    assert set(sent) == {"a.py"}
    assert diff_auditor.blind_reason(res, tmp_path) == ""


def test_oversized_text_file_is_skipped_and_medium_text_crosses_sniff_boundary(tmp_path, monkeypatch):
    """pack-ai-code-auditor-75e4cb714f: oversized text files are refused without decoding; multi-byte text
    straddling BINARY_SNIFF_BYTES still decodes intact."""
    import os
    from types import SimpleNamespace

    # Multi-byte UTF-8 character straddling the BINARY_SNIFF_BYTES boundary.
    prefix = b"x = '" + b"a" * (chunker.BINARY_SNIFF_BYTES - 6)
    utf8_char = "é".encode("utf-8")  # 2 bytes: crosses byte 8000
    assert len(prefix) == chunker.BINARY_SNIFF_BYTES - 1
    medium = tmp_path / "medium.py"
    medium.write_bytes(prefix + utf8_char + b"'\n")
    (u,) = chunker.extract_code_units("r", medium)
    assert "é" in u.raw_text

    # Oversized text file (no NUL bytes) must return [] both via fstat and via bounded read if it grows.
    huge = tmp_path / "huge.txt"
    huge.write_bytes(b"a" * 2_100_000)
    assert chunker.extract_code_units("r", huge) == []

    real_fstat = os.fstat
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: SimpleNamespace(st_mode=real_fstat(fd).st_mode, st_size=100),
    )
    assert chunker.extract_code_units("r", huge) == []
