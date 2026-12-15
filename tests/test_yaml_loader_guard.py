"""One YAML reader (#923, #771's one reference implementation per helper): ``auditor.yamlio.safe_load``.

Eight modules each picked ``getattr(yaml, "CSafeLoader", yaml.SafeLoader)`` themselves, and four waived ruff's S506
for the ``yaml.load`` that followed. The guard refuses ``CSafeLoader`` named in code anywhere but ``auditor/yamlio.py``
(an attribute, a name, an import or a ``getattr`` string), so a new reader calls the helper instead; the lint
workflow's S506 step refuses an unsafe ``yaml.load``. Strings in docs and comments are not code and are not read.
"""
from __future__ import annotations

import ast
from datetime import date

import pytest
import yaml

from auditor import yamlio
from tests.repo_files import ROOT, repo_files

HOME = "auditor/yamlio.py"
NAME = "CSafeLoader"


def local_loaders(source: str) -> list[int]:
    """Line numbers where *source*'s code names ``CSafeLoader``."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Attribute) and node.attr == NAME
                or isinstance(node, ast.Name) and node.id == NAME
                or isinstance(node, ast.alias) and node.name == NAME
                or isinstance(node, ast.Call) and any(isinstance(a, ast.Constant) and a.value == NAME
                                                      for a in node.args)):
            out.append(node.lineno)
    return sorted(set(out))


def test_fires_on_each_form_of_a_local_loader() -> None:
    assert local_loaders('import yaml\nL = getattr(yaml, "CSafeLoader", yaml.SafeLoader)\n') == [2]
    assert local_loaders("import yaml\nyaml.load(s, Loader=yaml.CSafeLoader)\n") == [2]
    assert local_loaders("from yaml import CSafeLoader as L\n") == [1]
    assert local_loaders('"""uses CSafeLoader"""\n# CSafeLoader\nx = 1\n') == []


def test_no_module_picks_its_own_yaml_loader() -> None:
    files = [p for p in repo_files("*.py") if "fixtures" not in p.relative_to(ROOT).parts]
    assert len(files) > 100, "the scan found too few files: ROOT moved?"
    hits = [f"{rel}:{n}" for p in files if (rel := p.relative_to(ROOT).as_posix()) != HOME
            for n in local_loaders(p.read_text(encoding="utf-8"))]
    assert not hits, f"read YAML through auditor.yamlio.safe_load, not a loader of your own: {hits}"


def test_the_helper_reads_what_safe_load_reads() -> None:
    text = "a: 1\nb: [x, 2.5, null, true]\nwhen: 2026-12-15\nnested: {k: v}\n"
    assert yamlio.safe_load(text) == yaml.safe_load(text)
    assert yamlio.safe_load(text)["when"] == date(2026, 12, 15)
    assert yamlio.safe_load(b"k: v\n") == {"k": "v"}
    assert yamlio.safe_load("") is None


def test_the_helper_refuses_python_tags() -> None:
    with pytest.raises(yaml.YAMLError):
        yamlio.safe_load("!!python/object/apply:os.system ['true']\n")


def test_without_libyaml_the_pure_python_loader_reads_the_same(monkeypatch) -> None:
    text = "a: 1\nwhen: 2026-12-15\nlist: [1, two]\n"
    fast = yamlio.safe_load(text)
    monkeypatch.setattr(yamlio, "LIBYAML", False)
    assert yamlio.safe_load(text) == fast == yaml.safe_load(text)
