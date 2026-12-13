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
def test_a_test_cannot_forge_another_files_result_by_name(tmp_path: Path, monkeypatch) -> None:
    """Results are keyed by the file node ran, so a test named like another file's test is still its own."""
    _write(tmp_path, {"package.json": PKG, "tests/a.test.mjs":
                      "import test from 'node:test';\ntest('tests/b.test.mjs::real', () => {});\n"})
    outcomes, _, _ = evidence._node_test(tmp_path, ["tests/a.test.mjs"], 60)
    assert outcomes == {"tests/a.test.mjs::tests/b.test.mjs::real": "passed"}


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


def test_a_runner_the_repro_cannot_read_is_noted(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "p", {"web/package.json": json.dumps({"scripts": {"test": "./run.sh"}}), "web/a.test.ts": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["web/a.test.ts"], cache_dir=tmp_path / "nc")
    assert not res.ran and "isn't vitest or node --test" in res.notes[0]
