"""The repro run for projects whose tests run with ``node --test`` (node:test), beside vitest.

The tests marked ``needs_node`` run the real runner on a small project: they are the oracle for the reporter
and the parser, which nothing else here checks against node itself."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from auditor import evidence

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

PKG = json.dumps({"name": "site", "version": "1.0.0", "type": "module",
                  "scripts": {"test": "node --test tests/*.test.mjs"}})
BROKEN = "export const slug = (s) => s.toLowerCase();\n"
FIXED = "export const slug = (s) => s.trim().toLowerCase().replace(/\\s+/g, '-');\n"
TEST = """\
import test, { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { slug } from '../scripts/slug.mjs';

test('lower-cases', () => { assert.equal(slug('AB'), 'ab'); });
test('joins words with a dash', () => { assert.equal(slug('a b'), 'a-b'); });
describe('edges', () => {
  it('trims', () => { assert.equal(slug(' a '), 'a'); });
  describe('deep', () => { it('keeps a dash', () => { assert.equal(slug('a-b'), 'a-b'); }); });
});
test('parent', async (t) => { await t.test('child', () => { assert.equal(slug('x y z'), 'x-y-z'); }); });
test('later', { skip: true }, () => { assert.fail('never runs'); });
test('known gap', { todo: true }, () => { assert.equal(slug('Ä'), 'a'); });
"""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _no_install(monkeypatch, tmp_path: Path) -> None:
    """The projects here have no dependencies: nothing to install, so npm is never called."""
    (tmp_path / "nm").mkdir(exist_ok=True)
    monkeypatch.setattr("auditor.validate_node.ensure_node_modules", lambda root, cache: (tmp_path / "nm", ""))


def _fresh(base: Path, tmp_path: Path):
    def make() -> Path:
        target = tmp_path / "repro_base"
        shutil.copytree(base, target, symlinks=True)
        return target
    return make


@needs_node
def test_a_node_test_fix_is_a_repro_test_by_test(tmp_path: Path, monkeypatch) -> None:
    """`node --test` tests that fail on dev and pass with the fix are read per test, nested names included."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    _write(patched, {"package.json": PKG, "scripts/slug.mjs": FIXED, "tests/slug.test.mjs": TEST})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["tests/slug.test.mjs"], cache_dir=tmp_path / "nc")
    f = "tests/slug.test.mjs::"
    assert res.tool == "node:test"
    assert res.repro == sorted([f + "joins words with a dash", f + "edges > trims", f + "parent", f + "parent > child"])
    assert res.patched[f + "lower-cases"] == res.base[f + "lower-cases"] == "passed"  # passes on both: no repro
    assert res.patched[f + "edges > deep > keeps a dash"] == "passed"
    assert res.patched[f + "later"] == res.patched[f + "known gap"] == "skipped"
    assert not any(k.endswith(("::edges", "edges > deep")) for k in res.patched)  # suites aren't tests
    assert not list(patched.glob(".ai_audit_node_*"))  # neither the reporter nor its output outlives the run


@needs_node
def test_a_node_test_file_that_cannot_load_on_dev_gives_no_results_there(tmp_path: Path, monkeypatch) -> None:
    """A test file importing a module the patch adds never loads on dev: that shows new code, not the bug."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    new_test = ("import test from 'node:test';\nimport { title } from '../scripts/title.mjs';\n"
                "test('titles', () => { if (title('a') !== 'A') throw new Error('no'); });\n")
    _write(patched, {"package.json": PKG, "scripts/slug.mjs": BROKEN, "tests/title.test.mjs": new_test,
                     "scripts/title.mjs": "export const title = (s) => s.toUpperCase();\n"})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["tests/title.test.mjs"], cache_dir=tmp_path / "nc")
    assert res.patched == {"tests/title.test.mjs::titles": "passed"}
    assert res.base == {} and res.repro == []
    assert any("tests/title.test.mjs gave no results on dev" in n for n in res.notes), res.notes


@needs_node
def test_a_node_test_calling_what_the_patch_adds_proves_nothing(tmp_path: Path, monkeypatch) -> None:
    """The test loads on dev but fails only for a name the patch adds: read as new API, as for vitest."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    new_test = ("import test from 'node:test';\nimport * as m from '../scripts/slug.mjs';\n"
                "test('shouts', () => { if (m.shoutSlug('a') !== 'A') throw new Error('no'); });\n")
    _write(patched, {"package.json": PKG, "tests/shout.test.mjs": new_test,
                     "scripts/slug.mjs": BROKEN + "export const shoutSlug = (s) => s.toUpperCase();\n"})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["tests/shout.test.mjs"], cache_dir=tmp_path / "nc")
    assert res.base == {"tests/shout.test.mjs::shouts": "failed"}
    assert res.new_api == {"tests/shout.test.mjs::shouts": "shoutSlug"} and res.repro == []


@needs_node
@pytest.mark.parametrize("test_src,ids", [
    # a parent fails on dev only because its subtest does: "1 subtest failed" says nothing of the missing name
    ("import test from 'node:test';\nimport * as m from '../scripts/slug.mjs';\n"
     "test('parent', async (t) => { await t.test('shouts', () => { "
     "if (m.shoutSlug('a') !== 'A') throw new Error('no'); }); });\n", ["parent", "parent > shouts"]),
    # a suite's before hook fails on dev, and node cancels its tests with a message of their own
    ("import { describe, it, before } from 'node:test';\nimport * as m from '../scripts/slug.mjs';\n"
     "describe('s', () => { let v; before(() => { v = m.shoutSlug('a'); });\n"
     "  it('x', () => { if (v !== 'A') throw new Error('no'); }); it('y', () => {}); });\n", ["s > x", "s > y"]),
])
def test_a_failure_inherited_from_a_subtest_or_a_hook_using_new_api_proves_nothing(
        tmp_path: Path, monkeypatch, test_src: str, ids: list[str]) -> None:
    """The new-API check reads the failure behind an inherited one: nesting the call, or moving it into a
    ``before`` hook, must not turn a test of what the patch adds into a repro."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    _write(patched, {"package.json": PKG, "tests/shout.test.mjs": test_src,
                     "scripts/slug.mjs": BROKEN + "export const shoutSlug = (s) => s.toUpperCase();\n"})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["tests/shout.test.mjs"], cache_dir=tmp_path / "nc")
    keys = ["tests/shout.test.mjs::" + i for i in ids]
    assert res.patched == dict.fromkeys(keys, "passed") and res.base == dict.fromkeys(keys, "failed")
    assert res.new_api == dict.fromkeys(keys, "shoutSlug") and res.repro == []


def _run_node_test(root: Path, files: list[str], timeout_s: int = 60):
    """The one call to the node runner: a second call site would trip the private-access ceiling."""
    return evidence._node_test(root, files, timeout_s)


@needs_node
def test_a_test_cannot_forge_another_files_result_by_name(tmp_path: Path, monkeypatch) -> None:
    """Results are keyed by the file node ran, so a test named like another file's test is still its own."""
    _write(tmp_path, {"package.json": PKG, "tests/a.test.mjs":
                      "import test from 'node:test';\ntest('tests/b.test.mjs::real', () => {});\n"})
    outcomes, _, _ = _run_node_test(tmp_path, ["tests/a.test.mjs"])
    assert outcomes == {"tests/a.test.mjs::tests/b.test.mjs::real": "passed"}


def test_node_test_refuses_a_path_that_leaves_the_repo(tmp_path: Path) -> None:
    """A patch's test path is untrusted: an absolute path, ``..``, or a symlink out of the repo must not be run."""
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.test.mjs"
    outside.write_text("import test from 'node:test';\ntest('x', () => {});\n", encoding="utf-8")
    (root / "escape.test.mjs").symlink_to(outside)
    (root / "inside.test.mjs").write_text("import test from 'node:test';\ntest('ok', () => {});\n", encoding="utf-8")
    for bad in ("/etc/passwd", "../outside.test.mjs", "escape.test.mjs", "inside.test.mjs/../../outside.test.mjs"):
        with pytest.raises(ValueError, match="escapes"):
            _run_node_test(root, [bad], 5)


@needs_node
def test_a_test_path_that_leaves_the_project_on_dev_does_not_abort_the_repro(tmp_path: Path, monkeypatch) -> None:
    """The patch replaces a symlink with a real test: that file gives no dev result, the others still prove the fix."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"web/package.json": PKG, "web/scripts/slug.mjs": BROKEN, "shared/old.test.mjs": "// old\n"})
    (base / "web/tests").mkdir()
    (base / "web/tests/old.test.mjs").symlink_to("../../shared/old.test.mjs")
    _write(patched, {"web/package.json": PKG, "web/scripts/slug.mjs": FIXED, "web/tests/slug.test.mjs": TEST,
                     "web/tests/old.test.mjs": "import test from 'node:test';\ntest('old', () => {});\n"})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["web/tests/old.test.mjs", "web/tests/slug.test.mjs"],
                              cache_dir=tmp_path / "nc")
    assert "web/tests/slug.test.mjs::joins words with a dash" in res.repro
    assert res.patched["web/tests/old.test.mjs::old"] == "passed" and "web/tests/old.test.mjs::old" not in res.base
    assert any("tests/old.test.mjs resolves outside its project on dev" in n for n in res.notes), res.notes


def test_the_node_test_flags_kept_from_the_projects_script() -> None:
    flags = evidence.node_test_flags
    assert flags("node --test tests/*.test.mjs") == []
    assert flags("node scripts/gen.mjs && CI=1 node --import tsx --test --test-reporter=spec 'test/**/*.test.ts'") \
        == ["--import", "tsx"]
    assert flags("node --experimental-strip-types --require=./setup.cjs --test --watch") \
        == ["--experimental-strip-types", "--require=./setup.cjs"]
    assert flags("node --test --test-name-pattern nope --test-reporter-destination=/etc/x") == []  # dropped
    for other in ("vitest run", "jest", "./run.sh", "node scripts/test.mjs", "mocha --test", "node 'unclosed", ""):
        assert flags(other) is None, other
    assert evidence.js_test_runner("vitest run") == "vitest"
    assert evidence.js_test_runner("node --test") == "node:test"
    assert evidence.js_test_runner("jest") == ""


def test_node_test_events_are_parsed_defensively(tmp_path: Path) -> None:
    """The run's tests can write to the report: junk lines and foreign shapes are ignored, never raised on."""
    f = str(tmp_path / "t" / "a.test.mjs")
    def ev(**k):
        return json.dumps({"file": f, "nesting": 0, **k})

    text = "\n".join([
        "not json", "[1, 2]", json.dumps({"t": "pass"}), ev(t="pass", name=5), ev(t="pass", name="x", nesting=-1),
        ev(t="pass", name="x", nesting=10**6), ev(t="boom", name="x"),
        ev(t="start", name="twice"), ev(t="pass", name="twice"),
        ev(t="start", name="twice"), ev(t="fail", name="twice", msg="AssertionError: 1 !== 2\n    at x"),
        ev(t="start", name="t/a.test.mjs"), ev(t="fail", name="t/a.test.mjs", msg="test failed"),  # the file itself
    ])
    outcomes, msgs = evidence.parse_node_test_events(text, tmp_path)
    assert outcomes == {"t/a.test.mjs::twice": "failed"}  # a repeated name keeps its worst outcome
    assert msgs == {"t/a.test.mjs::twice": "AssertionError: 1 !== 2"}


def test_an_inherited_node_test_failure_carries_the_message_behind_it(tmp_path: Path) -> None:
    """A parent takes its failing subtest's message and a cancelled test its failed parent's, never each
    other's: a cancelled subtest is not why its parent failed, nor a parent failed by subtests why one was."""
    f = str(tmp_path / "t" / "a.test.mjs")
    def ev(t: str, name: str, nesting: int = 0, **k):
        return json.dumps({"t": t, "file": f, "name": name, "nesting": nesting, **k})

    sub, cancelled = "subtestsFailed", "cancelledByParent"
    text = "\n".join([
        ev("start", "p"), ev("start", "todo", 1), ev("fail", "todo", 1, todo=True, msg="Error: not yet"),
        ev("start", "late", 1), ev("fail", "late", 1, ft=cancelled, msg="was cancelled"),
        ev("start", "c", 1), ev("fail", "c", 1, ft="testCodeFailure", msg="TypeError: m.f is not a function"),
        ev("fail", "p", ft=sub, msg="2 subtests failed"),
        ev("start", "s"), ev("start", "x", 1), ev("fail", "x", 1, ft=cancelled, msg="was cancelled"),
        ev("fail", "s", suite=True, ft="hookFailed", msg="ReferenceError: g is not defined"),
        ev("start", "q"), ev("start", "only", 1), ev("fail", "only", 1, ft=cancelled, msg="was cancelled"),
        ev("fail", "q", ft=sub, msg="1 subtest failed"),
        ev("fail", "orphan", 5, ft=cancelled, msg="was cancelled"), ev("fail", "alone", ft=sub, msg="none seen"),
    ])
    _, msgs = evidence.parse_node_test_events(text, tmp_path)
    k = "t/a.test.mjs::"
    assert msgs == {
        k + "p > late": "was cancelled", k + "p > c": "TypeError: m.f is not a function",
        k + "p": "TypeError: m.f is not a function",  # not the todo's, not the cancelled subtest's
        k + "s > x": "ReferenceError: g is not defined",
        k + "q > only": "was cancelled", k + "q": "1 subtest failed",  # nothing behind either: its own message
        k + "orphan": "was cancelled", k + "alone": "none seen",
    }


def test_a_test_named_for_a_symlink_loop_does_not_raise(tmp_path: Path) -> None:
    """The run may write the tree: a name or file that resolves through a link loop raised RuntimeError before
    Python 3.13, out of the parser and the request."""
    (tmp_path / "loop").symlink_to("loop")
    f = str(tmp_path / "t" / "a.test.mjs")
    text = "\n".join(json.dumps({"t": "pass", "nesting": 0, **k}) for k in (
        {"file": f, "name": "loop"}, {"file": str(tmp_path / "loop"), "name": "n"}))
    outcomes, _ = evidence.parse_node_test_events(text, tmp_path)
    assert outcomes["t/a.test.mjs::loop"] == "passed" and len(outcomes) == 2


def test_a_node_test_project_whose_install_fails_is_not_recorded_as_vitest(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "p", {"package.json": PKG, "tests/a.test.mjs": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("auditor.validate_node.ensure_node_modules", lambda root, cache: (None, "GET https://npm.private.example/x"))
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["tests/a.test.mjs"], cache_dir=tmp_path / "nc")
    assert not res.ran and res.tool == "node:test" and res.notes == [".: npm ci failed"]


def test_installer_output_stays_out_of_what_a_public_pr_shows(tmp_path: Path, monkeypatch) -> None:
    """A repro note goes into the pack's reason and a skip reason into the needs-human comment: both are posted."""
    from auditor import validate_node, validator

    _write(tmp_path / "t", {"svc/requirements.txt": "", "svc/tests/test_a.py": "def test_a():\n    pass\n",
                            "web/package.json": '{"scripts": {"typecheck": "tsc"}}', "web/a.ts": "export {}\n"})
    monkeypatch.setattr(validator, "ensure_test_venv",
                        lambda root, cache, extra=None: (None, "https://pypi.private.example/simple refused"))
    py = evidence.python_repro(tmp_path / "t", lambda: None, ["svc/tests/test_a.py"], cache_dir=tmp_path / "c")
    assert py.notes == ["svc: test env did not build"]
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(validate_node, "ensure_node_modules",
                        lambda root, cache: (None, "GET https://npm.private.example/x"))
    node = validate_node.validate_node_projects(tmp_path / "t", ["web/a.ts"], timeout_s=30, cache_dir=tmp_path / "nc",
                                                base_tree=None)
    assert node.unvalidated == ["web: npm ci failed, so its checks didn't run"]
    assert any("npm.private.example" in n for n in node.notes)  # still in the answer the agent reads


def test_a_runner_the_repro_cannot_read_is_noted(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "p", {"web/package.json": json.dumps({"scripts": {"test": "./run.sh"}}), "web/a.test.ts": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["web/a.test.ts"], cache_dir=tmp_path / "nc")
    assert not res.ran and "isn't vitest or node --test" in res.notes[0]


def test_the_node_test_command_is_read_as_the_shell_reads_it() -> None:
    """#839: `--test` after the script node runs is that script's; an operator may touch a word; the script's
    variables carry over, but only the allowed ones, and NODE_OPTIONS only through the options kept."""
    cmd = evidence.node_test_command
    assert cmd("node scripts/run.mjs --test") is None
    assert cmd("node --test;") == evidence.NodeTestCommand([], {})
    assert cmd("node --test&&echo ok") == evidence.NodeTestCommand([], {})
    assert cmd("node --test-reporter spec --test") == evidence.NodeTestCommand([], {})  # spec isn't a script
    assert cmd("NODE_ENV=test TZ=UTC LD_PRELOAD=/x.so PATH=/evil node --test") \
        == evidence.NodeTestCommand([], {"NODE_ENV": "test", "TZ": "UTC"})
    assert cmd("NODE_OPTIONS='--import tsx --inspect' node --test --no-warnings") \
        == evidence.NodeTestCommand(["--import", "tsx", "--no-warnings"], {})
    assert cmd("cross-env NODE_ENV=test node --test") == evidence.NodeTestCommand([], {"NODE_ENV": "test"})
    assert cmd("npm run build && env NODE_ENV=ci node --test") == evidence.NodeTestCommand([], {"NODE_ENV": "ci"})
    assert cmd("echo v#1 && node --test") == evidence.NodeTestCommand([], {})  # `#` inside a word isn't a comment
    assert cmd("node --disable-warning ExperimentalWarning --test") == evidence.NodeTestCommand([], {})


@needs_node
def test_a_test_defined_through_a_helper_is_keyed_to_the_file_run(tmp_path: Path, monkeypatch) -> None:
    """#839: node names a test by the file that called test(); the repro keys it to the test file it ran."""
    helper = ("import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
              "import { slug } from '../scripts/slug.mjs';\n"
              "export const slugCases = () => { test('joins words', () => { assert.equal(slug('a b'), 'a-b'); }); };\n")
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    _write(patched, {"package.json": PKG, "scripts/slug.mjs": FIXED, "tests/cases.mjs": helper,
                     "tests/slug.test.mjs": "import { slugCases } from './cases.mjs';\nslugCases();\n"})
    _no_install(monkeypatch, tmp_path)
    tests = ["tests/cases.mjs", "tests/slug.test.mjs"]
    res = evidence.node_repro(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "nc")
    assert res.repro == ["tests/slug.test.mjs::joins words"], (res.patched, res.notes)


@needs_node
def test_node_test_names_and_the_scripts_variables_reach_the_repro(tmp_path: Path, monkeypatch) -> None:
    """#839: test/slug.mjs isn't *.test.*, and NODE_ENV=test set by the script must be set for the run too."""
    pkg = json.dumps({"type": "module", "scripts": {"test": "NODE_ENV=test node --test test/"}})
    test = ("import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
            "import { slug } from '../scripts/slug.mjs';\n"
            "test('in test env', () => { assert.equal(process.env.NODE_ENV, 'test'); });\n"
            "test('joins words', () => { assert.equal(slug('a b'), 'a-b'); });\n")
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": pkg, "scripts/slug.mjs": BROKEN})
    _write(patched, {"package.json": pkg, "scripts/slug.mjs": FIXED, "test/slug.mjs": test})
    _no_install(monkeypatch, tmp_path)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["test/slug.mjs"], cache_dir=tmp_path / "nc")
    assert res.patched == {"test/slug.mjs::in test env": "passed", "test/slug.mjs::joins words": "passed"}, res.output
    assert res.repro == ["test/slug.mjs::joins words"]


def test_a_vitest_project_notes_a_test_file_vitest_would_not_run(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "p", {"package.json": json.dumps({"scripts": {"test": "vitest run"}}), "test/helpers.ts": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["test/helpers.ts"], cache_dir=tmp_path / "nc")
    assert not res.ran and "test/helpers.ts isn't a file vitest runs" in res.notes[0]


def test_a_browser_runner_behind_a_wrapper_is_named(tmp_path: Path, monkeypatch) -> None:
    """#839: herald's Bombadil tests run through ./run.sh; the note says what they are, not "isn't vitest"."""
    _write(tmp_path / "p", {"tests/bombadil/package.json": json.dumps({"scripts": {"test": "./run.sh"}}),
                            "tests/bombadil/run.sh": "#!/bin/sh\nexec node_modules/.bin/bombadil test spec.ts\n",
                            "tests/bombadil/spec.test.ts": "x",
                            "e2e/package.json": json.dumps({"scripts": {"test": "playwright test"}}),
                            "e2e/tests/a.spec.ts": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["tests/bombadil/spec.test.ts", "e2e/tests/a.spec.ts"],
                              cache_dir=tmp_path / "nc")
    assert not res.ran
    assert "e2e: its test script runs playwright browser tests, which the repro can't run (needs a waiver)" in res.notes
    assert any(n.startswith("tests/bombadil: its test script runs bombadil") for n in res.notes), res.notes
    # a runner named only in a comment isn't what the script runs
    _write(tmp_path / "m", {"package.json": json.dumps({"scripts": {"test": "./run-tests.sh"}}),
                            "run-tests.sh": "#!/bin/sh\n# TODO: move to playwright\nexec mocha\n", "a.test.js": "x"})
    res = evidence.node_repro(tmp_path / "m", lambda: None, ["a.test.js"], cache_dir=tmp_path / "nc")
    assert "isn't vitest or node --test" in res.notes[0], res.notes


def test_a_project_with_no_dependencies_needs_no_lockfile(tmp_path: Path) -> None:
    """#839: npm writes no lockfile for a project with no dependencies; it gets an empty node_modules."""
    from auditor import validate_cache, validate_node

    _write(tmp_path / "p", {"package.json": PKG})
    modules, err = validate_node.ensure_node_modules(tmp_path / "p", tmp_path / "nc")
    assert err == "" and modules is not None and modules.is_dir() and not any(modules.iterdir())
    assert validate_cache.is_cache_modules(modules)  # a confined run may read through its link
    _write(tmp_path / "q", {"package.json": json.dumps({"devDependencies": {"tsx": "^4"}})})
    modules, err = validate_node.ensure_node_modules(tmp_path / "q", tmp_path / "nc")
    assert modules is None and "no package-lock.json" in err
    _write(tmp_path / "w", {"package.json": json.dumps({"workspaces": ["packages/*"]})})
    modules, err = validate_node.ensure_node_modules(tmp_path / "w", tmp_path / "nc")
    assert modules is None and "no package-lock.json" in err  # its packages' deps still need a lockfile


@needs_node
def test_a_helpers_test_inside_the_files_suite_keeps_the_suite_name(tmp_path: Path, monkeypatch) -> None:
    """#839: a test a helper defines inside the test file's describe() sits under that suite."""
    helper = ("import test from 'node:test';\nimport assert from 'node:assert/strict';\n"
              "import { slug } from '../scripts/slug.mjs';\n"
              "export const slugCases = () => { test('joins words', () => { assert.equal(slug('a b'), 'a-b'); }); };\n")
    suite = ("import { describe } from 'node:test';\nimport { slugCases } from './cases.mjs';\n"
             "describe('slug', () => { slugCases(); });\n")
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {"package.json": PKG, "scripts/slug.mjs": BROKEN})
    _write(patched, {"package.json": PKG, "scripts/slug.mjs": FIXED, "tests/cases.mjs": helper,
                     "tests/slug.test.mjs": suite, "tests/__tests__/data.json": "{}"})
    _no_install(monkeypatch, tmp_path)
    tests = ["tests/cases.mjs", "tests/slug.test.mjs", "tests/__tests__/data.json"]
    res = evidence.node_repro(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "nc")
    assert res.repro == ["tests/slug.test.mjs::slug > joins words"], (res.patched, res.notes)
