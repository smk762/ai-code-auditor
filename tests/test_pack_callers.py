"""A pack's brief lists who uses the code it's about (auditor/callers.py)."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import callers
from auditor.agent_pack import build_pack_from_finding
from auditor.contracts import Finding

PY_LIB = '''\
import os


class Store:
    def save_item(self, item):
        path = os.path.join("x", item)
        return path


def resolve_target(name):
    if not name:
        raise ValueError(name)
    return name.strip()
'''

PY_APP = '''\
from lib import Store, resolve_target


class FancyStore(Store):
    pass


def main():
    # resolve_target is mentioned in a comment only here
    return resolve_target(" a ")
'''

PY_TEST = '''\
from lib import resolve_target


def test_resolve():
    assert resolve_target(" a ") == "a"
'''

TS_LIB = '''\
export function formatPrice(cents: number): string {
  const whole = Math.floor(cents / 100);
  return `$${whole}`;
}

export const parseQty = (raw: string) => {
  return Number(raw);
};
'''

TS_USE = '''\
import { formatPrice } from "./price";

export function label(c: number) {
  return "Price: " + formatPrice(c);
}
'''


def _git_repo(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return root


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _git_repo(tmp_path, {"lib.py": PY_LIB, "app.py": PY_APP, "tests/test_lib.py": PY_TEST,
                                "web/price.ts": TS_LIB, "web/label.ts": TS_USE,
                                "node_modules/dep/index.js": "formatPrice(1)\n"})


def test_enclosing_symbol_python_innermost(repo: Path) -> None:
    assert callers.enclosing_symbol(repo, "lib.py", 6) == "save_item"
    assert callers.enclosing_symbol(repo, "lib.py", 12) == "resolve_target"
    assert callers.enclosing_symbol(repo, "lib.py", 1) == ""


def test_enclosing_symbol_accepts_an_absolute_path(repo: Path) -> None:
    assert callers.enclosing_symbol(repo, str(repo / "lib.py"), 12) == "resolve_target"


def test_enclosing_symbol_ts(repo: Path) -> None:
    assert callers.enclosing_symbol(repo, "web/price.ts", 2) == "formatPrice"
    assert callers.enclosing_symbol(repo, "web/price.ts", 7) == "parseQty"
    # A blank line between the two: formatPrice's braces are closed, parseQty hasn't started.
    assert callers.enclosing_symbol(repo, "web/price.ts", 5) == ""


def test_enclosing_symbol_ts_skips_parenthesized_values_and_handles_function_type_annotations(tmp_path: Path) -> None:
    """pack-ai-code-auditor-c644d9a960: parenthesized arithmetic/await expressions must not be mistaken for
    function definitions, while function type annotations containing ``=>`` must still match."""
    src = (
        "export function computeTotal(price: number, tax: number, qty: number) {\n"
        "  const total = (price + tax) * qty;\n"
        "  let parsed = (qty + 1).toString();\n"
        "  return `${total}:${parsed}`;\n"
        "}\n\n"
        "export const handleReq: (req: Request) => Promise<Response> = async (req) => {\n"
        "  const ok = (req.url !== '');\n"
        "  return new Response(String(ok));\n"
        "};\n"
    )
    (tmp_path / "app.ts").write_text(src, encoding="utf-8")
    assert callers.enclosing_symbol(tmp_path, "app.ts", 2) == "computeTotal"
    assert callers.enclosing_symbol(tmp_path, "app.ts", 3) == "computeTotal"
    assert callers.enclosing_symbol(tmp_path, "app.ts", 7) == "handleReq"
    assert callers.enclosing_symbol(tmp_path, "app.ts", 8) == "handleReq"
    assert callers.enclosing_symbol(tmp_path, "app.ts", 9) == "handleReq"


def test_references_skip_definition_comments_imports_and_vendored(repo: Path) -> None:
    refs = callers.find_references(repo, "resolve_target")
    assert refs["callers"] == ['app.py:10: return resolve_target(" a ")']
    assert refs["tests"] == ["tests/test_lib.py"]


def test_star_unpacking_in_python_counts_as_a_use_but_jsdoc_continuation_does_not(tmp_path: Path) -> None:
    """pack-ai-code-auditor-fde7255151: every line starting with '*' was dropped as a JSDoc continuation, so a
    Python star-unpacking use (a wrapped list literal) vanished from ``callers``; '*' is a comment only in the
    languages with C-style block comments."""
    root = _git_repo(tmp_path, {
        "lib.py": "def push_all(items):\n    return list(items)\n",
        "use.py": ("from lib import push_all\n\n\n"
                   "def gather(items):\n"
                   "    return [\n"
                   "        *push_all(items),\n"
                   "    ]\n"),
        "web/price.ts": "export function formatPrice(c: number): string {\n  return String(c);\n}\n",
        "web/doc.ts": ("/**\n"
                       " * formatPrice is documented here\n"
                       " */\n"
                       "export const label = (c: number) => formatPrice(c);\n"),
    })
    refs = callers.find_references(root, "push_all")
    assert refs["callers"] == ["use.py:6: *push_all(items),"], refs
    assert refs["callers_total"] == 1
    ts = callers.find_references(root, "formatPrice")
    assert [c.split(":")[0] for c in ts["callers"]] == ["web/doc.ts"], ts
    assert ts["callers_total"] == 1


def test_a_subclass_counts_as_a_use(repo: Path) -> None:
    assert [c.split(":")[0] for c in callers.find_references(repo, "Store")["callers"]] == ["app.py"]


def test_ts_references_ignore_node_modules(repo: Path) -> None:
    refs = callers.find_references(repo, "formatPrice")
    assert [c.split(":")[0] for c in refs["callers"]] == ["web/label.ts"]


def test_js_dollar_prefixed_definitions_are_not_counted_as_callers(tmp_path: Path) -> None:
    # A dollar-prefixed word before the declaration keyword is not JavaScript syntax.  The old
    # word-boundary pattern nevertheless treated ``$function`` and ``$const`` as keywords and
    # discarded these documentation references as if they were definitions.
    root = _git_repo(tmp_path, {
        "web/docs.js": ('const helperDocumentation = "$function $helper";\n'
                        'const valueDocumentation = "$const $value";\n'),
        "web/helpers.js": "function $helper() {}\nconst $value = 2;\n",
        "web/use.js": "export function use() { return $helper() + $value; }\n",
    })

    helper_refs = callers.find_references(root, "$helper")
    assert helper_refs["callers"] == [
        'web/docs.js:1: const helperDocumentation = "$function $helper";',
        "web/use.js:1: export function use() { return $helper() + $value; }",
    ]
    assert helper_refs["callers_total"] == 2

    value_refs = callers.find_references(root, "$value")
    assert value_refs["callers"] == [
        'web/docs.js:2: const valueDocumentation = "$const $value";',
        "web/use.js:1: export function use() { return $helper() + $value; }",
    ]
    assert value_refs["callers_total"] == 2



@pytest.mark.parametrize("name", ["run", "__init__", "ab", "a-b", "-e", "x; rm"])
def test_generic_or_unsafe_names_are_skipped(repo: Path, name: str) -> None:
    assert callers.find_references(repo, name) == {}


def test_too_many_hits_lists_nothing(tmp_path: Path) -> None:
    # Control case: fewer than MAX_RAW_HITS call sites returns non-empty mapping
    body_few = "popular_fn(1)\n"
    root_few = _git_repo(tmp_path / "few", {"m.py": "def popular_fn(x):\n    return x\n", "use.py": body_few})
    res_few = callers.find_references(root_few, "popular_fn")
    assert res_few != {}
    assert len(res_few.get("callers", [])) > 0

    # Over-limit case: more than MAX_RAW_HITS call sites returns {}
    body_many = "".join(f"popular_fn({i})\n" for i in range(callers.MAX_RAW_HITS + 5))
    root_many = _git_repo(tmp_path / "many", {"m.py": "def popular_fn(x):\n    return x\n", "use.py": body_many})
    assert callers.find_references(root_many, "popular_fn") == {}


def test_a_path_holding_a_colon_is_not_split_at_the_wrong_field(tmp_path: Path) -> None:
    """pack-ai-code-auditor-3ecd27e90f: ``git grep`` output was split on the first ':', so for a tracked path
    with one in it (``pkg/a:b.py``) the path was truncated and the line number came from the path's tail: the
    ``isdigit()`` check then dropped the hit silently and a real caller vanished from the brief. ``-z`` keeps
    the path, the number and the line in fields of their own."""
    root = _git_repo(tmp_path, {"lib.py": PY_LIB,
                                "pkg/a:b.py": "from lib import resolve_target\n\n\nprint(resolve_target('x'))\n"})
    refs = callers.find_references(root, "resolve_target")
    assert refs["callers"] == ["pkg/a:b.py:4: print(resolve_target('x'))"], refs


def test_a_tree_without_git_is_searched_on_disk(tmp_path: Path) -> None:
    (tmp_path / "lib.py").write_text(PY_LIB)
    (tmp_path / "app.py").write_text(PY_APP)
    assert callers.find_references(tmp_path, "resolve_target")["callers_total"] == 1


def test_finding_in_a_test_file_gets_no_callers(repo: Path) -> None:
    assert callers.pack_callers(repo, "tests/test_lib.py", 5) == {}


def _finding(file_path: str, line: int) -> Finding:
    return Finding(id="f1", type="bug", severity="HIGH", repo="demo", file_path=file_path, line=line,
                   title="empty name crashes", description="d", evidence="e", recommendation="r", source="test")


def test_code_root_reaches_pack_callers_as_a_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pack-ai-code-auditor-b0d205e4a9: the code_root branch passed the raw argument (a str) while the
    repo_path branch, and the snippet and test-command calls beside it, pass a Path."""
    tree = tmp_path / "export"
    (tree / "pkg").mkdir(parents=True)
    (tree / "pkg" / "m.py").write_text("def save_item():\n    return 1\n", encoding="utf-8")
    seen: list[object] = []

    def spy(root, file_path, line, symbol=""):
        seen.append(root)
        return {}

    monkeypatch.setattr("auditor.agent_pack.pack_callers", spy)
    build_pack_from_finding(
        _finding("pkg/m.py", 1), repo_path=tmp_path / "mirror", code_root=str(tree),
    )
    assert len(seen) == 1 and isinstance(seen[0], Path) and seen[0] == tree


def test_pack_brief_has_callers_section_in_an_untrusted_block(repo: Path) -> None:
    pack = build_pack_from_finding(_finding("lib.py", 12), repo_path=repo)
    assert pack.impact["callers"]["symbol"] == "resolve_target"
    brief = pack.to_brief_md()
    section = brief.split("## Callers", 1)[1]
    fence = section.split("```", 2)
    assert len(fence) == 3, "the block is closed"
    assert fence[0].strip() == "" and "untrusted" in fence[1].splitlines()[0]  # the section opens with the fence
    assert 'app.py:10: return resolve_target(" a ")' in fence[1]
    assert "tests/test_lib.py" in fence[1]
    assert "Callers of resolve_target: 1 (app.py); test files naming it: 1" in pack.to_compact_md()


def test_a_named_symbol_wins_over_the_enclosing_one(repo: Path) -> None:
    pack = build_pack_from_finding(_finding("lib.py", 12), repo_path=repo, symbol="Store")
    assert pack.location["symbol"] == "Store"
    assert pack.impact["callers"]["symbol"] == "Store"


def test_no_callers_no_section(repo: Path) -> None:
    pack = build_pack_from_finding(_finding("lib.py", 1), repo_path=repo)
    assert "callers" not in pack.impact
    assert "## Callers" not in pack.to_brief_md()


def test_a_name_inside_a_multi_line_import_is_not_a_caller(tmp_path: Path) -> None:
    """pack-ai-code-auditor-dd95b35471: the hit is the continuation line ("    resolve_target,"), which doesn't
    start with import/from, so a module that only imported the symbol counted as using it."""
    (tmp_path / "lib.py").write_text("def resolve_target(name):\n    return name\n")
    (tmp_path / "only_imports.py").write_text(
        "from lib import (\n    Store,\n    resolve_target,  # re-exported\n)\n")
    (tmp_path / "only_imports.ts").write_text(
        "import {\n  resolve_target,\n  other as o,\n} from './lib'\nimport type {\n  resolve_target\n} from './t'\n")
    (tmp_path / "uses.py").write_text(
        "from lib import (\n    resolve_target,\n)\n\nHANDLERS = [\n    resolve_target,\n]\n"
        "run(\n    resolve_target,\n)\n")
    refs = callers.find_references(tmp_path, "resolve_target")
    assert refs["callers"] == ["uses.py:6: resolve_target,", "uses.py:9: resolve_target,"], refs


def test_a_bracket_in_the_opening_lines_comment_still_opens_the_import(tmp_path: Path) -> None:
    """pack-ai-code-auditor-bbf29f6ecd: `[^)]*$` stopped at a `)` inside the opening line's trailing comment,
    so the import's names below it were not tied to that import and counted as callers."""
    (tmp_path / "lib.py").write_text("def resolve_target(name):\n    return name\n")
    (tmp_path / "only_imports.py").write_text(
        "from lib import (  # see RFC (1234)\n    Store,\n    resolve_target,\n)\n"
        "from lib import (  # see https://example.com/x)\n    resolve_target,\n)\n")
    (tmp_path / "only_imports.ts").write_text(
        "import {  // a { in a comment\n  resolve_target,\n} from './lib'\n")
    (tmp_path / "uses.py").write_text("print(resolve_target('x'))\n")
    refs = callers.find_references(tmp_path, "resolve_target")
    assert refs["callers"] == ["uses.py:1: print(resolve_target('x'))"], refs


def test_a_javascript_name_ending_in_a_dollar_sign_is_found_at_its_definition(tmp_path: Path) -> None:
    root = _git_repo(tmp_path, {"web/a.ts": "export function total$(c: number) {\n  return c;\n}\n",
                                "web/b.ts": "export const label = (c: number) => total$(c);\n"})
    refs = callers.find_references(root, "total$")
    assert [c.split(":")[0] for c in refs["callers"]] == ["web/b.ts"], refs
