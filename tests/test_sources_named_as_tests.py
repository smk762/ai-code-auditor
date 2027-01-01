"""A source file that only its name (``test_*.py``) makes a test (#1649): which files those are. What
``validate_patch`` does with one is in ``test_evidence``."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import change_kinds, evidence, structure
from tests.test_evidence import _write

NAMED = "svc/app/test_env.py"
SOURCE = "def ready(n):\n    return n > 1\n"

USED = {"pkg/__init__.py": "", "pkg/run.py": "from pkg import test_env\n"}


@pytest.mark.parametrize("importer", [
    "import pkg.test_env\n", "from pkg.test_env import ready\n", "from .test_env import ready\n",
    "from . import test_env\n", "def f():\n    from pkg import test_env\n    return test_env\n"])
def test_a_module_that_source_imports_and_that_holds_no_test_is_source(tmp_path: Path, importer: str) -> None:
    # its own locals and a function's own imports may start with "test": a runner sees neither
    text = SOURCE + "\n\ndef count():\n    from pkg.run import tests_only\n    tests = tests_only()\n    return tests\n"
    _write(tmp_path, {**USED, "pkg/run.py": importer, "pkg/test_env.py": text})
    assert structure.sources_named_as_tests(tmp_path) == {"pkg/test_env.py"}


def test_a_name_no_runner_can_reach_leaves_it_source(tmp_path: Path) -> None:
    # an except's name is unbound when its handler ends; a function's own attribute stores and captures are its own
    text = (SOURCE + "\n\ntry:\n    import json\nexcept ImportError as test_error:\n    json = None\n"
            "\n\ndef mark(obj, value):\n    obj.tests = 3\n    match value:\n        case [test_first, *test_rest]:\n"
            "            return test_first, test_rest\n        case {**tests}:\n            return tests\n")
    _write(tmp_path, {**USED, "pkg/test_env.py": text})
    assert structure.sources_named_as_tests(tmp_path) == {"pkg/test_env.py"}


REAL_TESTS = {
    "function": "def test_a():\n    assert True\n",
    "async": "async def test_a():\n    assert True\n",
    "class": "class TestA:\n    def check(self):\n        assert True\n",
    "nested": "if True:\n    def test_a():\n        assert True\n",
    "unittest": "import unittest\n\n\nclass A(unittest.TestCase):\n    def runTest(self):\n        pass\n",
    "assigned": "def make():\n    return lambda: None\n\n\ntest_a = make()\n",
    "machine": "from pkg.model import Machine\n\nTestStore = Machine.TestCase\n",
    "re_exported": "from pkg.checks import test_a\n",
    "star": "from pkg.checks import *\n",
    "globals": "for n in range(3):\n    globals()[f'test_{n}'] = lambda: None\n",
    "global_name": "def make():\n    global test_a\n    test_a = lambda: None\n\n\nmake()\n",
    "helper": "import pytest\n\n\n@pytest.fixture\ndef client():\n    return 1\n",
    "unparsable": "def broken(:\n",
    "attribute": "from pkg.model import Helpers\n\nHelpers.test_a = lambda self: None\n",
    "class_attribute": "from pkg.model import Helpers\n\n\nclass More:\n    Helpers.test_a = lambda self: None\n",
    "case_capture": "from pkg.model import pick\n\nmatch pick():\n    case test_a:\n        pass\n",
    "case_as": "from pkg.model import pick\n\nmatch pick():\n    case int() as test_a:\n        pass\n",
    "case_star": "from pkg.model import pick\n\nmatch pick():\n    case [first, *tests]:\n        pass\n",
    "case_rest": "from pkg.model import pick\n\nmatch pick():\n    case {'a': 1, **tests}:\n        pass\n",
}


@pytest.mark.parametrize("name", REAL_TESTS)
def test_a_real_test_stays_a_test_even_when_source_imports_it(tmp_path: Path, name: str) -> None:
    _write(tmp_path, {**USED, "pkg/test_env.py": REAL_TESTS[name]})
    assert structure.sources_named_as_tests(tmp_path) == frozenset()


@pytest.mark.parametrize("files", [
    {"scripts/test_endpoints.py": SOURCE},                                                 # a script nothing imports
    {"pkg/test_env.py": SOURCE, "pkg/test_b.py": "from pkg import test_env\n"},            # a helper of tests
    {"pkg/test_env.py": SOURCE, "tests/conftest.py": "from pkg import test_env\n"},
    {"pkg/test_env.py": SOURCE, "tests/helpers.py": "from pkg import test_env\n"},
    {"tests/test_env.py": SOURCE, "pkg/run.py": "from tests import test_env\n"},           # in a tests directory
    {"pkg/conftest.py": SOURCE, "pkg/run.py": "from pkg import conftest\n"},
    {"pkg/test_env.py": SOURCE, "pkg/run.py": "# see test_env\nimport other.test_env\n"},  # another module's name
])
def test_a_file_no_source_imports_stays_a_test(tmp_path: Path, files: dict[str, str]) -> None:
    _write(tmp_path, {"pkg/__init__.py": "", **files})
    assert structure.sources_named_as_tests(tmp_path) == frozenset()


def test_a_link_out_of_the_tree_is_never_read(tmp_path: Path) -> None:
    _write(tmp_path, {"out.py": SOURCE})
    _write(tmp_path / "t", USED)
    (tmp_path / "t/pkg/test_env.py").symlink_to(tmp_path / "out.py")
    assert structure.sources_named_as_tests(tmp_path / "t") == frozenset()


def test_this_repos_own_file_named_like_a_test_is_source() -> None:
    root = Path(__file__).resolve().parents[1]
    tracked = subprocess.run(["git", "ls-files", "*.py"], cwd=root, capture_output=True, text=True).stdout.split()
    named = {p for p in tracked if change_kinds.named_like_a_test(p)}
    assert named == {"auditor/test_env_readiness.py"}
    assert structure.sources_named_as_tests(root) & named == named


def test_without_the_base_a_path_is_judged_by_its_name() -> None:
    assert change_kinds.is_test_file(NAMED) and not change_kinds.is_test_file(NAMED, frozenset({NAMED}))
    pack = {"location": {"file_path": f"/m/r/{NAMED}"}}
    assert evidence.cited_in_patch(pack, ["app/test_env.py", NAMED]) == NAMED
    assert evidence.cited_in_patch(pack, ["other.py"]) == f"/m/r/{NAMED}"


@pytest.mark.parametrize("path, by_name", [
    ("svc/app/test_conftest.py", True), ("test_conftest.py", True), ("svc/conftest.py", False), ("conftest.py", False)])
def test_only_conftest_itself_is_left_out_of_the_files_named_like_a_test(path: str, by_name: bool) -> None:
    # pack-ai-code-auditor-dc552eceb0: a name that only ends in conftest.py was taken for pytest's own file
    assert change_kinds.named_like_a_test(path) is by_name


@pytest.mark.parametrize("path, by_name", [
    ("tests/test_conftest.py", False),
    ("tests/conftest.py", False),
])
def test_conftest_under_tests_directory(path: str, by_name: bool) -> None:
    # Files under a tests directory are test files by directory location, so they are not named_like_a_test (which excludes tests/ dir)
    assert change_kinds.named_like_a_test(path) is by_name
