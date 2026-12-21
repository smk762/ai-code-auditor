"""What a patch's changed paths are: tests, docs/config (``non_code``) or code.

The evidence bar (:mod:`auditor.evidence`) and the validator (:mod:`auditor.validator`) both read it; it lives on
its own so neither imports the other for it.
"""
from __future__ import annotations

import re

_PY_TEST_RE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")
_JS_TEST_RE = re.compile(r"(^|/)(__tests__/|[^/]*\.(test|spec)\.(ts|tsx|js|jsx|mts|mjs|cts|cjs)$)")
_NON_CODE_RE = re.compile(
    r"(\.(md|rst|txt|adoc|ya?ml|json|toml|ini|cfg|conf|env\.example|example|lock|svg|png|jpe?g|gif|ico)$"
    r"|(^|/)(LICENSE|NOTICE|CODEOWNERS|Dockerfile|\.gitignore|\.dockerignore|\.editorconfig)[^/]*$)",
    re.IGNORECASE,
)
# The basename rule above takes any suffix (LICENSE.md, Dockerfile.dev), so a source file named for one of
# those (license_check.py, notice.ts, dockerfile_lint.py) is still code.
_CODE_EXT_RE = re.compile(
    r"\.(py|pyi|js|jsx|mjs|cjs|ts|tsx|go|rs|java|kt|kts|rb|php|c|h|cc|cpp|hpp|cs|swift|scala|sh|bash|sql)$",
    re.IGNORECASE,
)
_TEST_DIR_RE = re.compile(r"(^|/)(tests?|__tests__)/")


def is_test_file(path: str) -> bool:
    """A test, or anything a test may load (fixtures, data) under a tests directory. All of it is
    copied onto the dev tree, so a test never fails there just for lack of its own fixture."""
    if _TEST_DIR_RE.search(path):
        return True
    return bool(_PY_TEST_RE.search(path) if path.endswith(".py") else _JS_TEST_RE.search(path))


def classify_changes(changed: list[str]) -> dict[str, list[str]]:
    """Split a patch's paths into ``tests``, ``non_code`` and ``code``."""
    out: dict[str, list[str]] = {"tests": [], "non_code": [], "code": []}
    for p in changed:
        if is_test_file(p):
            out["tests"].append(p)
        elif _NON_CODE_RE.search(p) and not _CODE_EXT_RE.search(p):
            out["non_code"].append(p)
        else:
            out["code"].append(p)
    return out
