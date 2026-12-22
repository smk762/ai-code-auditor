"""One YAML reader (#923, #771's one reference implementation per helper): ``auditor.yamlio.safe_load``.

Eight modules each picked ``getattr(yaml, "CSafeLoader", yaml.SafeLoader)`` themselves, and four waived ruff's S506
for the ``yaml.load`` that followed. Outside ``auditor/yamlio.py`` the guard refuses code that picks a loader: a
``yaml.load`` or ``yaml.load_all`` call, any call passing ``Loader=``, a PyYAML loader class named (``SafeLoader``,
``CSafeLoader``, ``CBaseLoader`` and the rest: an attribute, a name, an import or a ``getattr`` string), and
``yaml.cyaml``. A new reader calls the helper instead (or ``yaml.safe_load_all`` for a multi-document stream); the
lint workflow's S506 step refuses an unsafe ``yaml.load``. Strings in docs and comments are not code and are not read.
"""
from __future__ import annotations

import ast
from datetime import date

import pytest
import yaml

from auditor import yamlio
from tests.repo_files import ROOT, repo_files

HOME = "auditor/yamlio.py"
#: PyYAML's loader classes. ``Loader`` itself is too common a name to flag bare, so it counts only as ``yaml.Loader``.
LOADERS = frozenset({"BaseLoader", "SafeLoader", "FullLoader", "UnsafeLoader", "CBaseLoader", "CSafeLoader",
                     "CFullLoader", "CUnsafeLoader", "CLoader"})
_YAML_ATTRS = LOADERS | {"Loader", "cyaml", "load", "load_all"}


def _is_yaml(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and node.id == "yaml"


def local_loaders(source: str) -> list[int]:
    """Line numbers where *source*'s code picks a YAML loader itself."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute):
            hit = node.attr in LOADERS or (_is_yaml(node.value) and node.attr in _YAML_ATTRS)
        elif isinstance(node, ast.Name):
            hit = node.id in LOADERS
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            hit = mod == "yaml.cyaml" or (mod == "yaml" and any(a.name in _YAML_ATTRS for a in node.names))
        elif isinstance(node, ast.Import):
            hit = any(a.name == "yaml.cyaml" for a in node.names)
        elif isinstance(node, ast.Call):
            hit = (any(k.arg == "Loader" for k in node.keywords)
                   or any(isinstance(a, ast.Constant) and a.value in LOADERS for a in node.args))
        else:
            hit = False
        if hit:
            out.append(node.lineno)
    return sorted(set(out))


@pytest.mark.parametrize("source", [
    'import yaml\nL = getattr(yaml, "CSafeLoader", yaml.SafeLoader)\n',
    "import yaml\nyaml.load(s, Loader=yaml.CSafeLoader)\n",
    "import yaml\nyaml.load(s, L)\n",
    "import yaml\nyaml.load_all(s, L)\n",
    "import yaml\nf = yaml.load\n",
    "import ruamel\nruamel.load(s, Loader=L)\n",
    "import yaml\nclass L(yaml.SafeLoader): ...\n",
    "import yaml\nyaml.load(s, Loader=yaml.Loader)\n",
    "from yaml import CSafeLoader as L\n",
    "from yaml import SafeLoader\n",
    "from yaml import CBaseLoader\n",
    "from yaml import load\n",
    "from yaml.cyaml import CParser\n",
    "import yaml.cyaml\n",
    "import yaml\nP = yaml.cyaml.CParser\n",
    "x = SafeLoader\n",
    'import yaml\nL = getattr(yaml, "CBaseLoader")\n',
])
def test_fires_on_each_form_of_a_local_loader(source: str) -> None:
    assert local_loaders(source), source


@pytest.mark.parametrize("source", [
    '"""uses CSafeLoader and yaml.load"""\n# yaml.SafeLoader\nx = 1\n',
    "import yaml\nd = yaml.safe_load(s)\nds = list(yaml.safe_load_all(s))\nyaml.safe_dump(d)\n",
    "from auditor import yamlio\nd = yamlio.safe_load(s)\n",
    "loader = spec.loader\nLoader = 1\njson.load(f)\npickle.load(f)\n",
])
def test_silent_on_code_that_reads_yaml_through_a_helper(source: str) -> None:
    assert local_loaders(source) == []


def test_no_module_picks_its_own_yaml_loader() -> None:
    files = [p for p in repo_files("*.py") if "fixtures" not in p.relative_to(ROOT).parts]
    assert len(files) > 100, "the scan found too few files: ROOT moved?"
    hits = [f"{rel}:{n}" for p in files if (rel := p.relative_to(ROOT).as_posix()) != HOME
            for n in local_loaders(p.read_text(encoding="utf-8"))]
    assert not hits, f"read YAML through auditor.yamlio.safe_load (or yaml.safe_load_all), not a loader of your own: {hits}"


def test_the_helper_reads_what_safe_load_reads() -> None:
    text = "a: 1\nb: [x, 2.5, null, true]\nwhen: 2026-12-15\nnested: {k: v}\n"
    assert yamlio.safe_load(text) == yaml.safe_load(text)
    assert yamlio.safe_load(text)["when"] == date(2026, 12, 15)
    assert yamlio.safe_load(b"k: v\n") == {"k": "v"}
    assert yamlio.safe_load("") is None


def test_the_helper_refuses_python_tags() -> None:
    with pytest.raises(yaml.YAMLError):
        yamlio.safe_load("!!python/object/apply:os.system ['true']\n")


@pytest.mark.parametrize("libyaml", [yamlio.LIBYAML, False])
def test_the_unique_reader_reads_the_same_and_refuses_a_repeated_key(monkeypatch, libyaml: bool) -> None:
    monkeypatch.setattr(yamlio, "LIBYAML", libyaml)
    text = "a: &x {k: 1}\nb: [*x, {k: 2}]\nwhen: 2026-12-15\n"
    assert yamlio.safe_load_unique(text) == yaml.safe_load(text)
    assert yamlio.safe_load_unique(b"") is None
    for bad in ("a: 1\nb: 2\na: 3\n", "l:\n  - {k: 1, 'k': 2}\n"):
        with pytest.raises(yaml.YAMLError, match="is given twice"):
            yamlio.safe_load_unique(bad)
    with pytest.raises(yaml.YAMLError):
        yamlio.safe_load_unique("!!python/object/apply:os.system ['true']\n")


def test_without_libyaml_the_pure_python_loader_reads_the_same(monkeypatch) -> None:
    text = "a: 1\nwhen: 2026-12-15\nlist: [1, two]\n"
    fast = yamlio.safe_load(text)
    monkeypatch.setattr(yamlio, "LIBYAML", False)
    assert yamlio.safe_load(text) == fast == yaml.safe_load(text)
