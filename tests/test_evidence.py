"""Evidence bar (#58): a pass resolves a pack only with proof that fits it; otherwise unverified."""
from __future__ import annotations

import difflib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import evidence, validator
from auditor.evidence import ReproResult, classify_changes, decide
from tests.toy_env import toy_python
from tests.api_config import patch_api_config


def _client() -> TestClient:
    """The API, imported by the first test that calls it: this module is a conftest plugin, so an import above would
    cost every pytest run, and every ``-n`` worker, the whole API (over a second)."""
    from auditor.api_app import app

    return TestClient(app)


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.fixture
def host_python(monkeypatch):
    """Use this interpreter (it has pytest) instead of building per-project venvs."""
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache_dir, extra=None: (toy_python(), ""))


BUG = {"kind": "nightly", "narrative": {"finding_type": "bug"}}
LEGACY = {"kind": "nightly", "narrative": {}}  # packs from before finding_type was stored
CONTRACT = {"kind": "nightly", "narrative": {"finding_type": "contract"}}
ARCH = {"kind": "architecture", "narrative": {}}


# ── classifying ──────────────────────────────────────────────────────────────

def test_classify_changes() -> None:
    ch = classify_changes([
        "svc/app/calc.py", "svc/tests/test_calc.py", "svc/tests/data/case.json", "svc/conftest.py",
        "README.md", "deploy/compose.yaml", "web/src/lib/api.ts", "web/src/lib/api.test.ts",
        "web/src/__tests__/x.tsx", "pkg/thing_test.py", "Dockerfile", "web/src/app.css",
    ])
    assert ch["code"] == ["svc/app/calc.py", "web/src/lib/api.ts", "web/src/app.css"]
    assert ch["non_code"] == ["README.md", "deploy/compose.yaml", "Dockerfile"]
    assert set(ch["tests"]) == {"svc/tests/test_calc.py", "svc/tests/data/case.json", "svc/conftest.py",
                                "web/src/lib/api.test.ts", "web/src/__tests__/x.tsx", "pkg/thing_test.py"}


def test_needs_repro() -> None:
    assert evidence.needs_repro(BUG) and evidence.needs_repro(LEGACY)
    assert evidence.needs_repro({"kind": "diff_audit", "narrative": {"finding_type": "security"}})
    assert not evidence.needs_repro(CONTRACT) and not evidence.needs_repro(ARCH)


# ── deciding ─────────────────────────────────────────────────────────────────

def _repro(patched: dict[str, str], base: dict[str, str], notes: list[str] | None = None) -> ReproResult:
    return ReproResult(tool="pytest", patched=patched, base=base, notes=notes or [])


CODE_AND_TEST = ["svc/app/calc.py", "svc/tests/test_calc.py"]


@pytest.mark.parametrize("pack,tool,changed,repro,waiver,status,kind", [
    # bug packs need a test that fails on dev and passes with the fix
    (BUG, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "failed"}), "", "resolved", "repro"),
    (LEGACY, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "failed"}), "", "resolved", "repro"),
    (BUG, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "passed"}), "", "unverified", "none"),
    (BUG, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "error"}), "", "unverified", "none"),
    (BUG, "pytest", CODE_AND_TEST, _repro({}, {}, ["env did not build"]), "", "unverified", "none"),
    (BUG, "pytest", ["svc/app/calc.py"], None, "", "unverified", "none"),            # no test at all
    (BUG, "lint_only", ["svc/app/calc.py"], None, "needs a GPU and a live ComfyUI to exercise", "resolved", "waiver"),
    (BUG, "pytest", ["svc/app/calc.py"], None, "too short", "unverified", "none"),
    # docs/config-only resolves a pack that needs no repro; a bug pack still needs one
    (BUG, "lint_only", ["README.md", "deploy/compose.yaml"], None, "", "unverified", "none"),
    (CONTRACT, "lint_only", ["README.md", "deploy/compose.yaml"], None, "", "resolved", "non_code"),
    (BUG, "pytest", ["svc/tests/test_calc.py"], None, "", "unverified", "none"),
    (BUG, "lint_only", ["svc/tests/test_calc.py"], None, "", "unverified", "none"),
    # other packs: tests (or npm checks) must have run; lint alone isn't enough
    (CONTRACT, "pytest", ["svc/app/calc.py"], None, "", "resolved", "tests"),
    (ARCH, "pytest+npm_checks", ["svc/app/calc.py"], None, "", "resolved", "tests"),
    (CONTRACT, "lint_only", ["svc/app/calc.py"], None, "", "unverified", "none"),
    (CONTRACT, "node_check", ["web/a.js"], None, "", "unverified", "none"),
])
def test_decide(pack, tool, changed, repro, waiver, status, kind) -> None:
    d = decide(pack, tool=tool, changed=changed, repro=repro, waiver=waiver, base_sha="abc")
    assert (d.status, d.kind) == (status, kind), d.reason
    assert d.evidence["kind"] == kind and d.evidence["base_sha"] == "abc" and d.reason
    if repro is not None:
        assert d.evidence["repro"]["repro"] == repro.repro and "output_sha256" in d.evidence["repro"]


WAIVED = "validate_patch can't read this runner, so the both-trees run was done by hand"


@pytest.mark.parametrize("pack,tool,changed,repro,kind", [
    # one waiver over a multi-pack patch, or one passed to be safe: each pack keeps the evidence its run shows
    (BUG, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "failed"}), "repro"),
    (BUG, "lint_only", ["README.md"], None, "waiver"),
    (CONTRACT, "pytest", ["svc/tests/test_calc.py"], None, "test_only"),
    (CONTRACT, "pytest", ["svc/app/calc.py"], None, "tests"),
    # and the waiver still stands in where the run shows nothing
    (BUG, "pytest", CODE_AND_TEST, _repro({"t::a": "passed"}, {"t::a": "passed"}), "waiver"),
    (BUG, "pytest", ["svc/tests/test_calc.py"], None, "waiver"),
    (CONTRACT, "lint_only", ["svc/app/calc.py"], None, "waiver"),
])
def test_a_waiver_is_the_last_resort(pack, tool, changed, repro, kind) -> None:
    d = decide(pack, tool=tool, changed=changed, repro=repro, waiver=WAIVED, tests={"passed": 2})
    assert (d.status, d.kind) == ("resolved", kind), d.reason
    if kind == "waiver":
        assert d.evidence["waiver"] == WAIVED and "waiver_unused" not in d.evidence
    else:  # not counted as waived, and the text is not lost
        assert d.evidence["waiver_unused"] == WAIVED and "waiver" not in d.evidence
        assert d.evidence == {**decide(pack, tool=tool, changed=changed, repro=repro, tests={"passed": 2}).evidence,
                              "waiver_unused": WAIVED}


def test_a_short_waiver_beside_real_evidence_does_not_cost_the_pack_its_resolution() -> None:
    d = decide(BUG, tool="pytest", changed=CODE_AND_TEST, repro=_repro({"t::a": "passed"}, {"t::a": "failed"}),
               waiver="too short")
    assert (d.status, d.kind) == ("resolved", "repro")
    assert decide(BUG, tool="pytest", changed=["svc/app/calc.py"], repro=None, waiver="too short").status == "unverified"


def test_a_waiver_never_gets_a_structure_or_reland_hold_past_its_own_check() -> None:
    """Judging without the waiver first must not open a way round the two holds that precede it."""
    cycle = {"kind": "module_cycle", "narrative": {"finding_type": "architecture"}}
    still = decide(cycle, tool="pytest", changed=["svc/app/calc.py"], repro=None, waiver=WAIVED,
                   structure={"gone": False, "reason": "a and b are still in a cycle"}, tests={"passed": 2})
    assert (still.status, still.kind) == ("unverified", "none")
    relanded = decide(CONTRACT, tool="pytest", changed=["svc/app/calc.py"], repro=None, waiver=WAIVED,
                      tests={"passed": 2}, relands=[{"sha": "abcdef012345", "subject": "Revert x", "lines": 3}])
    assert (relanded.status, relanded.kind) == ("unverified", "none")


def test_a_test_alone_never_fixes_a_bug_pack_that_cites_code() -> None:  # 7559154a60
    tests = {"passed": 3, "failed": 0}
    d = decide(_pack_at("/m/svc/app/calc.py"), tool="pytest", changed=["svc/tests/test_calc.py"], repro=None,
               tests=tests)
    assert (d.status, d.kind) == ("unverified", "none") and "calc.py" in d.reason and "base_ref" in d.reason
    security = {**_pack_at("/m/svc/app/calc.py"), "narrative": {"finding_type": "security"}}
    assert decide(security, tool="pytest", changed=["svc/tests/test_calc.py"], repro=None, tests=tests).status \
        == "unverified"
    # a pack that needs no repro still has the test-only bar; a bug pack that cites no file does not
    contract = {**_pack_at("/m/svc/app/calc.py"), "narrative": {"finding_type": "contract"}}
    assert decide(contract, tool="pytest", changed=["svc/tests/test_calc.py"], repro=None, tests=tests).kind \
        == "test_only"
    bare = decide(BUG, tool="pytest", changed=["svc/tests/test_calc.py"], repro=None, tests=tests)
    assert (bare.status, bare.kind) == ("unverified", "none") and "cites no code" in bare.reason
    # a claimed repro on test files alone still is not one: those files are copied onto dev
    claimed = decide(BUG, tool="pytest", changed=["svc/tests/test_calc.py"],
                     repro=_repro({"t::a": "passed"}, {"t::a": "failed"}), tests=tests)
    assert claimed.status == "unverified" and "cites no code" in claimed.reason
    # config (or other non-code) plus a test that fails on dev and passes with the fix does resolve;
    # the same config change with a test that passes on dev does not
    proven = decide(BUG, tool="pytest", changed=["deploy/compose.yaml", "svc/tests/test_calc.py"],
                    repro=_repro({"t::a": "passed"}, {"t::a": "failed"}), tests=tests)
    assert (proven.status, proven.kind) == ("resolved", "repro")
    unproven = decide(BUG, tool="pytest", changed=["deploy/compose.yaml", "svc/tests/test_calc.py"],
                      repro=_repro({"t::a": "passed"}, {"t::a": "passed"}), tests=tests)
    assert unproven.status == "unverified" and "cites no code" in unproven.reason
    # a pack citing code is not fixed by config or docs plus a test, even one that fails on dev
    cites_code = decide(_pack_at("/m/svc/app/calc.py"), tool="pytest",
                        changed=["README.md", "svc/tests/test_calc.py"],
                        repro=_repro({"t::a": "passed"}, {"t::a": "failed"}), tests=tests)
    assert cites_code.status == "unverified" and "changes only tests" in cites_code.reason
    # a waiver still stands in, as for any code pack
    assert decide(_pack_at("/m/svc/app/calc.py"), tool="pytest", changed=["svc/tests/test_calc.py"], repro=None,
                  waiver="the fix landed in 1234abc; this pins it with a test").kind == "waiver"


@pytest.mark.parametrize("tool", ["pytest+lint_only", "lint_only+npm_checks"])
def test_a_project_that_got_lint_alone_is_not_covered_by_another_ones_tests(tool: str) -> None:  # 9780232f5b
    assert not evidence.tests_ran(tool)
    d = decide(CONTRACT, tool=tool, changed=["svc/app/calc.py", "web/src/a.ts"], repro=None)
    assert (d.status, d.kind) == ("unverified", "none")


def test_a_bug_pack_whose_tests_never_loaded_names_the_cause_too() -> None:
    d = decide(BUG, tool="lint_only", changed=CODE_AND_TEST, repro=_repro({}, {}, ["no results on the patched tree"]),
               lint_only_why=["svc: the env lacks PIL"])
    assert d.status == "unverified" and d.reason.endswith("patched tree: svc: the env lacks PIL"), d.reason


@pytest.mark.parametrize("cited,changed", [
    ("/m/svc/tests/test_calc.py", ["svc/tests/test_calc.py"]),  # the pack cites the test
    ("", ["svc/tests/test_calc.py"]),  # a test-only change
    ("/m/svc/app/calc.py", ["svc/app/calc.py"]),
])
def test_a_lint_only_reason_names_what_stopped_the_tests(cited: str, changed: list[str]) -> None:
    """argus-realms #130 to #155 said only "lint only": a person had to rebuild the env to learn it lacked Pillow."""
    why = [".: the env lacks PIL, fastapi"]
    pack = _pack_at(cited, "contract") if cited else CONTRACT
    d = decide(pack, tool="lint_only", changed=changed, repro=None, lint_only_why=why)
    assert d.status == "unverified" and d.reason.endswith(why[0]), d.reason


@pytest.mark.parametrize("changed", [["svc/app/calc.py", "web/src/a.ts", "svc/tests/test_calc.py"],
                                     ["deploy/compose.yaml", "svc/tests/test_calc.py"]])
def test_a_test_failing_on_dev_proves_a_pack_that_needs_no_repro(changed: list[str]) -> None:  # #1032
    """A contract or routing fix whose test fails on dev and passes patched is proven, even where a touched
    project got lint alone: the repro, not the patched run, is the evidence. One passing on dev proves nothing."""
    fails_on_dev = _repro({"t::a": "passed"}, {"t::a": "failed"})
    d = decide(CONTRACT, tool="pytest+lint_only", changed=changed, repro=fails_on_dev)
    assert (d.status, d.kind) == ("resolved", "repro"), d.reason
    assert d.evidence["repro"]["repro"] == ["t::a"] and not d.evidence["needs_repro"]
    passes_on_dev = decide(CONTRACT, tool="pytest+lint_only", changed=changed,
                           repro=_repro({"t::a": "passed"}, {"t::a": "passed"}))
    assert (passes_on_dev.status, passes_on_dev.kind) == ("unverified", "none")
    # a test that fails on dev only for a name the patch adds still shows new code, not the fix
    new_api = ReproResult(tool="pytest", patched={"t::a": "passed"}, base={"t::a": "failed"}, new_api={"t::a": "f"})
    assert decide(CONTRACT, tool="pytest+lint_only", changed=changed, repro=new_api).status == "unverified"


def test_a_contract_pack_citing_code_is_not_proven_by_a_docs_edit_and_a_test() -> None:
    """A docs or config edit plus a test that reads it, failing on dev, would "repro" a fix to code the patch never
    touched. Only a pack that cites no code (or cites the config) is proven that way."""
    fails_on_dev = _repro({"t::a": "passed"}, {"t::a": "failed"})
    cites_code = decide(_pack_at("/m/edge/routes.py", "contract"), tool="pytest+lint_only",
                        changed=["edge/NOTES.md", "svc/tests/test_edge.py"], repro=fails_on_dev)
    assert (cites_code.status, cites_code.kind) == ("unverified", "none"), cites_code.reason
    cites_config = decide(_pack_at("/m/deploy/compose.yaml", "contract"), tool="pytest+lint_only",
                          changed=["deploy/compose.yaml", "svc/tests/test_edge.py"], repro=fails_on_dev)
    assert (cites_config.status, cites_config.kind) == ("resolved", "repro"), cites_config.reason


def test_a_repro_that_does_not_count_says_why_for_any_pack() -> None:
    """The run only shows tests that aren't this pack's: say so, as for a bug pack, not "only lint ran"."""
    scoped = ReproResult(tool="pytest", scoped_out=["svc/tests/test_other.py::t"])
    for pack in (BUG, CONTRACT):
        d = decide(pack, tool="pytest+lint_only", changed=CODE_AND_TEST, repro=scoped)
        assert d.status == "unverified" and "pack_tests" in d.reason, d.reason


def test_proves_a_bug_is_a_bug_packs_repro_only() -> None:
    """What the prompt gate's retention set, fixer_eval and the fidelity queue read as a bug a test proved."""
    assert evidence.proves_a_bug({"kind": "repro", "needs_repro": True})
    assert evidence.proves_a_bug({"kind": "repro"})  # recorded before needs_repro was: only bug packs had one
    assert not evidence.proves_a_bug({"kind": "repro", "needs_repro": False})
    assert not evidence.proves_a_bug({"kind": "tests", "needs_repro": True}) and not evidence.proves_a_bug(None)
    from auditor import repro_fidelity
    from types import SimpleNamespace
    assert not repro_fidelity.is_repro(SimpleNamespace(status="resolved",
                                                       evidence={"kind": "repro", "needs_repro": False}))
    assert repro_fidelity.is_repro(SimpleNamespace(status="resolved", evidence={"kind": "repro", "needs_repro": True}))


def test_unverified_reasons_say_what_to_do() -> None:
    no_test = decide(BUG, tool="pytest", changed=["svc/app/calc.py"], repro=None)
    assert "add one that fails on dev" in no_test.reason
    passes_on_dev = decide(BUG, tool="pytest", changed=CODE_AND_TEST,
                           repro=_repro({"t::a": "passed"}, {"t::a": "passed"}))
    assert "make a test fail without the fix" in passes_on_dev.reason


# ── parsing ──────────────────────────────────────────────────────────────────

def test_parse_pytest_outcomes() -> None:
    out = ("PASSED tests/test_a.py::test_one\nFAILED tests/test_a.py::test_two - assert 1 == 2\n"
           "ERROR tests/test_b.py - ImportError: cannot import name 'x'\nSKIPPED [1] tests/test_c.py:3: no\n"
           "ERROR tests/test_a.py::test_three - fixture 'db' not found\n")
    assert evidence.parse_pytest_outcomes(out) == {
        "tests/test_a.py::test_one": "passed", "tests/test_a.py::test_two": "failed",
        "tests/test_a.py::test_three": "error"}


def test_parse_vitest_json(tmp_path: Path) -> None:
    data = {"testResults": [{"name": str(tmp_path / "src/a.test.ts"), "assertionResults": [
        {"fullName": "api parses ids", "status": "passed"}, {"fullName": "api rejects", "status": "failed"},
        {"title": "todo", "status": "pending"}]}]}
    assert evidence.parse_vitest_json(data, tmp_path) == {
        "src/a.test.ts::api parses ids": "passed", "src/a.test.ts::api rejects": "failed",
        "src/a.test.ts::todo": "skipped"}


def test_parse_vitest_json_duplicate_names_keep_the_worst_outcome(tmp_path: Path) -> None:
    data = {"testResults": [{"name": str(tmp_path / "a.test.ts"), "assertionResults": [
        {"fullName": "dup", "status": "failed"}, {"fullName": "dup", "status": "passed"},
        {"fullName": "skip", "status": "passed"}, {"fullName": "skip", "status": "pending"},
        {"status": "failed"}, {"status": "passed"}]}]}
    assert evidence.parse_vitest_json(data, tmp_path) == {
        "a.test.ts::dup": "failed", "a.test.ts::skip": "skipped", "a.test.ts::#4": "failed",
        "a.test.ts::#5": "passed"}


def test_copy_into_never_leaves_either_tree(tmp_path: Path) -> None:
    src, dst, host = tmp_path / "src", tmp_path / "out" / "dst", tmp_path / "host"
    for d in (src, dst, host):
        d.mkdir(parents=True)
    (host / "secret.txt").write_text("host secret")
    (host / "victim.txt").write_text("untouched")
    (src / "ok.py").write_text("ok")
    (src / "leak.txt").symlink_to(host / "secret.txt")  # a symlink committed in the audited repo
    (src / "victim.txt").write_text("overwritten")
    (dst / "victim.txt").symlink_to(host / "victim.txt")  # base tree symlink pointing at a host file
    evidence._copy_into(src, dst, ["ok.py", "leak.txt", "victim.txt"])
    assert (dst / "ok.py").read_text() == "ok"
    assert not (dst / "leak.txt").exists()
    assert (host / "victim.txt").read_text() == "untouched"
    evidence._copy_into(src, dst, ["../host/secret.txt"])  # read from tmp/host, would write to tmp/out/host
    assert not (tmp_path / "out" / "host").exists()
    evidence._copy_into(src, dst, [str(host / "secret.txt")])  # absolute: must not touch the host at all
    assert sorted(p.name for p in host.iterdir()) == ["secret.txt", "victim.txt"]


# ── running on real trees ────────────────────────────────────────────────────

BASE_FILES = {
    "svc/requirements.txt": "",
    "svc/app/__init__.py": "",
    "svc/app/calc.py": "def add(a, b):\n    return a - b  # bug\n",
    "svc/tests/test_existing.py": "def test_nothing():\n    assert True\n",
}


def _trees(tmp_path: Path, patched_files: dict[str, str]) -> tuple[Path, Path]:
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, BASE_FILES)
    _write(patched, {**BASE_FILES, **patched_files})
    return base, patched


def _fresh(base: Path, tmp_path: Path):
    """Each call gets its own fresh copy of the dev tree, like the endpoint's repro tree."""
    import itertools
    import shutil

    counter = itertools.count()

    def make() -> Path:
        target = tmp_path / f"repro_base_{next(counter)}"
        shutil.copytree(base, target)
        return target
    return make


def test_fresh_gives_each_call_its_own_clean_tree(tmp_path: Path) -> None:
    base = tmp_path / "dev"
    _write(base, {"a.txt": "dev\n"})
    make = _fresh(base, tmp_path)
    first = make()
    (first / "a.txt").write_text("dirtied\n")
    second = make()
    assert second != first
    assert (second / "a.txt").read_text() == "dev\n"


def test_python_repro_finds_the_failing_then_passing_test(tmp_path: Path, host_python) -> None:
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n\n"
                                  "def test_zero():\n    assert add(0, 0) == 0\n",
    })
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_calc.py"], cache_dir=tmp_path / "c")
    assert res.repro == ["svc/tests/test_calc.py::test_add"]  # test_zero passes on dev too: no proof
    assert res.patched["svc/tests/test_calc.py::test_zero"] == "passed" == res.base["svc/tests/test_calc.py::test_zero"]
    assert (base / "svc/tests/test_calc.py").exists() is False  # the shared dev tree is untouched


def test_test_fixture_is_copied_so_dev_fails_only_for_the_bug(tmp_path: Path, host_python) -> None:
    """The implementation is fine on dev; the new test needs its data file. If the data file
    weren't copied, dev would fail and fake a reproduction."""
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/data/case.json": '{"a": 2, "b": 3, "sum": 5}',
        "svc/tests/test_case.py": "import json, pathlib\nfrom app.calc import add\n\ndef test_case():\n"
                                  "    c = json.loads((pathlib.Path(__file__).parent / 'data/case.json').read_text())\n"
                                  "    assert add(c['a'], c['b']) - c['a'] == c['b'] or True\n",
    })
    tests = ["svc/tests/data/case.json", "svc/tests/test_case.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "c")
    assert res.base == {"svc/tests/test_case.py::test_case": "passed"} and res.repro == []


def test_test_importing_new_code_proves_nothing(tmp_path: Path, host_python) -> None:
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n\ndef add3(a, b, c):\n    return a + b + c\n",
        "svc/tests/test_add3.py": "from app.calc import add3\n\ndef test_add3():\n    assert add3(1, 2, 3) == 6\n",
    })
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_add3.py"], cache_dir=tmp_path / "c")
    assert res.repro == [] and res.patched == {"svc/tests/test_add3.py::test_add3": "passed"}
    (note,) = [n for n in res.notes if "couldn't be collected on dev" in n]
    assert "likely imports something the patch adds" in note and "cannot import name 'add3'" in note


def test_a_dev_run_that_never_collected_says_why_not_that_the_patch_adds_something(tmp_path: Path, host_python) -> None:
    """#990: the test imports only what dev has, and dev's own conftest is what fails. The note used to guess at a
    missing import, so the agent went looking in the wrong place and waived the evidence."""
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
    })
    (base / "svc/conftest.py").write_text("raise RuntimeError('no settings file')\n")
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_calc.py"], cache_dir=tmp_path / "c")
    assert res.repro == []
    (note,) = [n for n in res.notes if "couldn't be collected on dev" in n]
    assert "no settings file" in note and "likely imports" not in note


def test_each_file_that_gave_no_result_on_dev_gets_its_own_error(tmp_path: Path, host_python) -> None:
    """pytest lists a failed import as a bare ``ERROR <file>``: each note quotes its own file's error, and a file
    that imports fine still runs."""
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n\ndef add3():\n    pass\n\ndef add4():\n    pass\n",
        "svc/tests/test_add3.py": "from app.calc import add3\n\ndef test_add3():\n    add3()\n",
        "svc/tests/test_add4.py": "from app.calc import add4\n\ndef test_add4():\n    add4()\n",
        "svc/tests/test_plain.py": "def test_plain():\n    pass\n",
    })
    files = [f"svc/tests/test_{n}.py" for n in ("add3", "add4", "plain")]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), files, cache_dir=tmp_path / "c")
    assert res.repro == []
    add3, add4 = (n for n in res.notes if "couldn't be collected on dev" in n)
    assert "pytest said: ImportError: cannot import name 'add3'" in add3 and "likely imports" in add3
    assert "pytest said: ImportError: cannot import name 'add4'" in add4 and "likely imports" in add4
    assert res.base == {"svc/tests/test_plain.py::test_plain": "passed"}


def test_a_file_using_new_code_does_not_stop_another_files_repro(tmp_path: Path, host_python) -> None:
    """#990: the patch adds a helper with a test that imports it, and a second test that reaches the bug through code
    dev already has. pytest stopped the whole dev run at the first file's import error, so the second gave no result
    there either and the fix needed a waiver."""
    base, patched = _trees(tmp_path, {
        "svc/app/refs.py": "def check(ref):\n    if ref.startswith('-'):\n        raise ValueError(ref)\n    return ref\n\n"
                           "def diff(ref):\n    return ['git', 'diff', check(ref)]\n",
        "svc/tests/test_check.py": "from app.refs import check\n\ndef test_check():\n    assert check('dev') == 'dev'\n",
        "svc/tests/test_diff.py": "import pytest\nfrom app.refs import diff\n\ndef test_option_refused():\n"
                                  "    with pytest.raises(ValueError):\n        diff('--output=/tmp/x')\n",
    })
    (base / "svc/app/refs.py").write_text("def diff(ref):\n    return ['git', 'diff', ref]\n")
    files = ["svc/tests/test_check.py", "svc/tests/test_diff.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), files, cache_dir=tmp_path / "c")
    assert res.repro == ["svc/tests/test_diff.py::test_option_refused"]
    (note,) = [n for n in res.notes if "couldn't be collected on dev" in n]
    assert "test_check.py" in note and "cannot import name 'check'" in note


def test_a_file_with_no_result_on_dev_is_not_blamed_on_another_files_error(tmp_path: Path, host_python) -> None:
    """The dev run goes on past a file that doesn't import, so that file's error is no reason for another file's
    missing result: a file whose tests are all skipped on dev says so."""
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n\ndef add3():\n    pass\n",
        "svc/tests/test_add3.py": "from app.calc import add3\n\ndef test_add3():\n    add3()\n",
        "svc/tests/test_skips.py": "import pytest\nfrom app import calc\n\n"
                                   "@pytest.mark.skipif(not hasattr(calc, 'add3'), reason='needs add3')\n"
                                   "def test_skips():\n    pass\n",
    })
    files = ["svc/tests/test_add3.py", "svc/tests/test_skips.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), files, cache_dir=tmp_path / "c")
    (skips,) = [n for n in res.notes if "test_skips.py couldn't be collected on dev" in n]
    assert "skipped: needs add3" in skips and "add3'" not in skips and "likely imports" not in skips


def test_a_file_broken_on_the_patched_tree_too_is_not_blamed_on_dev(tmp_path: Path, host_python) -> None:
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
        "svc/tests/test_calc.py": "from app.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        "svc/tests/test_broken.py": "import foo_missing\n\ndef test_x():\n    pass\n",
    })
    files = ["svc/tests/test_calc.py", "svc/tests/test_broken.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), files, cache_dir=tmp_path / "c")
    assert res.repro == ["svc/tests/test_calc.py::test_add"]
    (note,) = [n for n in res.notes if "test_broken.py" in n]
    assert "no result on the patched tree either" in note and "foo_missing" in note


def test_dev_compares_only_the_files_it_imports_on_both_trees(tmp_path: Path, host_python) -> None:
    """A file that doesn't import on dev may have set things up at import time on the patched tree (here an env var)
    that a sibling's test leans on. Run with it on one tree and without it on the other, the sibling would fail on
    dev for that, not for the bug, and fake a repro."""
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b):\n    return a + b\n\ndef add3():\n    pass\n",
        "svc/tests/test_a_setup.py": "from app.calc import add3\nimport os\nos.environ['APP_MODE'] = 'test'\n\n"
                                     "def test_add3():\n    add3()\n",
        "svc/tests/test_b_mode.py": "import os\n\ndef test_mode():\n    assert os.environ.get('APP_MODE') == 'test'\n",
    })
    files = ["svc/tests/test_a_setup.py", "svc/tests/test_b_mode.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), files, cache_dir=tmp_path / "c")
    assert res.repro == []
    assert res.patched["svc/tests/test_b_mode.py::test_mode"] == "failed"  # without its sibling, as on dev


@pytest.mark.parametrize(("output", "want"), [
    ("ERROR tests/test_a.py - ImportError: cannot import name 'x' from 'm'\n", "ImportError: cannot import name 'x' from 'm'"),
    ("ERROR tests/test_b.py - SyntaxError: bad\nE   SyntaxError: bad\n", "tests/test_b.py: SyntaxError: bad"),  # only another file named
    ("ERROR: file or directory not found: tests/test_a.py\n", "ERROR: file or directory not found: tests/test_a.py"),
    (None, "timed out after 120s"),
    ("no tests ran in 0.01s\n", "none of its tests gave a result"),
])
def test_why_a_file_gave_no_result_is_in_pytests_own_words(tmp_path: Path, host_python, monkeypatch, output: str | None,
                                                           want: str) -> None:
    base, patched = _trees(tmp_path, {"svc/tests/test_a.py": "def test_a():\n    pass\n"})

    def run(cmd: list[str], *, cwd: Path, timeout: int, **_: object) -> subprocess.CompletedProcess[str]:
        if Path(cwd).is_relative_to(patched.resolve()):
            return subprocess.CompletedProcess(cmd, 0, "PASSED tests/test_a.py::test_a\n", "")
        if output is None:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 2, output, "")

    monkeypatch.setattr(evidence, "proc_run", run)
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_a.py"], cache_dir=tmp_path / "c")
    assert res.patched == {"svc/tests/test_a.py::test_a": "passed"} and res.repro == []
    (note,) = [n for n in res.notes if "couldn't be collected on dev" in n]
    assert note.partition(". pytest said: ")[2] == want


ADD3 = "def add(a, b):\n    return a + b\n\ndef add3(a, b, c):\n    return a + b + c\n"


@pytest.mark.parametrize("test_src, name", [
    ("def test_t():\n    from app.calc import add3\n    assert add3(1, 2, 3) == 6\n", "add3"),
    ("from app import calc\n\ndef test_t():\n    assert calc.add3(1, 2, 3) == 6\n", "add3"),
    ("from app.calc import *  # noqa: F403\n\ndef test_t():\n    assert add3(1, 2, 3) == 6  # noqa: F405\n", "add3"),
    ("def test_t():\n    import app.extra\n    assert app.extra.ONE == 1\n", "extra"),
])
def test_a_test_reaching_new_code_from_its_body_proves_nothing(tmp_path: Path, host_python, test_src, name) -> None:
    """The collection-error rule moved one line down: the test imports or calls what the patch adds from inside
    its body, so it is collected on dev and fails there with a missing name. That is new code, not the bug."""
    base, patched = _trees(tmp_path, {"svc/app/calc.py": ADD3, "svc/app/extra.py": "ONE = 1\n",
                                      "svc/tests/test_new.py": test_src})
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_new.py"], cache_dir=tmp_path / "c")
    tid = "svc/tests/test_new.py::test_t"
    assert res.base[tid] == "failed" and res.patched[tid] == "passed"
    assert res.repro == [] and res.new_api == {tid: name}
    assert any(f"use {name}, which the patch adds" in n for n in res.notes)


def test_a_new_keyword_argument_is_new_api(tmp_path: Path, host_python) -> None:
    base, patched = _trees(tmp_path, {
        "svc/app/calc.py": "def add(a, b, strict_mode=False):\n    return a + b\n",
        "svc/tests/test_kw.py": "from app.calc import add\n\ndef test_kw():\n    assert add(2, 3, strict_mode=True) == 5\n",
    })
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_kw.py"], cache_dir=tmp_path / "c")
    assert res.repro == [] and res.new_api == {"svc/tests/test_kw.py::test_kw": "strict_mode"}


@pytest.mark.parametrize("dev_src, fixed_src, test_src", [
    # an attribute only set on one branch: dev's code already names it, so the AttributeError is the bug
    ("class R:\n    pass\n\ndef make(flag):\n    r = R()\n    if flag:\n        r.value = 1\n    return r\n",
     "class R:\n    pass\n\ndef make(flag):\n    r = R()\n    r.value = 1 if flag else 0\n    return r\n",
     "from app.calc import make\n\ndef test_t():\n    assert make(False).value == 0\n"),
    # the fix adds the helper its caller already calls: the NameError is the bug
    ("def total(xs):\n    return helper(xs)  # noqa: F821\n",
     "def helper(xs):\n    return sum(xs)\n\ndef total(xs):\n    return helper(xs)\n",
     "from app.calc import total\n\ndef test_t():\n    assert total([1, 2]) == 3\n"),
])
def test_a_missing_name_dev_already_uses_is_still_a_repro(tmp_path: Path, host_python, dev_src, fixed_src,
                                                          test_src) -> None:
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {**BASE_FILES, "svc/app/calc.py": dev_src})
    _write(patched, {**BASE_FILES, "svc/app/calc.py": fixed_src, "svc/tests/test_new.py": test_src})
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_new.py"], cache_dir=tmp_path / "c")
    assert res.repro == ["svc/tests/test_new.py::test_t"] and res.new_api == {}


def test_parse_failure_messages_and_missing_names() -> None:
    out = ("FAILED t.py::test_a - AttributeError: module 'app.calc' has no attribute 'add3'\n"
           "FAILED t.py::test_b[x y] - assert 1 == 2\n"
           "FAILED t.py - ImportError while importing\n"
           "PASSED t.py::test_c\n")
    msgs = evidence.parse_pytest_failure_messages(out)
    assert msgs == {"t.py::test_a": "AttributeError: module 'app.calc' has no attribute 'add3'",
                    "t.py::test_b[x y]": "assert 1 == 2"}
    assert evidence.missing_name(msgs["t.py::test_a"]) == "add3"
    assert evidence.missing_name("ModuleNotFoundError: No module named 'app.extra'") == "extra"
    assert evidence.missing_name("ImportError: cannot import name 'f' from 'm' (/x/m.py)") == "f"
    assert evidence.missing_name("NameError: name 'g' is not defined") == "g"
    assert evidence.missing_name("TypeError: add() got an unexpected keyword argument 'k'") == "k"
    assert evidence.missing_name("TypeError: unsupported operand") is None
    assert evidence.missing_name("assert 1 == 2") is None


def test_decide_says_a_new_api_test_is_no_repro() -> None:
    from auditor import outcome_causes

    tid = "svc/tests/test_calc.py::test_add3"
    repro = ReproResult(tool="pytest", patched={tid: "passed"}, base={tid: "failed"}, new_api={tid: "add3"})
    d = decide({"narrative": {"finding_type": "bug"}}, tool="pytest", changed=CODE_AND_TEST, repro=repro,
               tests={"passed": 1})
    assert (d.status, d.kind) == ("unverified", "none")
    assert "use add3, which the patch adds" in d.reason and "evidence_waiver" in d.reason
    assert d.evidence["repro"]["new_api"] == {tid: "add3"} and d.evidence["repro"]["repro"] == []
    assert outcome_causes.classify("unverified", d.evidence) == ("no_repro", "new_api_only")


def test_for_pack_keeps_the_packs_own_new_api_tests(tmp_path: Path) -> None:
    _write(tmp_path, {"tests/test_calc.py": "from app import calc\n", "tests/test_other.py": "from app import other\n"})
    mine, theirs = "tests/test_calc.py::t", "tests/test_other.py::t"
    repro = ReproResult(tool="pytest", patched=dict.fromkeys((mine, theirs), "passed"),
                        base=dict.fromkeys((mine, theirs), "failed"), new_api={mine: "add3", theirs: "x"})
    own = evidence.for_pack(repro, _pack_at("/m/r/app/calc.py"), tmp_path)
    assert own.new_api == {mine: "add3"} and own.repro == []


def test_a_helper_changed_inside_a_test_file_never_manufactures_a_repro(tmp_path: Path, host_python) -> None:
    """The dev run takes the patched test file whole, its helpers too. Mixing dev's helper into it
    would let this patch's test-side change (the helper now raises on dev's signature) pass for
    proof that the code change, which no test exercises, fixed anything. Documented: needs a waiver."""
    base_files = {**BASE_FILES, "svc/tests/test_check.py": "def _check(v):\n    return v\n\n"
                                                          "def test_old():\n    assert _check(1)\n"}
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, base_files)
    _write(patched, {**base_files, "svc/app/calc.py": "def add(a, b):\n    return a + b\n",
                     "svc/tests/test_check.py": "def _check(v, strict=False):\n    return v\n\n"
                                                "def test_old():\n    assert _check(1)\n\n"
                                                "def test_new():\n    assert _check(1, strict=True)\n"})
    res = evidence.python_repro(patched, _fresh(base, tmp_path), ["svc/tests/test_check.py"],
                                cache_dir=tmp_path / "c")
    assert res.base["svc/tests/test_check.py::test_new"] == "passed" and res.repro == []


def test_node_repro_copies_material_and_compares(tmp_path: Path, monkeypatch) -> None:
    """Orchestration only: vitest itself is faked (installing it needs the network)."""
    pkg = json.dumps({"name": "w", "version": "1.0.0", "scripts": {"test": "vitest run"}})
    lock = json.dumps({"name": "w", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
                       "packages": {"": {"name": "w", "version": "1.0.0"}}})
    files = {"web/package.json": pkg, "web/package-lock.json": lock, "web/src/sum.ts": "export const sum = (a, b) => a - b\n"}
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, files)
    _write(patched, {**files, "web/src/sum.ts": "export const sum = (a, b) => a + b\n",
                     "web/src/sum.test.ts": "it('adds')\n", "web/src/__tests__/fixture.json": "{}"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("auditor.validate_node.ensure_node_modules",
                        lambda root, cache: ((tmp_path / "nm").mkdir(exist_ok=True) or tmp_path / "nm", ""))

    def fake_vitest(root: Path, files: list[str], timeout_s: int):
        assert (root / "src/__tests__/fixture.json").exists()  # test material copied to dev too
        fixed = "a + b" in (root / "src/sum.ts").read_text()
        return {"src/sum.test.ts::adds": "passed" if fixed else "failed"}, "", {}
    monkeypatch.setattr(evidence, "_vitest", fake_vitest)
    res = evidence.node_repro(patched, _fresh(base, tmp_path), ["web/src/sum.test.ts", "web/src/__tests__/fixture.json"],
                              cache_dir=tmp_path / "nc")
    assert res.repro == ["web/src/sum.test.ts::adds"], res.notes


def test_node_repro_needs_vitest(tmp_path: Path, monkeypatch) -> None:
    _write(tmp_path / "p", {"web/package.json": json.dumps({"scripts": {"test": "jest"}}), "web/a.test.ts": "x"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    res = evidence.node_repro(tmp_path / "p", lambda: None, ["web/a.test.ts"], cache_dir=tmp_path / "nc")
    assert not res.ran and "isn't vitest" in res.notes[0]


def test_parse_vitest_failure_messages_and_js_missing_names(tmp_path: Path) -> None:
    data = {"testResults": [{"name": str(tmp_path / "src/a.test.ts"), "assertionResults": [
        {"title": "t1", "fullName": "a t1", "status": "failed",
         "failureMessages": ["TypeError: (0 , __vi_import_0__.add3) is not a function\n    at src/a.test.ts:4:5"]},
        {"title": "t2", "status": "failed", "failureMessages": ["AssertionError: expected 1 to be 2"]},
        {"title": "t3", "status": "passed", "failureMessages": []},
        {"title": "t4", "status": "failed", "failureMessages": []},
    ]}]}
    assert evidence.parse_vitest_failure_messages(data, tmp_path) == {
        "src/a.test.ts::a t1": "TypeError: (0 , __vi_import_0__.add3) is not a function",
        "src/a.test.ts::t2": "AssertionError: expected 1 to be 2"}
    name = evidence.js_missing_name
    # vitest 3.2.4's own messages for a named import, a namespace call and a dynamic import of what dev lacks
    assert name("TypeError: (0 , add3) is not a function") == "add3"
    assert name("TypeError: add3 is not a function") == "add3"
    assert name("Error: Cannot find module './extra' imported from '/w/src/calc.test.ts'") == "extra"
    assert name("TypeError: (0 , __vi_import_0__.add3) is not a function") == "add3"
    assert name("TypeError: calc.add3 is not a function") == "add3"
    assert name("TypeError: Parser is not a constructor") == "Parser"
    assert name("ReferenceError: $helper is not defined") == "$helper"
    assert name("SyntaxError: The requested module './calc.js' does not provide an export named 'add3'") == "add3"
    assert name('Error: Failed to resolve import "./extra" from "src/a.test.ts". Does the file exist?') == "extra"
    assert name("Error: Cannot find module '../lib/extra.js'") == "extra"
    assert name("AssertionError: expected 1 to be 2") is None
    assert name("TypeError: Cannot read properties of undefined (reading 'x')") is None


JS_PKG = {"web/package.json": json.dumps({"name": "w", "version": "1.0.0", "scripts": {"test": "vitest run"}}),
          "web/package-lock.json": json.dumps({"name": "w", "version": "1.0.0", "lockfileVersion": 3,
                                               "packages": {"": {"name": "w", "version": "1.0.0"}}})}


def _node_run(tmp_path: Path, monkeypatch, dev_src: str, fixed_src: str, dev_message: str):
    """node_repro with vitest faked: the test passes patched and fails on dev with *dev_message*."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {**JS_PKG, "web/src/calc.ts": dev_src})
    _write(patched, {**JS_PKG, "web/src/calc.ts": fixed_src, "web/src/calc.test.ts": "it('t')\n"})
    monkeypatch.setattr(evidence.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr("auditor.validate_node.ensure_node_modules",
                        lambda root, cache: ((tmp_path / "nm").mkdir(exist_ok=True) or tmp_path / "nm", ""))

    def fake_vitest(root: Path, files: list[str], timeout_s: int):
        if (root / "src/calc.ts").read_text() == fixed_src:
            return {"src/calc.test.ts::t": "passed"}, "", {}
        return {"src/calc.test.ts::t": "failed"}, "", {"src/calc.test.ts::t": dev_message}
    monkeypatch.setattr(evidence, "_vitest", fake_vitest)
    return evidence.node_repro(patched, _fresh(base, tmp_path), ["web/src/calc.test.ts"], cache_dir=tmp_path / "nc")


def test_a_vitest_test_calling_what_the_patch_adds_proves_nothing(tmp_path: Path, monkeypatch) -> None:
    res = _node_run(tmp_path, monkeypatch, "export const add = (a, b) => a + b\n",
                    "export const add = (a, b) => a + b\nexport const add3 = (a, b, c) => a + b + c\n",
                    "TypeError: (0 , __vi_import_0__.add3) is not a function")
    assert res.repro == [] and res.new_api == {"web/src/calc.test.ts::t": "add3"}
    assert any("use add3, which the patch adds" in n for n in res.notes)


def test_a_vitest_missing_name_dev_already_uses_is_still_a_repro(tmp_path: Path, monkeypatch) -> None:
    """The fix defines the helper dev's code already calls: the ReferenceError on dev is the bug."""
    res = _node_run(tmp_path, monkeypatch, "export const total = (xs) => helper(xs)\n",
                    "const helper = (xs) => xs.length\nexport const total = (xs) => helper(xs)\n",
                    "ReferenceError: helper is not defined")
    assert res.repro == ["web/src/calc.test.ts::t"] and res.new_api == {}


def test_a_capped_vocabulary_does_not_excuse_a_name_it_never_read(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-043061fbee: a name past the file cap is not "new" just because the walk stopped."""
    real_walk = evidence.os.walk

    def ordered(root, *args, **kwargs):
        for dirpath, dirnames, filenames in real_walk(root, *args, **kwargs):
            yield dirpath, sorted(dirnames), sorted(filenames)

    monkeypatch.setattr(evidence.os, "walk", ordered)
    dev, patched = tmp_path / "dev", tmp_path / "patched"
    # One more source file than code_vocabulary's cap (5000). Sorted, the name lives only in the file
    # the walk never opens.
    dev.mkdir()
    for i in range(5000):
        (dev / f"{i:04d}.py").write_text("x = 1\n", encoding="utf-8")
    (dev / "z_late.py").write_text("def frobnicate():\n    return 1\n", encoding="utf-8")
    _write(patched, {"m.py": "def frobnicate():\n    return 1\n"})
    msgs = {"t.py::test_n": "NameError: name 'frobnicate' is not defined"}
    assert evidence.new_api_failures(msgs, patched, dev) == {}
    with pytest.raises(evidence.VocabularyIncomplete):
        evidence.code_vocabulary(dev)


@pytest.mark.parametrize("js", [False, True])
def test_a_name_the_patch_adds_is_still_new_past_the_vocabulary_cap(tmp_path: Path, js: bool) -> None:
    """In a tree over the cap, a test of the patch's own API must not count as a repro."""
    dev, patched = tmp_path / "dev", tmp_path / "patched"
    ext = "ts" if js else "py"
    files = {f"f{i}.{ext}": "x = 1\n" for i in range(5001)}  # one past the cap
    # in a comment only: Python counts names, so this is not a use of it
    _write(dev, files if js else {**files, "g.py": "# frobnicate comes later\n"})
    _write(patched, {**files, f"z_new.{ext}": "export const frobnicate = 1\n" if js else "def frobnicate(): ...\n"})
    msgs = {"t::n": "ReferenceError: frobnicate is not defined" if js else
            "NameError: name 'frobnicate' is not defined"}
    assert evidence.new_api_failures(msgs, patched, dev, js=js) == {"t::n": "frobnicate"}


def test_js_vocabulary_leaves_out_tests_and_dependencies(tmp_path: Path) -> None:
    _write(tmp_path, {"src/calc.ts": "export const add = 1\n", "src/calc.test.ts": "import { inTest } from './x'\n",
                      "src/__tests__/h.ts": "const inTestDir = 1\n", "node_modules/dep/index.js": "var inDep\n",
                      "src/view.vue": "<script>const inVue = 1</script>\n", "src/x.py": "in_python = 1\n"})
    words = evidence.code_vocabulary(tmp_path, js=True)
    assert {"add", "calc", "view", "inVue", "src"} <= words
    assert not words & {"inTest", "inTestDir", "inDep", "in_python"}


# ── the endpoint ─────────────────────────────────────────────────────────────

@pytest.fixture
def mono(tmp_path: Path, monkeypatch, host_python):
    """A git repo with a bug, an ecosystem config pointing at it, and a bug pack on calc.py."""
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    repo = tmp_path / "mono"
    _write(repo, BASE_FILES)
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")

    class _RepoCfg:
        name = "mono"
        path = str(repo)

    class _Cfg:
        output_dir = str(tmp_path / "reports")
        auth_mode = False
        auth_code_env = "AI_AUDIT_AUTH_CODE"
        repos = [_RepoCfg()]

    patch_api_config(monkeypatch, lambda: _Cfg())
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(_Cfg.output_dir))
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda r: Path(r.path))
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")
    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)
    monkeypatch.delenv("AI_AUDIT_EVIDENCE_BAR", raising=False)
    f = Finding(id="llm:calc:1", type="bug", severity="HIGH", repo="mono", file_path=str(repo / "svc/app/calc.py"),
                line=2, title="add subtracts", description="d", evidence="e", recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=_Cfg.output_dir, kind="nightly", run_id="run-1")
    return {"out": _Cfg.output_dir, "pack": pack.work_item_id}


FIX = ("--- a/svc/app/calc.py\n+++ b/svc/app/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
       "-    return a - b  # bug\n+    return a + b\n")
NEW_TEST = ("--- /dev/null\n+++ b/svc/tests/test_calc.py\n@@ -0,0 +1,5 @@\n+from app.calc import add\n+\n+\n"
            "+def test_add():\n+    assert add(2, 3) == 5\n")


def pr_diff(repo: Path, patch: str) -> str:
    """The diff a PR of *patch* has on GitHub: git's own, of the patch committed on *repo*'s tip."""
    clone = repo.parent / f"{repo.name}-pr"
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True, capture_output=True)
    subprocess.run(["git", "apply", "--index", "-"], cwd=clone, input=patch.encode(), check=True, capture_output=True)
    out = subprocess.run(["git", "diff", "--cached", "HEAD"], cwd=clone, check=True, capture_output=True).stdout
    shutil.rmtree(clone)
    return out.decode()


def _post(**body):
    resp = _client().post("/audit/validate_patch", json={"repo": "mono", **body})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_endpoint_records_no_run_whose_patch_needed_a_whitespace_repair(mono, tmp_path) -> None:
    from auditor import merge_trust

    repo = tmp_path / "mono"
    body = "x = 1  \ny = 2\nz = 3\n"
    (repo / "svc/app/blank.py").write_text(body)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "blanks")
    sent = "--- a/svc/app/blank.py\n+++ b/svc/app/blank.py\n@@ -1,3 +1,3 @@\n x = 1{}\n-y = 2\n+y = 4\n z = 3\n"
    record = Path(mono["out"]) / merge_trust.RECORD_NAME

    got = _post(patch=FIX + NEW_TEST + sent.format(""), pack_id=mono["pack"])  # the context lost its trailing blanks
    assert got["passed"] and got["pack"]["status"] == "resolved", got["pack"]
    assert got["merge_trust_note"] == merge_trust.REPAIRED_NOTE and not record.exists()

    got = _post(patch=FIX + NEW_TEST + sent.format("  "), pack_id=mono["pack"])
    assert got["passed"] and "merge_trust_note" not in got and record.exists()


def test_endpoint_resolves_with_a_reproducing_test(mono) -> None:
    from auditor.agent_pack import load_pack

    assert load_pack(mono["out"], mono["pack"])["narrative"]["finding_type"] == "bug"
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    assert body["passed"] and body["tool"] == "pytest", body
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    assert body["evidence"]["repro"]["repro"] == ["svc/tests/test_calc.py::test_add"]
    data = load_pack(mono["out"], mono["pack"])
    assert data["status"] == "resolved" and "evidence=repro" in data["status_note"]
    ev = data["verification"]["evidence"]
    assert ev["kind"] == "repro" and ev["base_sha"] and ev["at"] and ev["repro"]["base"] == {
        "svc/tests/test_calc.py::test_add": "failed"}


def test_endpoint_runs_the_repro_of_a_config_fix(mono) -> None:
    """A bug in config is fixed by a config change alone: its test must be run on dev, or only a waiver resolves it."""
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    f = Finding(id="llm:limits:1", type="bug", severity="HIGH", repo="mono", file_path="svc/limits.yaml", line=1,
                title="no cap", description="d", evidence="e", recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=mono["out"], kind="nightly", run_id="run-2")
    config = "--- /dev/null\n+++ b/svc/limits.yaml\n@@ -0,0 +1 @@\n+cap: 5\n"
    test = ("--- /dev/null\n+++ b/svc/tests/test_limits.py\n@@ -0,0 +1,5 @@\n+from pathlib import Path\n+\n+\n"
            "+def test_cap():\n+    assert 'cap: 5' in (Path(__file__).parents[1] / 'limits.yaml').read_text()\n")
    body = _post(patch=config + test, pack_id=pack.work_item_id)
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]


def _contract_pack_on(out: str, path: Path) -> str:
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    f = Finding(id="llm:edge:1", type="contract", severity="LOW", repo="mono", file_path=str(path), line=1,
                title="no trailing-slash twin", description="d", evidence="e", recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=out, kind="diff_audit", run_id="run-3")
    return pack.work_item_id


def test_endpoint_proves_a_contract_fix_in_a_project_left_to_lint_by_its_repro(mono, tmp_path: Path) -> None:
    """#1032 (argus-halo): the fix is in a project with no tests of its own, so that project gets lint alone,
    and the pack (not a bug) was told "only lint ran" though its test in another project fails on dev."""
    repo = tmp_path / "mono"
    _write(repo, {"edge/pyproject.toml": "[project]\nname='edge'\n",
                  "edge/routes.py": "OFFLIMITS = ['/run']\n"})
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "edge")
    pid = _contract_pack_on(mono["out"], repo / "edge/routes.py")
    fix = ("--- a/edge/routes.py\n+++ b/edge/routes.py\n@@ -1 +1 @@\n-OFFLIMITS = ['/run']\n"
           "+OFFLIMITS = ['/run', '/run/']\n")
    test = ("--- /dev/null\n+++ b/svc/tests/test_edge.py\n@@ -0,0 +1,5 @@\n+from pathlib import Path\n+\n+\n"
            "+def test_trailing_slash_is_refused():\n"
            "+    assert \"'/run/'\" in (Path(__file__).parents[2] / 'edge/routes.py').read_text()\n")
    body = _post(patch=fix + test, pack_id=pid)
    assert body["passed"] and "lint_only" in body["tool"], body
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    assert body["evidence"]["repro"]["repro"] == ["svc/tests/test_edge.py::test_trailing_slash_is_refused"]
    # the fix without its test is still only lint: nothing ran that could fail
    pid2 = _contract_pack_on(mono["out"], repo / "edge/routes.py")
    alone = _post(patch=fix, pack_id=pid2)["pack"]
    assert alone["status"] == "unverified" and "edge: no tests collected" in alone["reason"], alone


def test_endpoint_skips_the_dev_run_for_a_pack_its_passing_tests_already_prove(mono, monkeypatch) -> None:
    """A pack that needs no repro and whose tests ran costs no dev-side run (#1032 widens the run only where the
    patched run doesn't count)."""
    calls: list[list[str]] = []
    real = evidence.run_repro
    monkeypatch.setattr(evidence, "run_repro", lambda tree, base, tests, **kw: calls.append(tests) or real(
        tree, base, tests, **kw))
    repo = Path(mono["out"]).parent / "mono"
    pid = _contract_pack_on(mono["out"], repo / "svc/app/calc.py")
    body = _post(patch=FIX + NEW_TEST, pack_id=pid)
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "tests", body["pack"]
    # nor does a pack citing a test, in a run left to lint: its decision never reads a repro
    _write(repo, {"edge/pyproject.toml": "[project]\nname='edge'\n", "edge/routes.py": "OFFLIMITS = []\n"})
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "edge")
    on_test = _contract_pack_on(mono["out"], repo / "svc/tests/test_existing.py")
    edge = "--- a/edge/routes.py\n+++ b/edge/routes.py\n@@ -1 +1 @@\n-OFFLIMITS = []\n+OFFLIMITS = ['/run']\n"
    touch = ("--- a/svc/tests/test_existing.py\n+++ b/svc/tests/test_existing.py\n@@ -1,2 +1,2 @@\n"
             " def test_nothing():\n-    assert True\n+    assert 1\n")
    body = _post(patch=edge + touch, pack_id=on_test)
    assert "lint_only" in body["tool"], body
    assert calls == []


def test_endpoint_marks_unverified_without_a_test_and_resolves_with_a_waiver(mono) -> None:
    from auditor.agent_pack import list_packs, load_pack

    body = _post(patch=FIX, pack_id=mono["pack"])
    assert body["passed"] and body["pack"]["status"] == "unverified", body
    assert "add one that fails on dev" in body["pack"]["reason"]
    data = load_pack(mono["out"], mono["pack"])
    assert data["status"] == "unverified" and data["status_note"].startswith("validate_patch passed, unverified")
    # unverified is still open work: the default bundle filter includes it
    assert mono["pack"] in {e["id"] for e in list_packs(mono["out"], status="open,claimed,in_progress,unverified")}

    waived = _post(patch=FIX, pack_id=mono["pack"],
                   evidence_waiver="add() is exercised only by the GPU pipeline; no unit seam exists")
    assert waived["pack"]["status"] == "resolved" and waived["pack"]["evidence"] == "waiver"
    assert "GPU pipeline" in load_pack(mono["out"], mono["pack"])["verification"]["evidence"]["waiver"]
    # a waived pack's answer says what it still owes (an issue for the missing test), as the house rules do
    assert waived["pack"]["follow_up"] == evidence.WAIVER_FOLLOW_UP and "follow_up" not in body["pack"]
    rules = (Path(evidence.__file__).parent / "house_rules.md").read_text()
    assert "**Waived for want of a test.**" in rules and "`pack.follow_up`" in rules


def test_endpoint_runs_the_repro_beside_a_waiver_and_records_what_it_shows(mono) -> None:
    """A waiver sent with a fix whose test does fail on dev: the pack is resolved on the repro, not waived."""
    from auditor.agent_pack import load_pack

    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], evidence_waiver=WAIVER)
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    ev = load_pack(mono["out"], mono["pack"])["verification"]["evidence"]
    assert ev["kind"] == "repro" and ev["waiver_unused"] == WAIVER and "waiver" not in ev
    assert ev["repro"]["repro"] == ["svc/tests/test_calc.py::test_add"]
    assert "follow_up" not in body["pack"]  # nothing is owed: the test exists and shows it


def test_a_passing_patch_leaves_an_extraction_pack_in_progress(mono) -> None:
    """Extraction is several PRs: the first passing one must not close it (auditor/extraction.py)."""
    from auditor.agent_pack import load_pack, write_pack
    from auditor.extraction import build_pack

    copies = [{"repo": "other", "path": "x.py", "symbol": "add", "state": "left"}]
    write_pack(build_pack("ext-calc", {"target_repo": "mono", "symbol": "add", "title": "Extract add"}, copies),
               mono["out"])
    body = _post(patch=FIX + NEW_TEST, pack_id="pack-ext-calc")
    assert body["passed"] and body["pack"]["status"] == "in_progress", body["pack"]
    data = load_pack(mono["out"], "pack-ext-calc")
    assert data["status"] == "in_progress" and "until no copy is left" in data["status_note"]


def test_a_waived_pack_left_in_progress_is_not_told_it_resolved(mono, monkeypatch) -> None:
    """``follow_up`` opens "Resolved on a waiver": it goes only to a pack that did resolve on one."""
    from auditor.agent_pack import write_pack
    from auditor.extraction import build_pack

    copies = [{"repo": "other", "path": "x.py", "symbol": "add", "state": "left"}]
    write_pack(build_pack("ext-calc", {"target_repo": "mono", "symbol": "add", "title": "Extract add"}, copies),
               mono["out"])
    monkeypatch.setattr(evidence, "decide", lambda *a, **k: evidence.Decision(
        "resolved", "waiver", "evidence waived", {"kind": "waiver", "waiver": WAIVER}))
    body = _post(patch=FIX + NEW_TEST, pack_id="pack-ext-calc", evidence_waiver=WAIVER)
    assert body["pack"]["status"] == "in_progress" and body["pack"]["evidence"] == "waiver", body["pack"]
    assert "follow_up" not in body["pack"]


def test_a_passing_patch_leaves_a_readiness_pack_in_progress(mono) -> None:
    """A readiness pack (#545) is done when its check passes on dev, which only the nightly run sees."""
    from auditor.agent_pack import load_pack, write_pack
    from auditor.readiness_packs import build_pack, pack_id

    check = {"id": "ci_type_check", "label": "CI runs a type checker", "status": "fail", "detail": "no CI step"}
    write_pack(build_pack("mono", check, "d" * 40), mono["out"])
    pid = pack_id("mono", "ci_type_check")
    body = _post(patch=FIX + NEW_TEST, pack_id=pid)
    assert body["passed"] and body["pack"]["status"] == "in_progress", body["pack"]
    data = load_pack(mono["out"], pid)
    assert data["status"] == "in_progress" and "until its check passes on dev" in data["status_note"]


def test_a_job_replaying_a_pr_never_undoes_a_resolve_it_has_less_evidence_for(mono, monkeypatch) -> None:
    """The nightly sweeper sends no waiver and no pack_tests: a pack resolved with one must not fall to unverified."""
    from auditor import action_log
    from auditor.agent_pack import load_pack

    assert _post(patch=FIX, pack_id=mono["pack"], evidence_waiver=WAIVER)["pack"]["status"] == "resolved"
    with monkeypatch.context() as m:
        m.setattr(action_log, "caller", lambda: "job:host:jobs")
        body = _post(patch=FIX, pack_id=mono["pack"])
    assert body["passed"] and not body["pack"]["updated"] and "status" not in body["pack"], body["pack"]
    assert load_pack(mono["out"], mono["pack"])["status"] == "resolved"
    # the merge bot replays one with the author's own token, and says so
    body = _post(patch=FIX, pack_id=mono["pack"], replay=True)
    assert body["passed"] and body["pack"]["stays"] == "resolved", body["pack"]
    assert load_pack(mono["out"], mono["pack"])["status"] == "resolved"
    assert _post(patch=FIX, pack_id=mono["pack"])["pack"]["status"] == "unverified"  # an agent's own run still may


@pytest.mark.parametrize("closed", ["wontfix", "obsolete"])
def test_a_job_replaying_a_pr_never_reopens_a_closed_pack(mono, monkeypatch, closed: str) -> None:
    """A pack closed while its PR is open: the sweeper's replay, short of evidence, must not make it work again."""
    from auditor import action_log
    from auditor.agent_pack import load_pack, update_pack_status, write_pack
    from auditor.readiness_packs import build_pack, pack_id

    write_pack(build_pack("mono", {"id": "branch_rules", "label": "x", "status": "fail", "detail": "d"}, "d" * 40),
               mono["out"])
    monkeypatch.setattr(action_log, "caller", lambda: "job:host:jobs")
    for pid in (mono["pack"], pack_id("mono", "branch_rules")):  # one would fall to unverified, one to in_progress
        update_pack_status(mono["out"], pid, closed, "a person closed it")
        body = _post(patch=FIX, pack_id=pid)
        assert body["passed"] and not body["pack"]["updated"], body["pack"]
        assert load_pack(mono["out"], pid)["status"] == closed


@pytest.mark.parametrize("holding", ["claimed", "in_progress"])
def test_a_job_replaying_a_pr_never_frees_a_pack_an_agent_holds(mono, monkeypatch, holding: str) -> None:
    from auditor import action_log
    from auditor.agent_pack import load_pack, update_pack_status

    update_pack_status(mono["out"], mono["pack"], holding, "writing the missing test")
    monkeypatch.setattr(action_log, "caller", lambda: "job:host:jobs")
    body = _post(patch=FIX, pack_id=mono["pack"])
    assert body["passed"] and body["pack"]["stays"] == holding, body["pack"]
    assert load_pack(mono["out"], mono["pack"])["status"] == holding


def test_a_job_replaying_a_pr_never_reopens_a_readiness_pack_dev_already_passes(mono, tmp_path, monkeypatch) -> None:
    """The nightly sync resolved it on dev while its PR was open: the replay clears the PR, the pack stays resolved."""
    from auditor import action_log, readiness_shown
    from auditor.agent_pack import load_pack, write_pack
    from auditor.readiness_packs import build_pack, pack_id

    pack = build_pack("mono", {"id": "branch_rules", "label": "x", "status": "fail", "detail": "d"}, "d" * 40)
    pack.apply_status("resolved", "readiness check branch_rules passes on dev")
    write_pack(pack, mono["out"], preserve_status=False)
    pid = pack_id("mono", "branch_rules")
    diff = pr_diff(tmp_path / "mono", FIX + NEW_TEST + "--- /dev/null\n+++ b/.github/workflows/branch-rules.yml\n"
                   "@@ -0,0 +1,3 @@\n+name: Branch rules\n+on: [push]\n+jobs: {}\n")
    monkeypatch.setattr(action_log, "caller", lambda: "job:host:jobs")
    body = _post(patch=diff, pack_id=pid)
    assert body["pack"]["stays"] == "resolved" and body["pack"]["readiness_on_patch"]["status"] == "pass", body["pack"]
    assert load_pack(mono["out"], pid)["status"] == "resolved"
    assert readiness_shown.shown(mono["out"], "mono", diff) == {pid}


def test_a_readiness_check_that_passes_on_the_patch_is_kept_for_its_pr_and_not_for_merge_trust(mono, tmp_path) -> None:
    """argus-cull#225: the pack resolves only on dev, so its PR carried test-missing with no way to clear it."""
    from auditor import merge_trust, readiness_shown
    from auditor.agent_pack import write_pack
    from auditor.readiness_packs import build_pack, pack_id

    write_pack(build_pack("mono", {"id": "branch_rules", "label": "x", "status": "fail", "detail": "d"}, "d" * 40),
               mono["out"])
    pid = pack_id("mono", "branch_rules")
    rules = ("--- /dev/null\n+++ b/.github/workflows/branch-rules.yml\n@@ -0,0 +1,3 @@\n+name: Branch rules\n"
             "+on: [push]\n+jobs: {}\n")
    for patch, status, kept in ((FIX + NEW_TEST, "fail", set()), (FIX + NEW_TEST + rules, "pass", {pid})):
        diff = pr_diff(tmp_path / "mono", patch)
        body = _post(patch=diff, pack_id=pid)
        assert body["passed"] and body["pack"]["status"] == "in_progress", body["pack"]
        assert body["pack"]["readiness_on_patch"]["status"] == status
        assert readiness_shown.shown(mono["out"], "mono", diff) == kept
        assert not merge_trust.matching(mono["out"], "mono", merge_trust.fingerprint(diff),
                                        merge_trust.context_fingerprint(diff))


def test_endpoint_test_that_passes_on_dev_is_not_proof(mono) -> None:
    passes_anyway = ("--- /dev/null\n+++ b/svc/tests/test_calc.py\n@@ -0,0 +1,5 @@\n+from app.calc import add\n+\n+\n"
                     "+def test_add_zero():\n+    assert add(0, 0) == 0\n")
    body = _post(patch=FIX + passes_anyway, pack_id=mono["pack"])
    assert body["pack"]["status"] == "unverified" and "make a test fail" in body["pack"]["reason"]


def test_evidence_bar_off_restores_old_rule(mono, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EVIDENCE_BAR", "0")
    body = _post(patch=FIX, pack_id=mono["pack"])
    assert body["pack"]["status"] == "resolved" and "evidence" not in body


def test_trust_metrics_count_evidence_kinds() -> None:
    from auditor import trust_metrics as tm

    def p(pid: str, note: str) -> tm.PackView:
        return tm.pack_view({"work_item_id": pid, "kind": "nightly", "status": "resolved", "repo": {"name": "x"},
                             "status_history": [{"status": "resolved", "at": "2026-11-16T00:00:00+00:00", "note": note}]})
    m = tm.false_resolve_metric(tm.resolution_events([
        p("a", "validate_patch passed (repo=x, tool=pytest, evidence=repro)"),
        p("b", "validate_patch passed (repo=x, tool=lint_only, evidence=waiver)"),
        p("c", "validate_patch passed (repo=x, tool=lint_only)"),  # before the bar
    ]))
    assert m["by_evidence"] == {"repro": 1, "waiver": 1} and m["waiver_rate"] == 0.5
    assert m["lint_only"] == 2  # a waived lint-only resolution still counts as lint-only


def test_trust_metrics_count_how_the_tests_were_chosen() -> None:
    from auditor import trust_metrics as tm

    note = "validate_patch passed (repo=x, tool=pytest, evidence={})"

    def p(pid: str, ev: dict, *statuses: str) -> tm.PackView:
        hist = [{"status": s, "at": f"2026-12-2{i}T00:00:00+00:00", "note": note.format(ev["kind"]) if s == "resolved" else ""}
                for i, s in enumerate(statuses or ("resolved",))]
        return tm.pack_view({"work_item_id": pid, "kind": "nightly", "status": hist[-1]["status"], "repo": {"name": "x"},
                             "status_history": hist, "verification": {"evidence": ev}})
    m = tm.false_resolve_metric(tm.resolution_events([
        p("a", {"kind": "repro", "tests_from": "named"}),
        p("b", {"kind": "repro", "tests_from": "matched"}, "resolved", "open", "resolved"),  # the first is overwritten
        p("c", {"kind": "repro"}), p("d", {"kind": "tests", "tests_from": "whole_run"}), p("e", {"kind": "waiver"}),
    ]))
    assert m["tests_from"] == {"repro": {"named": 1, "matched": 1, "not_recorded": 2}, "tests": {"whole_run": 1}}


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True,
                          text=True).stdout.strip()


def test_endpoint_validates_a_merged_fix_at_an_older_base(mono) -> None:
    """#91: once the fix is on dev the patch no longer applies at the tip; base_ref pins the
    commit before it, the patch applies there, and the "before" run uses that commit too."""
    from auditor.agent_pack import load_pack

    repo = Path(mono["out"]).parent / "mono"
    before = _head(repo)
    (repo / "svc/app/calc.py").write_text((repo / "svc/app/calc.py").read_text().replace("a - b  # bug", "a + b"))
    _git(repo, "commit", "-qam", "fix merged")

    at_tip = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    assert not at_tip["patch_applied"] and at_tip["skipped_reason"] == "patch did not apply"

    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], base_ref=before)
    assert body["patch_applied"] and body["passed"], body
    assert body["base_ref"] == before and body["base_sha"] == before and body["base_source"] == "pinned"
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    ev = load_pack(mono["out"], mono["pack"])["verification"]["evidence"]
    assert ev["base_sha"] == before and ev["base_ref"] == before
    assert ev["repro"]["base"] == {"svc/tests/test_calc.py::test_add": "failed"}


def test_a_fix_already_on_dev_when_the_finding_was_made_closes_it_obsolete_not_resolved(mono, monkeypatch) -> None:
    """2026-12-17: findings re-reported weeks after their fix merged were "resolved" by replaying the old fix at its
    parent. That proves the old fix, not this finding: the pack is closed obsolete, and no resolve is credited.
    (A fix merged after the report still resolves: test_endpoint_validates_a_merged_fix_at_an_older_base.)"""
    from auditor.agent_pack import load_pack

    repo = Path(mono["out"]).parent / "mono"
    before = _head(repo)
    (repo / "svc/app/calc.py").write_text((repo / "svc/app/calc.py").read_text().replace("a - b  # bug", "a + b"))
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00+00:00")  # merged long before the finding
    _git(repo, "commit", "-qam", "fix merged long ago")
    monkeypatch.delenv("GIT_COMMITTER_DATE")

    # the agent's own new test with the old fix: only the fix has to have been on dev
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], base_ref=before)
    assert body["patch_applied"] and body["passed"], body
    assert body["pack"]["status"] == "obsolete", body["pack"]
    data = load_pack(mono["out"], mono["pack"])
    assert data["status"] == "obsolete" and data["status_note"].startswith("already fixed before it was reported")
    hit = data["verification"]["evidence"]["fixed_before_report"]
    assert hit["commit"] == _head(repo) and hit["reported_at"]


def test_extraction_pack_already_fixed_before_report_stays_obsolete(mono, monkeypatch) -> None:
    import yaml

    from auditor.agent_pack import load_pack, pack_file_path

    pack_path = pack_file_path(mono["out"], mono["pack"])
    raw = yaml.safe_load(pack_path.read_text(encoding="utf-8"))
    raw["kind"] = "extraction"
    pack_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    repo = Path(mono["out"]).parent / "mono"
    before = _head(repo)
    (repo / "svc/app/calc.py").write_text((repo / "svc/app/calc.py").read_text().replace("a - b  # bug", "a + b"))
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2020-01-01T00:00:00+00:00")
    _git(repo, "commit", "-qam", "fix merged long ago")
    monkeypatch.delenv("GIT_COMMITTER_DATE")

    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], base_ref=before)
    assert body["patch_applied"] and body["passed"], body
    assert body["pack"]["status"] == "obsolete", body["pack"]
    data = load_pack(mono["out"], mono["pack"])
    assert data["status"] == "obsolete"


def test_already_on_dev_reads_only_the_fix_and_only_commits_before_the_report(tmp_path: Path) -> None:
    from auditor.validate_base import already_on_dev, resolve_base

    repo = tmp_path / "r"
    _write(repo, {"svc/app/calc.py": BASE_FILES["svc/app/calc.py"]})
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    (repo / "svc/app/calc.py").write_text((repo / "svc/app/calc.py").read_text().replace("a - b  # bug", "a + b"))
    _git(repo, "commit", "-qam", "fix")
    tip = resolve_base(repo)
    when = "2090-01-01T00:00:00+00:00"
    assert already_on_dev(tip, FIX + NEW_TEST, when)["commit"] == tip.sha
    assert already_on_dev(tip, NEW_TEST, when) is None                       # a test alone claims no fix
    other = FIX.replace("+    return a + b", "+    return b + a")
    assert already_on_dev(tip, other, when) is None                          # a different fix isn't the one on dev
    assert already_on_dev(tip, FIX, "2000-01-01T00:00:00+00:00") is None     # nothing on dev that early
    assert already_on_dev(tip, FIX, "not a time") is None


def test_endpoint_refuses_a_base_ref_off_dev(mono) -> None:
    repo = Path(mono["out"]).parent / "mono"
    _git(repo, "checkout", "-qb", "side")
    (repo / "svc/app/side.py").write_text("X = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "side")
    side = _head(repo)
    _git(repo, "checkout", "-q", "-")
    client = _client()
    for ref, why in ((side, "not an ancestor"), ("--output=/tmp/x", "invalid git ref"), ("nope", "not a commit")):
        resp = client.post("/audit/validate_patch", json={"repo": "mono", "patch": FIX, "base_ref": ref})
        assert resp.status_code == 400 and why in resp.json()["detail"], (ref, resp.text)


# ── revalidation (ai-audit revalidate) ───────────────────────────────────────

def _history(out, pid):
    from auditor.agent_pack import load_pack

    d = load_pack(out, pid)
    return d["status"], d["verification"]["evidence"]["kind"], [h["status"] for h in d["status_history"]]


WAIVER = "add() is exercised only by the GPU pipeline; no unit seam exists"


def test_revalidate_upgrades_a_waived_resolution_and_the_metric_reads_it(mono) -> None:
    from auditor import trust_metrics as tm

    _post(patch=FIX, pack_id=mono["pack"], evidence_waiver=WAIVER)
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], revalidate=True)
    assert body["pack"]["updated"] and body["pack"]["evidence"] == "repro", body["pack"]
    status, kind, hist = _history(mono["out"], mono["pack"])
    assert (status, kind) == ("resolved", "repro") and hist[-2:] == ["resolved", "resolved"]
    [e] = tm.resolution_events(tm.load_packs(mono["out"]))  # still one resolution, now proven
    assert (e["method"], e["evidence"]) == ("validator:pytest", "repro")


def test_revalidate_never_demotes(mono) -> None:
    _post(patch=FIX, pack_id=mono["pack"], evidence_waiver=WAIVER)
    body = _post(patch=FIX, pack_id=mono["pack"], revalidate=True)  # no test: nothing stronger
    assert not body["pack"]["updated"] and "left as it was" in body["pack"]["reason"]
    assert _history(mono["out"], mono["pack"])[:2] == ("resolved", "waiver")


def test_revalidate_leaves_a_proven_resolution_alone(mono) -> None:
    _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], revalidate=True)
    assert not body["pack"]["updated"] and "nothing to revalidate" in body["pack"]["reason"]


def test_revalidate_resolves_an_unverified_pack_with_proof(mono) -> None:
    assert _post(patch=FIX, pack_id=mono["pack"])["pack"]["status"] == "unverified"
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], revalidate=True)
    assert body["pack"]["updated"] and _history(mono["out"], mono["pack"])[:2] == ("resolved", "repro")


def test_revalidate_does_nothing_with_the_bar_off(mono, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EVIDENCE_BAR", "0")
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], revalidate=True)
    assert not body["pack"]["updated"] and _history_status(mono["out"], mono["pack"]) == "open"


def _history_status(out, pid):
    from auditor.agent_pack import load_pack

    return load_pack(out, pid)["status"]


def test_loose_tests_repro_per_directory_so_one_collection_error_spares_the_rest(tmp_path: Path, host_python) -> None:
    # argus-ci#23 (#102): no project marker; one test dir imports a module the env lacks, which
    # used to abort the single pytest run, so no test produced a result and the pack stayed unverified.
    loose = {".git/HEAD": "", "rules/check.py": "def ok(x):\n    return False\n",
             "scripts/test_wf.py": "import not_a_real_module_xyz\n\ndef test_wf():\n    pass\n"}
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, loose)
    _write(patched, {**loose, "rules/check.py": "def ok(x):\n    return True\n",
                     "rules/test_check.py": ("import sys\nfrom pathlib import Path\n"
                                             "sys.path.insert(0, str(Path(__file__).parent))\nimport check\n\n"
                                             "def test_ok():\n    assert check.ok(1)\n")})
    tests = ["rules/test_check.py", "scripts/test_wf.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "c")
    assert res.repro == ["rules/test_check.py::test_ok"]
    assert any(n.startswith("scripts: the patch's tests produced no results") for n in res.notes)


def test_a_tests_only_root_repros_per_directory_so_same_named_modules_never_meet(tmp_path: Path, host_python) -> None:
    # argus-ci (#839): a root tests/ makes the repo a project, but each tool's test_check.py imports its own
    # check.py by that name. In one run the second file can't even be collected ("import file mismatch").
    def tool(d: str, ok: str) -> dict[str, str]:
        return {f"{d}/check.py": f"def ok():\n    return {ok}\n",
                f"{d}/test_check.py": ("import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n"
                                       f"import check\n\ndef test_{d}():\n    assert check.ok()\n")}
    common = {".git/HEAD": "", "tests/properties/test_p.py": "def test_p():\n    pass\n"}
    base, patched = tmp_path / "base", tmp_path / "patched"
    _write(base, {**common, **tool("adr", "False"), **tool("typecheck", "False")})
    _write(patched, {**common, **tool("adr", "True"), **tool("typecheck", "True")})
    tests = ["adr/test_check.py", "typecheck/test_check.py"]
    res = evidence.python_repro(patched, _fresh(base, tmp_path), tests, cache_dir=tmp_path / "c")
    assert sorted(res.repro) == ["adr/test_check.py::test_adr", "typecheck/test_check.py::test_typecheck"], res.notes


def _second_bug_pack(mono) -> str:
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    repo = Path(mono["out"]).parent / "mono"
    f = Finding(id="llm:calc:2", type="bug", severity="MEDIUM", repo="mono", file_path=str(repo / "svc/app/calc.py"),
                line=2, title="sum of positives comes out negative", description="d", evidence="e",
                recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=mono["out"], kind="nightly", run_id="run-2")
    assert pack.work_item_id != mono["pack"]
    return pack.work_item_id


def test_one_validation_resolves_every_listed_pack_with_one_repro_run(mono, monkeypatch) -> None:
    from auditor import evidence
    from auditor.agent_pack import load_pack

    other = _second_bug_pack(mono)
    calls = []
    real = evidence.run_repro
    monkeypatch.setattr(evidence, "run_repro", lambda *a, **k: calls.append(1) or real(*a, **k))
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], pack_ids=[other, mono["pack"], "pack-missing"])
    assert body["passed"] and body["pack"]["id"] == mono["pack"] and body["pack"]["status"] == "resolved"
    # The raw list, not a dict keyed by id: a dict would collapse a repeated entry and hide it
    assert [p["id"] for p in body["packs"]] == [mono["pack"], other, "pack-missing"]  # pack_id first, repeats dropped
    by_id = {p["id"]: p for p in body["packs"]}
    for pid in (mono["pack"], other):
        assert by_id[pid]["status"] == "resolved" and by_id[pid]["evidence"] == "repro", by_id[pid]
        assert by_id[pid]["evidence_record"]["repro"]["repro"] == ["svc/tests/test_calc.py::test_add"]
        assert load_pack(mono["out"], pid)["status"] == "resolved"
    assert by_id["pack-missing"] == {"id": "pack-missing", "updated": False, "reason": "pack not found"}
    assert len(calls) == 1  # the repro ran once for both packs


def test_each_listed_pack_is_judged_on_its_own_evidence(mono) -> None:
    from auditor.agent_pack import load_pack

    other = _second_bug_pack(mono)
    body = _post(patch=FIX, pack_ids=[mono["pack"], other])  # no test: neither has proof
    assert [p["status"] for p in body["packs"]] == ["unverified", "unverified"]
    assert load_pack(mono["out"], other)["status"] == "unverified"


def test_a_failed_validation_touches_none_of_the_listed_packs(mono) -> None:
    from auditor.agent_pack import load_pack

    other = _second_bug_pack(mono)
    broken = ("--- a/svc/app/calc.py\n+++ b/svc/app/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n"
              "-    return a - b  # bug\n+    return a +\n")
    body = _post(patch=broken + NEW_TEST, pack_ids=[mono["pack"], other])
    assert not body["passed"]
    assert all(p["updated"] is False and p["reason"] == "validation did not pass" for p in body["packs"])
    assert {load_pack(mono["out"], p)["status"] for p in (mono["pack"], other)} == {"open"}


def test_pack_ids_are_capped(monkeypatch) -> None:
    from auditor.api_evidence import MAX_PACKS_PER_VALIDATION

    monkeypatch.delenv("AI_AUDIT_API_TOKEN", raising=False)

    resp = _client().post("/audit/validate_patch", json={
        "repo": "mono", "patch": "", "pack_ids": [f"p{i}" for i in range(MAX_PACKS_PER_VALIDATION + 1)]})
    assert resp.status_code == 422


# ── #127: in a multi-pack request each pack is judged on its own tests ───────

def _pack_at(path: str, finding_type: str = "bug") -> dict:
    return {"location": {"file_path": path}, "narrative": {"finding_type": finding_type}, "kind": "nightly"}


def test_for_pack_keeps_only_the_tests_naming_the_packs_module(tmp_path: Path) -> None:
    _write(tmp_path, {
        "tests/test_multi.py": "from app.repair.multi_model import validate\n\ndef test_a():\n    pass\n",
        "tests/test_lease.py": "from app import gpu_lease\n\ndef test_b():\n    pass\n",
        "tests/test_models.py": "from app.repair import models\n\ndef test_c():\n    pass\n",
    })
    ids = ["tests/test_multi.py::test_a", "tests/test_lease.py::test_b", "tests/test_models.py::test_c"]
    repro = evidence.ReproResult(tool="pytest", patched=dict.fromkeys(ids, "passed"), base=dict.fromkeys(ids, "failed"))
    multi = evidence.for_pack(repro, _pack_at("/m/rag-chat/app/repair/multi_model.py"), tmp_path)
    assert multi.repro == ["tests/test_multi.py::test_a"]
    assert multi.scoped_out == ["tests/test_lease.py::test_b", "tests/test_models.py::test_c"]
    assert evidence.for_pack(repro, _pack_at("rag-chat/app/gpu_lease.py"), tmp_path).repro == ["tests/test_lease.py::test_b"]
    # a generic stem ties only with its parent directory: "models" alone would match anything
    assert evidence.for_pack(repro, _pack_at("app/repair/models.py"), tmp_path).repro == ["tests/test_models.py::test_c"]
    assert evidence.for_pack(repro, _pack_at("other/models.py"), tmp_path).repro == []
    # the caller can name a pack's tests, by id or file, and that's all it gets
    named = evidence.for_pack(repro, _pack_at("app/repair/multi_model.py"), tmp_path, named=["tests/test_lease.py"])
    assert named.repro == ["tests/test_lease.py::test_b"] and "tests/test_multi.py::test_a" in named.scoped_out
    # a test id pointing outside the tree is never read, even when the file there names the module
    _write(tmp_path, {"outside/test_x.py": "from app import passwd\n\ndef t():\n    pass\n"})
    (tree := tmp_path / "tree").mkdir()
    escaping = "../outside/test_x.py::t"
    out = evidence.ReproResult(patched={escaping: "passed"}, base={escaping: "failed"})
    assert evidence.for_pack(out, _pack_at("app/passwd.py"), tree).repro == []
    inside = evidence.ReproResult(patched={"outside/test_x.py::t": "passed"}, base={"outside/test_x.py::t": "failed"})
    assert evidence.for_pack(inside, _pack_at("app/passwd.py"), tmp_path).repro == ["outside/test_x.py::t"]


def test_decide_names_tests_that_belong_to_other_packs() -> None:
    scoped = evidence.ReproResult(tool="pytest", scoped_out=["tests/test_lease.py::test_b"])
    d = evidence.decide(_pack_at("app/x.py"), tool="pytest", changed=["app/x.py", "tests/test_lease.py"], repro=scoped)
    assert d.status == "unverified" and "none is this pack's own" in d.reason


def test_decide_says_when_the_packs_own_tests_had_no_result_on_dev() -> None:
    """argus-handbook#55: the fix moved code into a new module whose test can't load on dev. The pack's own test
    passing with the fix and absent on dev is that, not "none is this pack's own" (other packs' tests scoped out)."""
    own = "web/src/lib/servedPath.test.ts::refuses a sibling directory"
    repro = evidence.ReproResult(tool="vitest", patched={own: "passed"}, scoped_out=["web/src/lib/docsOpsec.test.ts::x"])
    d = evidence.decide(_pack_at("web/scripts/check-overflow.mjs"), tool="npm_checks",
                        changed=["web/scripts/check-overflow.mjs", "web/src/lib/servedPath.test.ts"], repro=repro)
    assert d.status == "unverified" and "give no result on dev" in d.reason and own in d.reason
    assert "none is this pack's own" not in d.reason and "evidence_waiver" in d.reason
    # with a dev result that doesn't fail, it's the usual "none fails on dev"
    ran = evidence.ReproResult(tool="vitest", patched={own: "passed"}, base={own: "passed"})
    d = evidence.decide(_pack_at("web/scripts/check-overflow.mjs"), tool="npm_checks",
                        changed=["web/scripts/check-overflow.mjs", "web/src/lib/servedPath.test.ts"], repro=ran)
    assert "none of the patch's tests fails on dev" in d.reason


def _bug_pack_in(mono, rel: str, title: str) -> str:
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    repo = Path(mono["out"]).parent / "mono"
    f = Finding(id=f"llm:{rel}", type="bug", severity="MEDIUM", repo="mono", file_path=str(repo / rel),
                line=1, title=title, description="d", evidence="e", recommendation="r", source="llm")
    [pack] = emit_packs_from_findings([f], output_dir=mono["out"], kind="nightly", run_id="run-3")
    return pack.work_item_id


def test_a_pack_never_resolves_on_another_packs_test(mono) -> None:
    from auditor.agent_pack import load_pack

    other = _bug_pack_in(mono, "svc/app/lease_vetting.py", "lease_vetting lets a metadata address through")
    body = _post(patch=FIX + NEW_TEST, pack_ids=[mono["pack"], other])
    by_id = {p["id"]: p for p in body["packs"]}
    assert by_id[mono["pack"]]["status"] == "resolved" and by_id[mono["pack"]]["evidence"] == "repro"
    assert by_id[other]["status"] == "unverified" and "none is this pack's own" in by_id[other]["reason"], by_id[other]
    assert by_id[other]["evidence_record"]["repro"]["scoped_out"] == ["svc/tests/test_calc.py::test_add"]
    assert load_pack(mono["out"], other)["status"] == "unverified"
    # alone, it is judged on its own tests too: a diff fixing two things can't let one fix vouch for the other
    alone = _post(patch=FIX + NEW_TEST, pack_id=other)
    assert alone["pack"]["status"] == "unverified" and "none is this pack's own" in alone["pack"]["reason"]
    # naming the test is how a pack claims one that reaches its code without naming its module
    named = _post(patch=FIX + NEW_TEST, pack_id=other, pack_tests={other: ["svc/tests/test_calc.py"]})
    assert named["pack"]["status"] == "resolved" and named["pack"]["evidence"] == "repro"
    # and a pack whose module the test names is unaffected
    own = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    assert own["pack"]["status"] == "resolved" and own["pack"]["evidence"] == "repro"


def test_pack_tests_names_a_packs_evidence_and_refuses_strangers(mono) -> None:
    other = _bug_pack_in(mono, "svc/app/lease_vetting.py", "lease_vetting lets a metadata address through")
    body = _post(patch=FIX + NEW_TEST, pack_ids=[mono["pack"], other],
                 pack_tests={other: ["svc/tests/test_calc.py::test_add"]})
    assert [p["status"] for p in body["packs"]] == ["resolved", "resolved"]
    resp = _client().post("/audit/validate_patch", json={
        "repo": "mono", "patch": FIX, "pack_ids": [mono["pack"]], "pack_tests": {"pack-typo": ["t.py"]}})
    assert resp.status_code == 422 and "pack-typo" in resp.text


def test_a_replay_that_shows_only_some_of_its_packs_is_not_recorded_for_merge_trust(mono) -> None:
    """Decide takes a PR's tier from the packs recorded on its diff: one left out would let the PR merge at the rank of
    the lower packs beside it."""
    from auditor import merge_trust

    record = Path(mono["out"]) / merge_trust.RECORD_NAME
    other = _bug_pack_in(mono, "svc/app/lease_vetting.py", "lease_vetting lets a metadata address through")
    ids = [mono["pack"], other]
    _post(patch=FIX + NEW_TEST, pack_ids=ids, pack_tests={other: ["svc/tests/test_calc.py"]})
    assert len(record.read_text().splitlines()) == 1
    later = FIX.replace("a + b", "b + a") + NEW_TEST  # what a follow-up session pushed
    body = _post(patch=later, pack_ids=ids, replay=True)
    assert body["passed"] and [p.get("stays") for p in body["packs"]] == [None, "resolved"], body["packs"]
    assert other in body["merge_trust_note"] and len(record.read_text().splitlines()) == 1
    # with every pack shown again, it is recorded
    body = _post(patch=later, pack_ids=ids, pack_tests={other: ["svc/tests/test_calc.py"]}, replay=True)
    assert "merge_trust_note" not in body and len(record.read_text().splitlines()) == 2


def test_a_bare_test_list_names_the_one_pack_and_is_refused_for_several(mono) -> None:
    other = _bug_pack_in(mono, "svc/app/lease_vetting.py", "lease_vetting lets a metadata address through")
    named = _post(patch=FIX + NEW_TEST, pack_id=other, pack_tests=["svc/tests/test_calc.py"])
    assert named["pack"]["status"] == "resolved" and named["pack"]["evidence"] == "repro"
    for ids in ({"pack_ids": [mono["pack"], other]}, {}):
        resp = _client().post("/audit/validate_patch", json={
            "repo": "mono", "patch": FIX, "pack_tests": ["svc/tests/test_calc.py"], **ids})
        assert resp.status_code == 422, resp.text


def test_pack_tests_name_parametrized_cases_and_class_tests(tmp_path: Path) -> None:
    ids = ["tests/test_x.py::test_y[case1]", "tests/test_x.py::test_y[a::b]", "tests/test_x.py::test_y2",
           "tests/test_x.py::TestC::test_m[1]", "tests/test_x.py::TestC::test_n", "tests/test_z.py::test_y"]
    repro = evidence.ReproResult(tool="pytest", patched=dict.fromkeys(ids, "passed"), base=dict.fromkeys(ids, "failed"))
    pack = _pack_at("app/x.py")

    def kept(*named: str) -> list[str]:
        return evidence.for_pack(repro, pack, tmp_path, named=list(named)).repro

    assert kept("tests/test_x.py::test_y") == ["tests/test_x.py::test_y[a::b]", "tests/test_x.py::test_y[case1]"]
    assert kept("tests/test_x.py::test_y[case1]") == ["tests/test_x.py::test_y[case1]"]  # exact ids still work
    assert kept("tests/test_x.py::TestC") == ["tests/test_x.py::TestC::test_m[1]", "tests/test_x.py::TestC::test_n"]
    assert kept("tests/test_x.py::TestC::test_m") == ["tests/test_x.py::TestC::test_m[1]"]
    assert kept("tests/test_x.py::test_y2") == ["tests/test_x.py::test_y2"]
    assert kept("tests/test_z.py") == ["tests/test_z.py::test_y"]
    # never a partial name, a bare test name, or a prefix of the file path
    assert kept("tests/test_x.py::test", "test_y", "tests/test_x", "tests") == []


def test_the_evidence_says_whether_the_tests_were_named_or_matched(mono) -> None:
    """#1649: recorded for each kind that rests on tests, so the share credited by a match can be followed."""
    from auditor.agent_pack import load_pack

    def stored(pid: str) -> str | None:
        return load_pack(mono["out"], pid)["verification"]["evidence"].get("tests_from")

    other = _bug_pack_in(mono, "svc/app/lease_vetting.py", "lease_vetting lets a metadata address through")
    _post(patch=FIX + NEW_TEST, pack_ids=[mono["pack"], other], pack_tests={other: ["svc/tests/test_calc.py"]})
    assert (stored(mono["pack"]), stored(other)) == ("matched", "named")
    # a waiver rests on no test, named or not
    waived = _bug_pack_in(mono, "svc/app/gpu_lease.py", "the lease is never released")
    body = _post(patch=FIX, pack_id=waived, pack_tests={waived: ["svc/tests/test_calc.py"]}, evidence_waiver=WAIVER)
    assert body["pack"]["evidence"] == "waiver" and stored(waived) is None


@pytest.mark.parametrize(("named", "want"), [(None, "whole_run"), (["svc/tests/test_calc.py"], "named")])
def test_evidence_from_the_projects_own_run_is_never_called_matched(mono, monkeypatch, named, want) -> None:
    for kind in ("tests", "test_only", "structure"):
        monkeypatch.setattr(evidence, "decide", lambda *a, kind=kind, **k: evidence.Decision(
            "resolved", kind, "ran", {"kind": kind}))
        body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"], **({"pack_tests": named} if named else {}))
        assert body["evidence"]["tests_from"] == want, kind


def test_old_evidence_reads_as_not_recorded_never_as_matched() -> None:
    assert evidence.tests_from({"kind": "repro", "repro": {"repro": ["t::a"]}}) == "not_recorded"
    assert evidence.tests_from({"kind": "repro", "tests_from": "matched"}) == "matched"
    assert [evidence.tests_from(e) for e in ({"kind": "waiver"}, {"kind": "none"}, {}, None)] == [""] * 4


# A source file that only its name makes a test (#1649); which files those are: test_sources_named_as_tests.
NAMED = "svc/app/test_env.py"
SOURCE = "def ready(n):\n    return n > 1  # bug\n"
FIXED = "def ready(n):\n    return n > 0\n"
IMPORTER = "from app import test_env\n\n\ndef go(n):\n    return test_env.ready(n)\n"
READY_TEST = "from app.test_env import ready\n\n\ndef test_one_is_ready():\n    assert ready(1)\n"


def _diff(path: str, before: str, after: str) -> str:
    old = f"a/{path}" if before else "/dev/null"
    return "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True), old, f"b/{path}"))


@pytest.fixture()
def named_source(mono) -> Path:
    """``mono`` with a source file named like a test, and a module that imports it."""
    root = Path(mono["out"]).parent / "mono"
    _write(root, {NAMED: SOURCE, "svc/app/run.py": IMPORTER})
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "a source file named like a test")
    return root


def _judge(mono, patch: str, **body) -> dict:
    return _post(patch=patch, pack_id=_bug_pack_in(mono, NAMED, "one worker is never ready"), **body)


def test_a_fix_to_a_source_file_named_like_a_test_is_proven_by_its_own_test(mono, named_source) -> None:
    body = _judge(mono, _diff(NAMED, SOURCE, FIXED) + _diff("svc/tests/test_ready.py", "", READY_TEST))
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    assert body["evidence"]["repro"]["repro"] == ["svc/tests/test_ready.py::test_one_is_ready"]
    assert body["evidence"]["changed_paths"] == {"tests": ["svc/tests/test_ready.py"], "non_code": [], "code": [NAMED]}


def test_a_bug_pack_citing_one_needs_a_test_that_fails_without_the_fix(mono, named_source) -> None:
    body = _judge(mono, _diff(NAMED, SOURCE, FIXED))  # it used to resolve as "the cited test is changed"
    assert body["pack"]["status"] == "unverified" and "no test added" in body["pack"]["reason"], body["pack"]


def test_a_function_the_patch_adds_to_one_is_still_a_new_api_not_a_bug(mono, named_source) -> None:
    added = SOURCE + "\n\ndef frobnicate():\n    return 1\n"
    test = "from app import test_env\n\n\ndef test_frob():\n    assert test_env.frobnicate() == 1\n"
    body = _judge(mono, _diff(NAMED, SOURCE, added) + _diff("svc/tests/test_frob.py", "", test))
    assert body["pack"]["status"] == "unverified" and "frobnicate" in body["pack"]["reason"], body["pack"]


def test_a_patch_cannot_change_what_its_own_files_count_as(mono, named_source) -> None:
    # source stays source with a test function put in it
    as_test = FIXED + "\n\ndef test_ready():\n    assert ready(1)\n"
    body = _judge(mono, _diff(NAMED, SOURCE, as_test))
    assert body["pack"]["status"] == "unverified" and body["evidence"]["changed_paths"]["code"] == [NAMED], body["pack"]

    # a test helper stays test material with a source import of it added: were it left as dev has it, a change to the
    # helper alone would make the test fail there
    helper, better = "def expected():\n    return 9\n", "def expected():\n    return 0\n"
    test = ("from app.calc import add\nfrom app.test_helper import expected\n\n\n"
            "def test_zero():\n    assert add(0, 0) == expected()\n")
    _write(named_source, {"svc/app/test_helper.py": helper})
    _git(named_source, "add", ".")
    _git(named_source, "commit", "-qm", "a helper only tests use")
    body = _judge(mono, _diff("svc/app/test_helper.py", helper, better) + _diff("svc/tests/test_zero.py", "", test)
                  + _diff("svc/app/run.py", IMPORTER, "from app import test_helper  # noqa: F401\n" + IMPORTER),
                  pack_tests=["svc/tests/test_zero.py"])
    assert body["passed"] and body["pack"]["status"] == "unverified", body["pack"]
    assert "svc/app/test_helper.py" in body["evidence"]["changed_paths"]["tests"]


def test_a_replayed_fix_to_one_is_seen_as_already_on_dev(mono, named_source) -> None:
    from auditor.validate_base import already_on_dev, resolve_base

    (named_source / NAMED).write_text(FIXED)
    _git(named_source, "commit", "-qam", "fix")
    tip, when, patch = resolve_base(named_source), "2090-01-01T00:00:00+00:00", _diff(NAMED, SOURCE, FIXED)
    assert already_on_dev(tip, patch, when, frozenset({NAMED}))["commit"] == tip.sha
    assert already_on_dev(tip, patch, when) is None


TWO_TESTS = ("--- /dev/null\n+++ b/svc/tests/test_calc.py\n@@ -0,0 +1,10 @@\n+import pytest\n+from app.calc import add\n"
             "+\n+\n+@pytest.mark.parametrize('a', [2, 3])\n+def test_add(a):\n+    assert add(a, 3) == a + 3\n"
             "+\n+def test_other():\n+    assert add(1, 1) == 2\n")


def test_pack_tests_narrow_a_lone_packs_evidence(mono) -> None:
    body = _post(patch=FIX + TWO_TESTS, pack_id=mono["pack"],
                 pack_tests={mono["pack"]: ["svc/tests/test_calc.py::test_add"]})
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body["pack"]
    rec = body["evidence"]["repro"]
    assert rec["repro"] == ["svc/tests/test_calc.py::test_add[2]", "svc/tests/test_calc.py::test_add[3]"]
    assert rec["scoped_out"] == ["svc/tests/test_calc.py::test_other"]
    # naming only a test that isn't the repro leaves the lone pack unverified, as for a listed one
    body = _post(patch=FIX + TWO_TESTS, pack_id=mono["pack"], pack_tests={mono["pack"]: ["svc/tests/test_x.py"]})
    assert body["pack"]["status"] == "unverified" and "pack_tests" in body["pack"]["reason"], body["pack"]


def test_a_test_id_with_spaces_in_its_param_is_read_whole() -> None:
    # pytest keeps a parametrize id as given: "has space" stays in the id. Read as \S+, the line never
    # matched, so argus-survey's refusal cases with spaced ids were never counted as repros.
    out = ("PASSED tests/t.py::test_x[plain]\n"
           "FAILED tests/t.py::test_x[has space] - AssertionError: boom - more\n"
           "ERROR tests/t.py::TestC::test_y[a b c]\n"
           "SUBFAILED[msg] (i=1) tests/t.py::test_z[sub case] - x\n")
    assert evidence.parse_pytest_outcomes(out) == {
        "tests/t.py::test_x[plain]": "passed", "tests/t.py::test_x[has space]": "failed",
        "tests/t.py::TestC::test_y[a b c]": "error", "tests/t.py::test_z[sub case]": "failed"}
def test_a_pack_about_a_test_is_proven_by_changing_that_test(tmp_path: Path) -> None:
    # argus-puppet: eight packs citing test files each resolved as `repro` on three code fixes' tests in the diff.
    pack = _pack_at("/m/argus-puppet/tests/test_cli.py")
    other = evidence.ReproResult(tool="pytest", patched={"tests/test_extract.py::t": "passed"},
                                 base={"tests/test_extract.py::t": "failed"})
    counts = {"passed": 5, "failed": 0}
    changed = ["src/argus_puppet/extract.py", "tests/test_extract.py", "tests/test_cli.py"]
    d = evidence.decide(pack, tool="pytest", changed=changed, repro=other, tests=counts)
    assert (d.status, d.kind) == ("resolved", "test_only")
    d = evidence.decide(pack, tool="pytest", changed=changed[:2], repro=other, tests=counts)
    assert d.status == "unverified" and "test_cli.py" in d.reason  # someone else's repro proves nothing here


def _owner_trees(tmp_path: Path, dev: str, patched: str, other: str = "") -> tuple[Path, Path]:
    roots = []
    for tag, src in (("dev", dev), ("patched", patched)):
        root = tmp_path / tag
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "mod.py").write_text(src, encoding="utf-8")
        (root / "pkg" / "other.py").write_text(other, encoding="utf-8")
        roots.append(root)
    return roots[1], roots[0]


def test_a_common_keyword_the_patch_adds_to_its_function_is_new_api(tmp_path: Path) -> None:
    """#283: "timeout" used anywhere in dev made a keyword the patch adds to f() look old, so a test calling
    f(timeout=5) resolved as repro. The keyword is judged against f itself."""
    patched, dev = _owner_trees(tmp_path, "def f(x):\n    return x\n", "def f(x, timeout=None):\n    return x\n",
                          other="timeout = 3\n\ndef g(timeout):\n    return timeout\n")
    msgs = {"t.py::test_kw": "TypeError: f() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t.py::test_kw": "timeout"}


def test_a_keyword_the_patch_allows_on_a_positional_only_parameter_is_new_api(tmp_path: Path) -> None:
    """A parameter before "/" can't be passed by name. Behind a functools.wraps wrapper Python words the refusal as an
    unexpected keyword, and dev looked as if it took one."""
    deco = ("import functools\n\ndef deco(fn):\n    @functools.wraps(fn)\n    def w(*a{kw}):\n        return fn(*a{kw})\n"
            "    return w\n\n@deco\n")
    patched, dev = _owner_trees(tmp_path, deco.format(kw="") + "def f(timeout, /):\n    return timeout\n",
                                deco.format(kw=", **kw") + "def f(timeout):\n    return timeout\n")
    msgs = {"t.py::test_kw": "TypeError: f() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t.py::test_kw": "timeout"}


def test_a_keyword_dev_already_accepts_is_still_a_real_failure(tmp_path: Path) -> None:
    patched, dev = _owner_trees(tmp_path, "def f(x, **kw):\n    return x\n", "def f(x, timeout=None, **kw):\n    return x\n")
    msgs = {"t.py::test_kw": "TypeError: f() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {}


_OTHER_INITS = "class Other:\n    def __init__(self, retry_budget, **kw):\n        pass\n\nretry_budget = 1\n"


@pytest.mark.parametrize(("dev", "patched", "owner"), [
    ("class C:\n    def __init__(self):\n        pass\n",
     "class C:\n    def __init__(self, retry_budget=0):\n        pass\n", "C.__init__"),
    ("@dataclass\nclass C:\n    a: int = 0\n",
     "@dataclass\nclass C:\n    a: int = 0\n    retry_budget: int = 0\n", "C.__init__"),
    ("class C(NamedTuple):\n    a: int = 0\n",
     "class C(NamedTuple):\n    a: int = 0\n    retry_budget: int = 0\n", "C.__new__"),
    ("@dataclass\nclass Base:\n    a: int = 0\n\n@dataclass\nclass C(Base):\n    pass\n",
     "@dataclass\nclass Base:\n    retry_budget: int = 0\n\n@dataclass\nclass C(Base):\n    pass\n", "C.__init__"),
    ("class C:\n    def run(self):\n        pass\n\nclass D:\n    def run(self, **kw):\n        pass\n",
     "class C:\n    def run(self, retry_budget=0):\n        pass\n\nclass D:\n    def run(self, **kw):\n        pass\n",
     "C.run"),
    ("def make():\n    class C:\n        def __init__(self):\n            pass\n    return C\n",
     "def make():\n    class C:\n        def __init__(self, retry_budget=0):\n            pass\n    return C\n",
     "make.<locals>.C.__init__"),
    ("@dataclass\nclass C:\n    retry_budget: ClassVar[int] = 0\n",
     "@dataclass\nclass C:\n    retry_budget: int = 0\n", "C.__init__"),
    ("@dataclass\nclass C:\n    retry_budget: int = field(init=False, default=0)\n",
     "@dataclass\nclass C:\n    retry_budget: int = 0\n", "C.__init__"),
    ("@dataclass\nclass C:\n    retry_budget = 0\n",
     "@dataclass\nclass C:\n    retry_budget: int = 0\n", "C.__init__"),
    ("@attr.s\nclass C:\n    a = attr.ib()\n",
     "@attr.s\nclass C:\n    a = attr.ib()\n    retry_budget = attr.ib(default=0)\n", "C.__init__"),
    ("class Base(NamedTuple):\n    a: int = 0\n\nclass C(Base):\n    pass\n",
     "class Base(NamedTuple):\n    a: int = 0\n\nclass C(Base):\n    retry_budget: int = 0\n", "C.__new__"),
], ids=["init", "dataclass", "namedtuple", "inherited-field", "method", "local-class", "classvar", "init-false",
        "plain-attribute", "attrs", "namedtuple-subclass"])
def test_a_keyword_is_judged_on_the_class_the_message_names(tmp_path: Path, dev: str, patched: str, owner: str) -> None:
    """Another class's ``__init__`` (or ``run``) taking the name or ``**kw`` says nothing about C's: a test that
    fails on dev only for the argument the patch adds to C is no repro."""
    patched_root, dev_root = _owner_trees(tmp_path, dev, patched, other=_OTHER_INITS)
    msgs = {"t::kw": f"TypeError: {owner}() got an unexpected keyword argument 'retry_budget'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "retry_budget"}


def test_a_same_named_class_elsewhere_does_not_answer_for_the_one_changed(tmp_path: Path) -> None:
    dev = "class C:\n    def __init__(self):\n        pass\n"
    patched_root, dev_root = _owner_trees(tmp_path, dev, dev.replace("(self)", "(self, retry_budget=0)"),
                                          other="class C:\n    def __init__(self, **kw):\n        pass\n")
    msgs = {"t::kw": "TypeError: C.__init__() got an unexpected keyword argument 'retry_budget'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "retry_budget"}


def test_a_base_is_the_one_in_the_class_own_file(tmp_path: Path) -> None:
    dev = "@dataclass\nclass Base:\n    a: int = 0\n\n@dataclass\nclass C(Base):\n    b: int = 0\n"
    patched_root, dev_root = _owner_trees(tmp_path, dev, dev + "    retry_budget: int = 0\n",
                                          other="@dataclass\nclass Base:\n    retry_budget: int = 0\n")
    msgs = {"t::kw": "TypeError: C.__init__() got an unexpected keyword argument 'retry_budget'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "retry_budget"}


@pytest.mark.parametrize("other", ["retry_budget = 1\n", "def f(**kw):\n    return kw\n\nretry_budget = 1\n"])
def test_a_keyword_added_to_a_function_the_patch_moves_is_new_api(tmp_path: Path, other: str) -> None:
    patched_root, dev_root = _owner_trees(tmp_path, "def f():\n    pass\n", "from pkg.new import f\n", other=other)
    (patched_root / "pkg" / "new.py").write_text("def f(retry_budget=0):\n    pass\n", encoding="utf-8")
    msgs = {"t::kw": "TypeError: f() got an unexpected keyword argument 'retry_budget'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "retry_budget"}


def test_one_keyword_that_fails_many_tests_is_looked_up_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import ast

    patched_root, dev_root = _owner_trees(tmp_path, "def f():\n    pass\n", "def f(frob=0):\n    pass\n")
    parsed: list[str] = []
    real = ast.parse
    monkeypatch.setattr(ast, "parse", lambda src, *a, **kw: parsed.append(src) or real(src, *a, **kw))
    msgs = {f"t::{i}": "TypeError: f() got an unexpected keyword argument 'frob'" for i in range(20)}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == dict.fromkeys(msgs, "frob")
    assert len(parsed) == 4  # two files on each side


def test_a_keywords_owner_in_an_unparsable_file_does_not_decide(tmp_path: Path) -> None:
    deep = "def f(x):\n    pass\nx = " + "-" * 200000 + "1\n"  # ast.parse raises MemoryError
    patched_root, dev_root = _owner_trees(tmp_path, deep, deep.replace("f(x)", "f(x, frob=0)"))
    msgs = {"t::kw": "TypeError: f() got an unexpected keyword argument 'frob'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "frob"}  # by the vocabulary


def test_a_wrong_keyword_devs_own_code_passes_is_still_a_real_failure(tmp_path: Path) -> None:
    """The bug is the call, and the fix corrects it: C never takes the name on either side."""
    cls = "class C:\n    def __init__(self, budget=0):\n        pass\n\ndef build():\n    return C({}=1)\n"
    patched_root, dev_root = _owner_trees(tmp_path, cls.format("retry_budget"), cls.format("budget"), other="")
    msgs = {"t::kw": "TypeError: C.__init__() got an unexpected keyword argument 'retry_budget'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {}


@pytest.mark.parametrize(("source", "call", "owner"), [
    ("class C:\n    def __init__(self{}):\n        pass\n", "C(frob=1)", "C.__init__"),
    ("@dataclass\nclass C:\n    a: int = 0{}\n", "mod.C(frob=1)", "C.__init__"),
    ("def f(a=0{}):\n    pass\n", "f(frob=1)", "f"),
], ids=["init", "dataclass", "function"])
def test_a_keyword_devs_own_code_already_passes_is_a_real_failure(tmp_path: Path, source: str, call: str,
                                                                  owner: str) -> None:
    """dev's own call crashes, and the fix makes the owner take the keyword: a fixed bug, not a new API."""
    added = "\n    frob: int = 0" if "dataclass" in source else ", frob=0"
    patched_root, dev_root = _owner_trees(tmp_path, source.format(""), source.format(added),
                                          other=f"from pkg import mod\nfrom pkg.mod import *\n\ndef use():\n    {call}\n")
    msgs = {"t::kw": f"TypeError: {owner}() got an unexpected keyword argument 'frob'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {}


@pytest.mark.parametrize(("source", "caller", "owner"), [
    ("class C:\n    def get(self{}):\n        pass\n", "import requests\nrequests.get(timeout=1)\n", "C.get"),
    ("def run(a=0{}):\n    pass\n", "from subprocess import run\nrun(timeout=1)\n", "run"),
    ("def run(a=0{}):\n    pass\n", "import subprocess\nsubprocess.run(timeout=1)\n", "run"),
    ("class C:\n    def __init__(self{}):\n        pass\n", "from lib import C\nC(timeout=1)\n", "C.__init__"),
    ("class C:\n    def __init__(self{}):\n        pass\n", "import lib\nlib.C(timeout=1)\n", "C.__init__"),
], ids=["method", "imported", "function-of-a-module", "imported-class", "class-of-a-module"])
def test_a_call_of_something_elses_same_name_does_not_make_a_keyword_old(tmp_path: Path, source: str, caller: str,
                                                                         owner: str) -> None:
    patched_root, dev_root = _owner_trees(tmp_path, source.format(""), source.format(", timeout=None"), other=caller)
    msgs = {"t::kw": f"TypeError: {owner}() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "timeout"}


def test_a_call_to_another_local_class_of_the_same_name_does_not_make_a_keyword_old(tmp_path: Path) -> None:
    """``from pkg.other import C; C(frob=1)`` is not a call to ``pkg.mod.C``: adding ``frob`` to the latter is new API."""
    patched_root, dev_root = _owner_trees(tmp_path, "class C:\n    def __init__(self):\n        pass\n",
                                          "class C:\n    def __init__(self, frob=0):\n        pass\n",
                                          other="class C:\n    def __init__(self):\n        pass\n")
    (dev_root / "pkg" / "use.py").write_text("from pkg.other import C\nC(frob=1)\n", encoding="utf-8")
    (patched_root / "pkg" / "use.py").write_text("from pkg.other import C\nC(frob=1)\n", encoding="utf-8")
    msgs = {"t::kw": "TypeError: C.__init__() got an unexpected keyword argument 'frob'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "frob"}


def test_a_nested_third_party_name_does_not_make_an_import_local(tmp_path: Path) -> None:
    """``vendor/subprocess/`` is not the top-level ``subprocess`` module, so ``from subprocess import run`` stays outside."""
    patched_root, dev_root = _owner_trees(tmp_path, "def run(a=0):\n    pass\n",
                                          "def run(a=0, timeout=None):\n    pass\n",
                                          other="from subprocess import run\nrun(timeout=1)\n")
    for root in (dev_root, patched_root):
        nested = root / "vendor" / "subprocess"
        nested.mkdir(parents=True)
        (nested / "x.py").write_text("x = 1\n", encoding="utf-8")
    msgs = {"t::kw": "TypeError: run() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::kw": "timeout"}


def test_a_name_neither_sides_owner_has_is_looked_up_in_the_whole_code(tmp_path: Path) -> None:
    """The patch adds it where the source doesn't show the owner taking it: new all the same when dev never says it."""
    patched_root, dev_root = _owner_trees(tmp_path, "class C:\n    pass\n",
                                          "class C:\n    pass\n\ndef frob(c):\n    return 1\n\nsetattr(C, frob.__name__, frob)\n")
    msgs = {"t::a": "AttributeError: 'C' object has no attribute 'frob'"}
    assert evidence.new_api_failures(msgs, patched_root, dev_root) == {"t::a": "frob"}


def test_an_attribute_is_judged_on_the_class_the_message_names(tmp_path: Path) -> None:
    patched, dev = _owner_trees(tmp_path, "class Client:\n    def get(self):\n        return 1\n",
                          "class Client:\n    def get(self):\n        return 1\n\n    def parse(self):\n        return 2\n",
                          other="def parse(s):\n    return s\n")
    msgs = {"t.py::test_a": "AttributeError: 'Client' object has no attribute 'parse'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t.py::test_a": "parse"}
    # set on self in dev already: the patch didn't add it, so the failure is a real one
    patched, dev = _owner_trees(tmp_path / "b", "class Client:\n    def __init__(self):\n        self.parse = None\n",
                          "class Client:\n    def __init__(self):\n        self.parse = len\n")
    assert evidence.new_api_failures(msgs, patched, dev) == {}


def test_a_word_only_in_dev_comments_or_strings_is_not_already_used(tmp_path: Path) -> None:
    patched, dev = _owner_trees(tmp_path, "# frobnicate later\nMSG = 'frobnicate'\n",
                          "def frobnicate():\n    return 1\n")
    msgs = {"t.py::test_n": "NameError: name 'frobnicate' is not defined"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t.py::test_n": "frobnicate"}


def test_an_owner_past_the_vocabulary_cap_still_decides(tmp_path: Path, monkeypatch) -> None:
    """With f() left out of the sources, "timeout" used elsewhere on dev would make the patch's keyword look old."""
    real_walk = evidence.os.walk
    monkeypatch.setattr(evidence.os, "walk", lambda root, *a, **k: (
        (d, sorted(dirs), sorted(files)) for d, dirs, files in real_walk(root, *a, **k)))
    dev, patched = tmp_path / "dev", tmp_path / "patched"
    files = {f"{i:04d}.py": "timeout = 1\n" for i in range(5000)}
    _write(dev, {**files, "z.py": "def f(x):\n    return x\n"})
    _write(patched, {**files, "z.py": "def f(x, timeout=None):\n    return x\n"})
    msgs = {"t::n": "TypeError: f() got an unexpected keyword argument 'timeout'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t::n": "timeout"}


def test_an_owner_outside_the_code_falls_back_to_the_vocabulary(tmp_path: Path) -> None:
    """'dict' is no class of the repo's: the owner can't decide, so the old whole-code rule does."""
    patched, dev = _owner_trees(tmp_path, "x = {}\n", "x = {}\n\ndef setup(d):\n    d.setup = 1\n")
    msgs = {"t.py::test_d": "AttributeError: 'dict' object has no attribute 'setup'"}
    assert evidence.new_api_failures(msgs, patched, dev) == {"t.py::test_d": "setup"}


# ── untrusted test paths, inherited attributes, docs-only patches on code packs ──────────────────────────

def test_repro_test_sources_skips_symlink_loops_and_nul_paths(tmp_path: Path) -> None:
    _write(tmp_path, {"tests/test_ok.py": "def test_ok():\n    pass\n"})
    (tmp_path / "tests" / "test_loop.py").symlink_to("test_loop.py")  # a patch can add a symlink to itself
    out = evidence.repro_test_sources(tmp_path, [], ["tests/test_loop.py", "tests/test_\0nul.py", "tests/test_ok.py"])
    assert [f["path"] for f in out] == ["tests/test_ok.py"]


def test_owner_has_follows_local_bases() -> None:
    src = [("m.py", ("class Base:\n    def setup(self):\n        self.x = 1\n\n"
                     "class Sub(Base):\n    pass\n\n"
                     "class Plain:\n    y = 2\n\n"
                     "class Ext(SomeLibraryModel):\n    pass\n"))]
    assert evidence._owner_has(src, "Sub", "x") is True        # set by the base: not missing on Sub
    assert evidence._owner_has(src, "Plain", "x") is False      # whole MRO inspected, nowhere defined
    assert evidence._owner_has(src, "Ext", "x") is None         # the base isn't here: can't decide
    assert evidence._owner_has(src, "Nowhere", "x") is None


def test_owner_has_ignores_method_locals_and_nested_defs() -> None:
    src = [("m.py", ("class C:\n    y: int = 0\n    if True:\n        z = 1\n\n"
                     "    def run(self, other):\n        x = 1\n        def helper():\n            pass\n"
                     "        other.w = 2\n        def inner():\n            self.v = 3\n        return x\n"
                     "    @classmethod\n    def make(cls):\n        cls.u = 4\n"))]

    def has(n: str) -> bool | None:
        return evidence._owner_has(src, "C", n)

    assert has("x") is False        # a method's local variable is not an attribute
    assert has("helper") is False   # nor a def nested in a method
    assert has("w") is False        # a store on another object
    assert (has("y"), has("z"), has("run")) == (True, True, True)  # class-level names, guarded ones too
    assert (has("v"), has("u")) == (True, True)  # self.<name> (in a closure too) and cls.<name>


def test_owner_has_skips_comprehension_targets_and_unparsable_files() -> None:
    """A comprehension's variable is no class attribute, and a file too deep to parse is skipped, not fatal
    (#42479bbdbb, #1b17e071c6)."""
    deep = "x = " + "-" * 200000 + "1\n"  # ast.parse raises MemoryError ("parser stack overflowed")
    src = [("deep.py", "class C:\n    pass\n" + deep), ("m.py", "class C:\n    xs = [i for i in range(3)]\n"),
           ("g.py", "class G:\n    def __getattribute__(self, n):\n        return 1\n")]
    assert evidence._owner_has(src, "C", "i") is False
    assert evidence._owner_has(src, "C", "xs") is True
    assert evidence._owner_has(src, "G", "anything") is True


CODE_PACK = {**BUG, "location": {"file_path": "svc/app/calc.py"}}
TEST_PACK = {**BUG, "location": {"file_path": "svc/tests/test_calc.py"}}
CONFIG_PACK = {**BUG, "location": {"file_path": "deploy/compose.yaml"}}
CONTRACT_CONFIG = {**CONTRACT, "location": {"file_path": "deploy/compose.yaml"}}


@pytest.mark.parametrize("pack,status,kind", [
    (CODE_PACK, "unverified", "none"),     # a README edit doesn't fix calc.py, and skips no repro bar
    (TEST_PACK, "unverified", "none"),     # nor the test the pack cites
    (CONFIG_PACK, "unverified", "none"),   # a bug pack citing config still needs a repro
    (BUG, "unverified", "none"),           # cites nothing
    (CONTRACT_CONFIG, "resolved", "non_code"),
])
def test_docs_only_patch_resolves_only_a_pack_that_needs_no_repro(pack, status, kind) -> None:
    d = decide(pack, tool="pytest", changed=["README.md", "deploy/compose.yaml"], repro=None)
    assert (d.status, d.kind) == (status, kind), d.reason


def test_untouched_code_citation_blocks_docs_plus_repro_resolution() -> None:
    repro = evidence.ReproResult(
        tool="pytest",
        patched={"svc/tests/test_calc.py::test_doc": "passed"},
        base={"svc/tests/test_calc.py::test_doc": "failed"},
    )
    # A source module named like a test (with an absolute scan path) and a repo checked out under a /tests/ directory
    # are both code citations even when the patch leaves the cited file untouched.
    named_pack = {**BUG, "location": {"file_path": f"/m/r/{NAMED}"}}
    sources = frozenset({NAMED})
    d_docs = decide(named_pack, tool="pytest", changed=["README.md"], repro=None, sources=sources)
    assert d_docs.status == "unverified" and "cites test_env.py, code" in d_docs.reason

    d_repro = decide(named_pack, tool="pytest", changed=["README.md", "svc/tests/test_calc.py"], repro=repro,
                     sources=sources)
    assert d_repro.status == "unverified" and "cites test_env.py, code" in d_repro.reason

    under_tests = {
        **BUG,
        "repo": {"path": "/tmp/tests/myrepo"},
        "location": {"file_path": "/tmp/tests/myrepo/svc/app/calc.py"},
    }
    d_root = decide(under_tests, tool="pytest", changed=["README.md", "svc/tests/test_calc.py"], repro=repro)
    assert d_root.status == "unverified" and "cites calc.py, code" in d_root.reason

    anchored_by_name = {
        **BUG,
        "repo": {"name": "myrepo", "path": ""},
        "location": {"file_path": "/tmp/tests/myrepo/svc/app/calc.py"},
    }
    d_name = decide(anchored_by_name, tool="pytest", changed=["README.md", "svc/tests/test_calc.py"], repro=repro)
    assert d_name.status == "unverified" and "cites calc.py, code" in d_name.reason

    # A relative or nested test citation is never rewritten or satisfied by suffix-matching a shallower file.
    rel_test_pack = {
        **CONTRACT,
        "repo": {"name": "myrepo", "path": "/m/myrepo"},
        "location": {"file_path": "tests/test_env.py"},
    }
    d_rel_test = decide(
        rel_test_pack,
        tool="pytest",
        changed=["test_env.py", "helper.py", "tests/test_other.py"],
        repro=None,
        tests={"passed": 3, "failed": 0},
        sources=frozenset({"test_env.py"}),
    )
    assert d_rel_test.status == "unverified" and "which the patch doesn't change" in d_rel_test.reason

    nested_unanchored_test = {
        **CONTRACT,
        "repo": {"name": "foo", "path": ""},
        "location": {"file_path": "/mirrors/foo/foo/tests/unit/helper.py"},
    }
    d_nested = decide(
        nested_unanchored_test,
        tool="pytest",
        changed=["helper.py", "unit/helper.py", "tests/test_other.py"],
        repro=None,
        tests={"passed": 3, "failed": 0},
    )
    assert d_nested.status == "unverified" and "which the patch doesn't change" in d_nested.reason


def test_untouched_source_named_like_a_test_through_validate_patch(mono, named_source) -> None:
    only_test = _judge(
        mono,
        _diff("svc/tests/test_only_check.py", "", "def test_ok():\n    assert True\n"),
        pack_tests=["svc/tests/test_only_check.py"],
    )
    assert only_test["pack"]["status"] == "unverified"
    assert "cites test_env.py, code" in only_test["pack"]["reason"]

    doc_test = (
        "from pathlib import Path\n\n\n"
        "def test_doc():\n"
        "    assert Path(__file__).resolve().parents[1].joinpath('NOTES.md').is_file()\n"
    )
    docs_and_repro = _judge(
        mono,
        _diff("svc/NOTES.md", "", "doc\n") + _diff("svc/tests/test_doc.py", "", doc_test),
        pack_tests=["svc/tests/test_doc.py"],
    )
    assert docs_and_repro["pack"]["status"] == "unverified"
    assert "cites test_env.py, code" in docs_and_repro["pack"]["reason"]

    caller_fix = "from app import test_env\n\n\ndef go(n):\n    return test_env.ready(n + 1)\n"
    caller_test = "from app.run import go\n\n\ndef test_go():\n    assert go(1)\n"
    cross_file = _judge(
        mono,
        _diff("svc/app/run.py", IMPORTER, caller_fix) + _diff("svc/tests/test_go.py", "", caller_test),
        pack_tests=["svc/tests/test_go.py"],
    )
    assert cross_file["pack"]["status"] == "resolved" and cross_file["pack"]["evidence"] == "repro", cross_file["pack"]

    # An unanchored absolute citation to svc/app/test_env.py is not shadowed by a shallower test_env.py in the patch.
    from auditor.agent_pack import emit_packs_from_findings
    from auditor.contracts import Finding

    f_unanchored = Finding(
        id="llm:unanchored:1",
        type="bug",
        severity="HIGH",
        repo="mono",
        file_path="/work/mono/mono/svc/app/test_env.py",
        line=1,
        title="unanchored ready bug",
        description="d",
        evidence="e",
        recommendation="r",
        source="llm",
    )
    [unanchored_pack] = emit_packs_from_findings([f_unanchored], output_dir=mono["out"], kind="nightly", run_id="run-u")
    shallow = _post(
        patch=_diff("test_env.py", "", "def test_root():\n    assert True\n"),
        pack_id=unanchored_pack.work_item_id,
    )
    assert shallow["pack"]["status"] == "unverified" and "cites test_env.py, code" in shallow["pack"]["reason"]
