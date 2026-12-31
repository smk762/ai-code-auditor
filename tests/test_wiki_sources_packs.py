"""Regression tests for wiki/sources.py audit packs."""
import importlib
from pathlib import Path

import pytest

from wiki import sources

PY = Path("m.py")
EMPTY = {"imports": [], "exports": None, "top_level": []}


def test_parse_value_error_returns_empty_structure(monkeypatch):
    # Python < 3.12 raises ValueError (not SyntaxError) for NUL bytes in source
    def boom(*_a, **_k):
        raise ValueError("source code string cannot contain null bytes")
    monkeypatch.setattr(sources.ast, "parse", boom)
    assert sources.file_structure(PY, "x = 1\x00") == EMPTY


def test_pathologically_nested_source_returns_empty_structure():
    assert sources.file_structure(PY, "a" + ".b" * 200_000) == EMPTY


def test_non_iterable_all_literal_is_dynamic():
    assert sources.file_structure(PY, "__all__ = None\n")["exports"] == [sources.DYNAMIC_ALL]
    assert sources.file_structure(PY, "__all__ = 3\n")["exports"] == [sources.DYNAMIC_ALL]


def test_annotated_all_is_read():
    assert sources.file_structure(PY, "__all__: list[str] = ['a', 'b']\n")["exports"] == ["a", "b"]


def test_augmented_all_extends_literal():
    assert sources.file_structure(PY, "__all__ = ['a']\n__all__ += ['b']\n")["exports"] == ["a", "b"]
    assert sources.file_structure(PY, "__all__ = []\n__all__ += ('c',)\n")["exports"] == ["c"]


def test_augmented_all_with_dynamic_value_is_dynamic():
    out = sources.file_structure(PY, "from x import y\n__all__ = ['a']\n__all__ += y.__all__\n")
    assert out["exports"] == [sources.DYNAMIC_ALL]


def test_bare_annotation_is_ignored():
    assert sources.file_structure(PY, "__all__: list[str]\n")["exports"] is None


def test_plain_all_unchanged():
    assert sources.file_structure(PY, "__all__ = ['x', 'y']\n")["exports"] == ["x", "y"]


def test_the_structure_block_renders_exports_as_documented(tmp_path: Path):
    # the header says `null`, so an empty declaration must not reach the model as the Python repr `None`
    from auditor.config import RepoConfig

    (tmp_path / "app.py").write_text("import os\n\n\ndef main():\n    return os\n", encoding="utf-8")
    (tmp_path / "lib.py").write_text("__all__ = ['a', 'b']\n", encoding="utf-8")
    block = sources.structure_block(RepoConfig("svc", str(tmp_path)))
    assert "- exports: null" in block
    assert "- exports: a, b" in block
    assert "None" not in block and "['a', 'b']" not in block


@pytest.mark.parametrize("module", ["wiki.sources", "scripts.wiki_eval"])
def test_a_file_whose_only_imports_are_lazy_is_in_the_structure_block(tmp_path: Path, module: str):
    from auditor.config import RepoConfig

    mod = importlib.import_module(module)
    (tmp_path / "run.py").write_text("if True:\n    def load():\n        import yaml\n        return yaml\n", encoding="utf-8")
    (tmp_path / "blank.py").write_text("print('x')\n", encoding="utf-8")
    block = mod.structure_block(RepoConfig("svc", str(tmp_path)))
    assert "### run.py" in block and "- lazy imports: yaml" in block
    assert "blank.py" not in block
