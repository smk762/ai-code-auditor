"""One markdown renderer: ``auditor.ui.render_markdown`` (raw HTML escaped, unsafe links refused). Any other
module that loads a markdown library is rendering with its own rules, so none may."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = "auditor/ui.py"
# Libraries that turn markdown into HTML (import names, not package names).
MARKDOWN_LIBRARIES = frozenset({"markdown_it", "markdown", "markdown2", "mistune", "commonmark", "cmarkgfm", "misaka",
                                "marko", "mistletoe", "pycmarkgfm", "pypandoc", "mdx_gfm", "mdit_py_plugins"})
_SKIP_DIRS = frozenset({"tests", "node_modules", "build", "dist"})


def _sources() -> list[Path]:
    """Every Python file that ships or runs here; tests may parse markdown to check what was rendered."""
    out = []
    for path in ROOT.rglob("*.py"):
        parts = path.relative_to(ROOT).parts[:-1]
        if not any(p in _SKIP_DIRS or p.startswith(".") or p.endswith(".egg-info") for p in parts):
            out.append(path)
    return out


def markdown_imports(source: str) -> set[str]:
    """The markdown libraries *source* imports, at any depth (a function-level import counts)."""
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        elif (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in
              {"import_module", "__import__"} and node.args and isinstance(node.args[0], ast.Constant)):
            names = [str(node.args[0].value)]
        else:
            continue
        found |= {n.split(".")[0] for n in names} & MARKDOWN_LIBRARIES
    return found


def test_only_the_ui_module_loads_a_markdown_library() -> None:
    files = _sources()
    assert len(files) > 100 and ROOT / RENDERER in files
    assert markdown_imports((ROOT / RENDERER).read_text(encoding="utf-8")) == {"markdown_it"}
    others = {str(p.relative_to(ROOT)): sorted(libs) for p in files if p != ROOT / RENDERER
              and (libs := markdown_imports(p.read_text(encoding="utf-8")))}
    assert not others, f"render markdown through auditor.ui.render_markdown(), not a renderer of your own: {others}"


def test_an_import_is_seen_wherever_and_however_it_is_written() -> None:
    assert markdown_imports("from markdown_it import MarkdownIt\n") == {"markdown_it"}
    assert markdown_imports("def page():\n    import mistune as m\n    return m\n") == {"mistune"}
    assert markdown_imports("import importlib\nmd = importlib.import_module('markdown.extensions')\n") == {"markdown"}
    assert markdown_imports("md = __import__('commonmark')\n") == {"commonmark"}
    # a local module that happens to share a name, and text that only mentions one, are not imports
    assert markdown_imports("from . import markdown\nfrom .markdown import x\nNOTE = 'import markdown'\n") == set()
    assert markdown_imports("from auditor.ui import render_markdown\n") == set()
