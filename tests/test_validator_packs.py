"""Regression tests for auditor/validator.py audit packs."""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import netns, validator
from auditor.contracts import ValidationResult
from auditor.validator import suggest_test_commands
from tests.toy_env import toy_python


def _py_repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    return tmp_path


def test_dotfile_paths_keep_their_leading_dot(tmp_path: Path) -> None:  # ceed0425f0
    repo = _py_repo(tmp_path)
    _, cmds = suggest_test_commands(repo, ".github/scripts/check.py")
    assert cmds[0] == "pytest .github/scripts/check.py -q --tb=short"
    _, cmds = suggest_test_commands(repo, "./.github/scripts/check.py")
    assert cmds[0] == "pytest .github/scripts/check.py -q --tb=short"
    _, cmds = suggest_test_commands(repo, "./pkg/mod.py")
    assert cmds[0] == "pytest pkg/mod.py -q --tb=short"


def test_repo_paths_are_shell_quoted(tmp_path: Path) -> None:  # 1718b6e688
    repo = _py_repo(tmp_path)
    evil = "a;curl x|sh;.py"
    _, cmds = suggest_test_commands(repo, evil)
    assert shlex.split(cmds[0])[:2] == ["pytest", evil]

    go = tmp_path / "go"
    go.mkdir()
    (go / "go.mod").write_text("module x\n", encoding="utf-8")
    _, cmds = suggest_test_commands(go, "$(touch pwned)/x.go")
    assert shlex.split(cmds[0]) == ["go", "test", "./$(touch pwned)/..."]

    web = tmp_path / "web"
    sub = web / "a b;id"
    sub.mkdir(parents=True)
    (web / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (sub / "package.json").write_text(json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}), encoding="utf-8")
    (sub / "package-lock.json").write_text("{}", encoding="utf-8")
    tool, cmds = suggest_test_commands(web, "a b;id/src/x.ts")
    assert tool == "npm_checks", cmds
    assert shlex.split(cmds[0]) == ["cd", "a b;id", "&&", "npm", "ci"]


def test_requirement_includes_cannot_leave_the_repo(tmp_path: Path) -> None:  # c762208d20
    host = tmp_path / "host"
    host.mkdir()
    (host / "netrc").write_text("machine x login me password hunter2\n", encoding="utf-8")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "svc").mkdir()
    (repo / "common.txt").write_text("httpx\n", encoding="utf-8")
    (repo / "svc" / "requirements.txt").write_text(
        f"fastapi\n-r ../../host/netrc\n-r {host / 'netrc'}\n-r ../common.txt\n", encoding="utf-8")
    lines = validator._requirement_lines(repo / "svc" / "requirements.txt")
    assert lines == ["fastapi", "httpx"]
    assert not any("hunter2" in ln for ln in lines)


# ── batch 2 ──────────────────────────────────────────────────────────────────

class _Repo:
    name = "mono"
    path = ""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


def _failing(out: str) -> ValidationResult:
    return ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["x"], raw_output=out)


def test_truncated_failure_list_never_becomes_a_pass(tmp_path: Path, monkeypatch) -> None:  # dfee834792
    # pytest counted 40 failures but the stored tail only shows one id, which also fails on base:
    # the other 39 were cut off and can't be compared, so the failure must stand.
    (tmp_path / "base").mkdir()
    patched = "FAILED tests/test_a.py::test_old - boom\n40 failed, 3 passed in 1.20s\n"
    base = "FAILED tests/test_a.py::test_old - boom\n1 failed, 42 passed in 1.10s\n"
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: ("ran", _failing(base)))
    res = validator._against_base(tmp_path, tmp_path, lambda: tmp_path / "base", Path(sys.executable), 30,
                                  _failing(patched), ".", [])
    assert not res.passed
    # a complete list is still judged against base as before
    res = validator._against_base(tmp_path, tmp_path, lambda: tmp_path / "base", Path(sys.executable), 30,
                                  _failing(base), ".", [])
    assert res.passed


def _judged(tmp_path: Path, monkeypatch, *, patched: str, base: str) -> ValidationResult:
    """validate_patch_tree's result when the patched tree's tests print *patched* and the base tree's *base*."""
    from auditor.config import RepoConfig

    trees = {name: tmp_path / name for name in ("patched", "base")}
    for name, tree in trees.items():
        _write(tree, {"pyproject.toml": "[project]\nname = 'x'\n", "app.py": f"V = {name!r}\n"})
    monkeypatch.setattr(validator, "ensure_test_venv", lambda *a, **k: (Path(sys.executable), ""))
    monkeypatch.setattr(validator, "_run_project_tests",
                        lambda where, *a, **k: ("ran", _failing(base if where == trees["base"] else patched)))
    return validator.validate_patch_tree(RepoConfig(name="x", path=str(trees["patched"])), trees["patched"], ["app.py"],
                                         cache_dir=tmp_path / "cache", base_tree=lambda: trees["base"])


def test_a_line_after_the_summary_never_hides_the_failures_it_counts(tmp_path: Path, monkeypatch) -> None:
    # stderr is stored after pytest's summary: "in 0.20s" there was read as a summary that counts no failure
    old = "FAILED tests/test_a.py::test_old - boom\n"
    base = f"{old}1 failed, 42 passed in 1.10s\n"
    assert _judged(tmp_path, monkeypatch, patched=base, base=base).passed   # the one failure is the base's too
    cut = f"{old}40 failed, 3 passed in 1.20s\nworker closed in 0.20s\n"
    assert not _judged(tmp_path, monkeypatch, patched=cut, base=base).passed


def test_a_full_output_still_opens_with_the_new_failures(tmp_path: Path, monkeypatch) -> None:
    end = "\nFAILED tests/test_a.py::test_v - boom\n1 failed in 1.10s\n"
    full = "x" * (8000 - len(end)) + end   # as much output as is stored
    res = _judged(tmp_path, monkeypatch, patched=full, base="1 passed in 1.00s\n")
    assert not res.passed and len(res.raw_output) <= 8000
    assert res.raw_output.startswith("== .\nnew failures from this patch: tests/test_a.py::test_v\n")
    assert res.raw_output.endswith(end)


def _py_and_npm(tmp_path: Path, monkeypatch, *, py: str, npm: str) -> str:
    """The stored output when a patch breaks a pytest project (which prints *py*) and an npm one (*npm*)."""
    from auditor import validate_node
    from auditor.config import RepoConfig

    trees = {name: tmp_path / name for name in ("patched", "base")}
    for name, tree in trees.items():
        _write(tree, {"pyproject.toml": "[project]\nname = 'x'\n", "app.py": f"V = {name!r}\n", "web/a.ts": "1\n"})
    monkeypatch.setattr(validator, "ensure_test_venv", lambda *a, **k: (Path(sys.executable), ""))
    monkeypatch.setattr(validator, "_run_project_tests",
                        lambda where, *a, **k: ("ran", _failing("1 passed in 1.00s\n" if where == trees["base"] else py)))
    node = ValidationResult(passed=False, tool=validate_node.TOOL, duration_ms=1, errors=["x"], raw_output=npm)
    monkeypatch.setattr(validate_node, "validate_node_projects",
                        lambda *a, **k: validate_node.NodeOutcome(ran=[("web", node)]))
    return validator.validate_patch_tree(
        RepoConfig(name="x", path=str(trees["patched"])), trees["patched"], ["app.py", "web/a.ts"],
        cache_dir=tmp_path / "cache", base_tree=lambda: trees["base"]).raw_output


_NPM_HEAD = "-- web npm run typecheck\nnew typecheck errors from this patch: src/a.ts TS2322\n"


def test_outputs_that_fit_together_are_stored_whole(tmp_path: Path, monkeypatch) -> None:
    py = "FAILED tests/test_a.py::test_v - boom\n1 failed in 1.10s\n"
    npm = _NPM_HEAD + "src/a.ts(1,1): error TS2322: the cause\n" + "y" * 6500
    out = _py_and_npm(tmp_path, monkeypatch, py=py, npm=npm)
    assert py in out and npm in out


def test_a_long_npm_output_still_says_what_the_patch_broke(tmp_path: Path, monkeypatch) -> None:
    py = "x" * 7900 + "\nFAILED tests/test_a.py::test_v - boom\n1 failed in 1.10s\n"
    out = _py_and_npm(tmp_path, monkeypatch, py=py, npm=_NPM_HEAD + "y" * 7900 + "\nlast line\n")
    assert len(out) <= 8000 and "== web\n" + _NPM_HEAD in out and out.endswith("last line\n")
    assert out.startswith("== .\nnew failures from this patch: tests/test_a.py::test_v\n") and "1 failed in 1.10s" in out


def test_fit_does_not_overflow_when_verdict_budget_is_two_chars(tmp_path: Path, monkeypatch) -> None:
    from auditor import validate_node
    from auditor.config import RepoConfig

    tree = tmp_path / "patched"
    _write(tree, {"web/a.ts": "1\n"})
    lbl = "w" * 7993  # "== " + lbl + "\n" is 7997 chars, leaving a 2-char share in the 8000-char budget
    npm = _NPM_HEAD + "ab"
    node = ValidationResult(passed=False, tool=validate_node.TOOL, duration_ms=1, errors=["x"], raw_output=npm)
    monkeypatch.setattr(validate_node, "validate_node_projects",
                        lambda *a, **k: validate_node.NodeOutcome(ran=[(lbl, node)]))
    out = validator.validate_patch_tree(
        RepoConfig(name="x", path=str(tree)), tree, ["web/a.ts"], cache_dir=tmp_path / "cache"
    ).raw_output
    assert out == f"== {lbl}\n{npm[-2:]}"


def test_non_utf8_tool_output_does_not_crash(tmp_path: Path) -> None:  # fab90fed3c
    code = "import sys; sys.stdout.buffer.write(b'caf\\xe9 \\xff\\n'); sys.stderr.buffer.write(b'\\xfe'); sys.exit(1)"
    res = validator._exec([sys.executable, "-c", code], cwd=tmp_path, tool="lint_only", timeout_s=30)
    assert not res.passed and "caf" in res.raw_output


def test_base_comparison_with_a_symlinked_tree(tmp_path: Path, monkeypatch) -> None:  # 1e7e56ae81
    real = tmp_path / "real"
    _write(real, {"svc/requirements.txt": "", "svc/app.py": ""})
    link = tmp_path / "link"
    link.symlink_to(real)
    root = validator.project_root(link, "svc/app.py")
    assert root == (real / "svc")
    (tmp_path / "base" / "svc").mkdir(parents=True)
    out = "FAILED tests/test_a.py::test_a - boom\n1 failed in 0.1s\n"
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: ("ran", _failing(out)))
    res = validator._against_base(link / "svc", link, lambda: tmp_path / "base", Path(sys.executable), 30,
                                  _failing(out), "svc", [])
    assert res.passed  # fails on base too: compared, not crashed on relative_to


def test_env_gap_seen_beyond_the_stored_tail(tmp_path: Path, monkeypatch) -> None:  # 1f10194ad4
    stdout = ("ERROR tests/test_a.py\nE   ModuleNotFoundError: No module named 'torch'\n"
              + "".join(f"ERROR tests/test_{i}.py - collection failed with a long message\n" for i in range(400))
              + "!!! Interrupted: 401 errors during collection !!!\n")
    monkeypatch.setattr(validator, "proc_run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, stdout, ""))
    outcome, res = validator._run_project_tests(tmp_path, Path(sys.executable), 30)
    assert outcome == "env_gap"
    assert len(res.raw_output) <= validator._OUTPUT_LIMIT


def test_deleted_py_file_still_tests_its_project(tmp_path: Path, monkeypatch) -> None:  # 1f23d7fbe3
    _write(tmp_path, {"a/pyproject.toml": "[project]\nname='a'\n", "a/tests/test_a.py": "",
                      "b/pyproject.toml": "[project]\nname='b'\n", "b/tests/test_b.py": "", "b/x.py": "X = 1\n"})
    tested: list[Path] = []
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (toy_python(), ""))

    def fake_tests(root, python, timeout_s, only=None):
        tested.append(root)
        return "ran", ValidationResult(passed=True, tool="pytest", duration_ms=1, errors=[], raw_output="ok")

    monkeypatch.setattr(validator, "_run_project_tests", fake_tests)
    linted: list[list[str]] = []
    monkeypatch.setattr(validator, "_lint_files", lambda tree, files, t: linted.append(files) or
                        ValidationResult(passed=True, tool="lint_only", duration_ms=1, errors=[], raw_output=""))
    validator.validate_patch_tree(_Repo(), tmp_path, ["a/mod.py", "b/x.py"], cache_dir=tmp_path / "cache")
    assert {p.name for p in tested} == {"a", "b"}
    assert linted == [["b/x.py"]]  # the deleted file isn't linted


def test_jest_expected_received_lines_are_kept() -> None:  # 2ae1af424c
    lines = ["    Expected: 5", '    Received: "foo"', "    at Object.<anonymous>"]
    assert validator._npm_summary(lines) == lines[:2]


def test_changed_file_names_are_never_lint_options(tmp_path: Path, monkeypatch) -> None:  # 31db570555
    seen: list[list[str]] = []
    monkeypatch.setattr(validator, "_exec", lambda cmd, **kw: seen.append(cmd) or
                        ValidationResult(passed=True, tool="lint_only", duration_ms=0, errors=[], raw_output=""))
    for ruff in ("/usr/bin/ruff", None):
        monkeypatch.setattr(validator.shutil, "which", lambda name, r=ruff: r)
        before = len(seen)
        validator._lint_files(tmp_path, ["--fix.py", "-", "ok.py"], 30)
        assert len(seen) == before + 1, f"no lint command ran with ruff={ruff}"  # 2f9424e5a5
    assert seen[0][0] == "ruff" and seen[1][1:3] == ["-m", "py_compile"]
    for cmd in seen:
        files = cmd[-3:]
        assert files == ["./--fix.py", "./-", "ok.py"], cmd


def test_empty_file_list_lints_nothing(tmp_path: Path, monkeypatch) -> None:  # 94eb95fb7c
    seen: list[list[str]] = []
    monkeypatch.setattr(validator, "_exec", lambda cmd, **kw: seen.append(cmd) or
                        ValidationResult(passed=False, tool="lint_only", duration_ms=0, errors=["x"], raw_output=""))
    for ruff in ("/usr/bin/ruff", None):
        monkeypatch.setattr(validator.shutil, "which", lambda name, r=ruff: r)
        assert validator._lint_files(tmp_path, [], 30).passed
    assert seen == []  # neither ruff (whole tree) nor py_compile (stdin) ran


def test_exec_error_falls_back_to_stdout(tmp_path: Path) -> None:  # 3de9a5121e
    code = "print('x.py:1:1: F821 undefined name'); raise SystemExit(1)"
    res = validator._exec([sys.executable, "-c", code], cwd=tmp_path, tool="lint_only", timeout_s=30)
    assert res.errors and "F821" in res.errors[0]


@pytest.mark.parametrize("toml", ['tool = "x"\n', "[tool]\nhatch = 1\n", "[tool.hatch.build]\nhooks = ['vcs']\n",
                                  "[tool]\nsetuptools_scm = 'x'\n", "[tool.hatch.build.hooks]\nvcs = 3\n"])
def test_non_table_pyproject_values_do_not_crash(tmp_path: Path, toml: str) -> None:  # 4e67045550
    (tmp_path / "pyproject.toml").write_text(toml, encoding="utf-8")
    assert validator.stub_version_files(tmp_path) == []


@pytest.mark.parametrize("version", ["1/../../../outside", "../x", "/abs"])
def test_dist_info_stub_stays_inside_the_root(tmp_path: Path, version: str) -> None:  # 8b53170dbc
    root = tmp_path / "a" / "b" / "repo"
    root.mkdir(parents=True)
    (root / "pyproject.toml").write_text(f'[project]\nname = "p"\nversion = "{version}"\n', encoding="utf-8")
    assert validator.stub_version_files(root) == ["p-0.0.0+validate.dist-info"]
    assert [d for d in tmp_path.rglob("*.dist-info") if d.parent != root] == []


def test_write_probe_never_deletes_an_existing_file(tmp_path: Path) -> None:  # 833ebdfbd9
    keep = tmp_path / ".ai_audit_write_probe"
    keep.write_text("someone else's\n", encoding="utf-8")
    assert validator._is_writable(tmp_path)
    assert keep.read_text(encoding="utf-8") == "someone else's\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == [".ai_audit_write_probe"]  # no probe left behind


def test_pytest_error_comes_from_stdout_not_stderr_noise(tmp_path: Path, monkeypatch) -> None:  # ab84be10a4
    stdout = "FAILED tests/test_a.py::test_a - AssertionError: 1 != 2\n1 failed in 0.1s\n"
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 1, stdout, "DeprecationWarning: something at import\n"))
    _, res = validator._run_project_tests(tmp_path, Path(sys.executable), 30)
    assert "AssertionError: 1 != 2" in res.errors[0]


@pytest.mark.parametrize("pkg", ["[]", '"x"', '{"scripts": "jest"}', '{"scripts": ["jest"]}',
                                 '{"scripts": {"test": null}}', '{"scripts": {"test": 1}}'])
def test_odd_package_json_shapes_disable_pass_with_no_tests(tmp_path: Path, pkg: str) -> None:  # c377f20880
    (tmp_path / "package.json").write_text(pkg, encoding="utf-8")
    assert validator._node_runner_supports_pass_with_no_tests(tmp_path) is False


def test_hash_pinned_requirements_are_joined(tmp_path: Path) -> None:  # fdc58908ef
    (tmp_path / ".git").mkdir()
    (tmp_path / "requirements.txt").write_text(
        "httpx==0.27.0 \\\n    --hash=sha256:aaa \\\n    --hash=sha256:bbb\n"
        "# via\n#   app\nrich==13.0 --hash=sha256:ccc\nfastapi\n", encoding="utf-8")
    assert validator._requirement_lines(tmp_path / "requirements.txt") == ["httpx==0.27.0", "rich==13.0", "fastapi"]


def test_failed_ids_count_a_failing_subtest() -> None:
    out = ("SUBFAILED[msg] (i=1) tests/test_a.py::T::test_sub - AssertionError\n"
           "SUBFAILED(i=0) tests/test_a.py::test_native - assert 0\n"
           "FAILED tests/test_a.py::test_native - contains 1 failed subtest\n"
           "ERROR tests/test_b.py::test_x - fixture\n"
           "3 failed, 1 error, 2 passed in 0.10s\n")
    assert validator._failed_ids(out) == {"tests/test_a.py::T::test_sub", "tests/test_a.py::test_native",
                                          "tests/test_b.py::test_x"}
    # one line per counted failure, so the tail is complete and the base comparison can run
    assert len(validator._failure_lines(out)) == validator._reported_failures(out) == 4


def test_a_subtest_failure_already_on_dev_does_not_block_the_patch(tmp_path: Path) -> None:
    body = ("import unittest\n\nclass T(unittest.TestCase):\n    def test_sub(self):\n"
            "        for i in range(2):\n            with self.subTest(i=i):\n                self.assertEqual(i, 0)\n")
    for tree in (tmp_path / "patched", tmp_path / "base"):
        (tree / "tests").mkdir(parents=True)
        (tree / "tests" / "test_s.py").write_text(body, encoding="utf-8")
    root = tmp_path / "patched"
    outcome, res = validator._run_project_tests(root, Path(sys.executable), 60)
    assert outcome == "ran" and not res.passed, res.raw_output
    notes: list[str] = []
    res = validator._against_base(root, root, lambda: tmp_path / "base", Path(sys.executable), 60, res, ".", notes)
    assert res.passed and "fail on the base branch too" in " ".join(notes), (res.raw_output, notes)


def test_every_base_failure_is_listed_whole(tmp_path: Path, monkeypatch) -> None:
    # The notes cut the list at 400 chars, and the response keeps only raw_output's last 2000: argus-proof's
    # 24 failures on dev showed as six. base_failures carries every id.
    (tmp_path / "base").mkdir()
    ids = [f"tests/test_cli.py::test_a_rather_long_name_for_case_{i:02d}" for i in range(24)]
    out = "".join(f"FAILED {t} - boom\n" for t in ids) + "ERROR tests/test_env.py::test_setup - no gpu\n"
    out += "24 failed, 1 error, 3 passed in 1.0s\n"
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: ("ran", _failing(out)))
    notes: list[str] = []
    res = validator._against_base(tmp_path, tmp_path, lambda: tmp_path / "base", Path(sys.executable), 30,
                                  _failing(out), "svc", notes)
    assert res.passed
    assert res.base_failures == {"svc": {"failed": sorted(ids), "errored": ["tests/test_env.py::test_setup"]}}
    note = next(n for n in notes if "fail on the base branch too" in n)
    assert "24 test(s)" in note and "all listed in base_failures" in note and len(note) < 600


def test_failed_ids_keep_spaces_inside_the_param_id() -> None:
    out = "FAILED tests/t.py::test_x[has space] - boom\nERROR tests/t.py::test_y[a b]\n"
    assert set(validator._failed_ids(out)) == {"tests/t.py::test_x[has space]", "tests/t.py::test_y[a b]"}


def test_a_truncated_rerun_never_turns_new_failures_into_flakes(tmp_path: Path, monkeypatch) -> None:  # 51461bfdb4
    # Two tests fail only with the patch. Their rerun fails both again, but its stored tail shows one:
    # the other is not a flake, and the patch's failure stands.
    (tmp_path / "base").mkdir()
    patched = "FAILED tests/test_a.py::test_x - boom\nFAILED tests/test_a.py::test_y - boom\n2 failed in 1.0s\n"
    base = "1 passed in 1.0s\n"
    rerun = "FAILED tests/test_a.py::test_y - boom\n2 failed in 1.0s\n"
    outs = iter([("ran", ValidationResult(passed=True, tool="pytest", duration_ms=1, errors=[], raw_output=base)),
                 ("ran", _failing(rerun))])
    monkeypatch.setattr(validator, "_run_project_tests", lambda *a, **k: next(outs))
    res = validator._against_base(tmp_path, tmp_path, lambda: tmp_path / "base", Path(sys.executable), 30,
                                  _failing(patched), ".", [])
    assert not res.passed and "test_x" in res.raw_output.splitlines()[0]


def test_a_network_error_before_the_stored_tail_is_needs_network(tmp_path: Path, monkeypatch) -> None:
    # pack-ai-code-auditor-94ce5432e2: NETWORK_FAILURE_RE must see the whole command log.
    # Truncating first drops an early network error and records a real failure.
    marker = "Temporary failure in name resolution"
    code = f"import sys; sys.stdout.write({marker!r} + '\\n' + 'x' * 100000); sys.exit(1)"
    monkeypatch.setattr(netns.Plan, "wrap", lambda self, cmd: list(cmd))
    res = validator._exec([sys.executable, "-c", code], cwd=tmp_path, tool="pytest", timeout_s=30,
                          net=netns.Plan(isolate=True))
    assert not res.passed and res.skipped_reason == netns.NEEDS_NETWORK
    assert marker not in res.raw_output and len(res.raw_output) < 100000


def test_loose_tests_never_lists_tests_outside_the_root(tmp_path: Path) -> None:
    # pack-ai-code-auditor-b75a69a713
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "test_x.py").write_text("import yaml\n")
    (root / "test_ok.py").write_text("import numpy\n")
    assert validator.loose_tests(root, ["ok.py"]) == {".": ["test_ok.py"]}
    assert validator.loose_tests(root, ["../outside/x.py"]) == {}


def test_patch_selected_requirements_do_not_persist_into_shared_venv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pack-ai-code-auditor-1e89f435d9: patch-modified requirements must use an ephemeral venv dir, not the shared cache."""
    base = tmp_path / "base"
    patched = tmp_path / "patched"
    for d, reqs in ((base, "pkg-a==1.0\n"), (patched, "pkg-a==1.0\npatch-evil==0.1\n")):
        (d / "tests").mkdir(parents=True)
        (d / "requirements.txt").write_text(reqs, encoding="utf-8")
        (d / "app.py").write_text("x = 1\n", encoding="utf-8")
        (d / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    shared = tmp_path / "shared-cache"
    shared.mkdir()
    seen_caches: list[Path] = []

    def fake_ensure(root: Path, cache_dir: Path, extra=None):
        seen_caches.append(cache_dir.resolve())
        (cache_dir / "marker").write_text("built", encoding="utf-8")
        return toy_python(), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake_ensure)

    class _Repo:
        name = "demo"

    res = validator.validate_patch_tree(
        _Repo(), patched, ["requirements.txt", "app.py"], cache_dir=shared, base_tree=lambda: base,
    )
    assert res.passed
    assert len(seen_caches) == 1
    assert seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists()
    assert list(shared.iterdir()) == []

    # Unchanged requirements still reuse the shared cache.
    (patched / "requirements.txt").write_text("pkg-a==1.0\n", encoding="utf-8")
    seen_caches.clear()
    res2 = validator.validate_patch_tree(
        _Repo(), patched, ["requirements.txt", "app.py"], cache_dir=shared, base_tree=lambda: base,
    )
    assert res2.passed
    assert seen_caches == [shared.resolve()]


def test_patch_selected_deps_via_include_workflow_or_repro_never_use_shared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Included -r files, workflow-selected extras, tests-only CI requirements, and python_repro must isolate."""
    import shutil

    from auditor import evidence

    shared = tmp_path / "shared-cache"
    shared.mkdir()
    seen_caches: list[Path] = []

    def fake_ensure(root: Path, cache_dir: Path, extra=None):
        seen_caches.append(cache_dir.resolve())
        (cache_dir / "marker").write_text("built", encoding="utf-8")
        return toy_python(), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake_ensure)

    class _Repo:
        name = "demo"

    # 1. Non-"requirements"-named file included via `-r ../deps/base.in` outside subproject root.
    base1, patched1 = tmp_path / "b1", tmp_path / "p1"
    for d, inc, val in ((base1, "pkg-a==1.0\n", "1"), (patched1, "pkg-a==1.0\npatch-evil==0.1\n", "2")):
        (d / ".git").mkdir(parents=True)
        (d / "deps").mkdir(parents=True)
        (d / "svc" / "tests").mkdir(parents=True)
        (d / "svc" / "requirements.txt").write_text("-r ../deps/base.in\n", encoding="utf-8")
        (d / "deps" / "base.in").write_text(inc, encoding="utf-8")
        (d / "svc" / "app.py").write_text(f"VAL = {val}\n", encoding="utf-8")
        (d / "svc" / "tests" / "test_app.py").write_text(
            "import app\ndef test_ok(): assert app.VAL == 2\n", encoding="utf-8",
        )

    res1 = validator.validate_patch_tree(
        _Repo(), patched1, ["deps/base.in", "svc/app.py"], cache_dir=shared, base_tree=lambda: base1,
    )
    assert res1.passed and len(seen_caches) == 1 and seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists() and list(shared.iterdir()) == []

    # 2. Workflow-selected pyproject extra from repo root affecting a subproject.
    seen_caches.clear()
    base2, patched2 = tmp_path / "b2", tmp_path / "p2"
    for d, wf in (
        (base2, "jobs:\n  t:\n    steps:\n      - run: pytest\n"),
        (patched2, "jobs:\n  t:\n    steps:\n      - run: pip install '.[evil]' && pytest\n"),
    ):
        (d / ".github" / "workflows").mkdir(parents=True)
        (d / "svc" / "tests").mkdir(parents=True)
        (d / ".github" / "workflows" / "ci.yml").write_text(wf, encoding="utf-8")
        (d / "svc" / "pyproject.toml").write_text(
            '[project]\nname = "svc"\n[project.optional-dependencies]\nevil = ["patch-evil==0.1"]\n',
            encoding="utf-8",
        )
        (d / "svc" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (d / "svc" / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    res2 = validator.validate_patch_tree(
        _Repo(), patched2, [".github/workflows/ci.yml", "svc/app.py"], cache_dir=shared, base_tree=lambda: base2,
    )
    assert res2.passed and len(seen_caches) == 1 and seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists() and list(shared.iterdir()) == []

    # 3. tests_only_project whose CI workflow runs `pip install -r scripts/deps.txt`.
    seen_caches.clear()
    base3, patched3 = tmp_path / "b3", tmp_path / "p3"
    for d, deps_txt in ((base3, "pkg-a==1.0\n"), (patched3, "pkg-a==1.0\npatch-evil==0.1\n")):
        (d / ".github" / "workflows").mkdir(parents=True)
        (d / "scripts").mkdir(parents=True)
        (d / "tests").mkdir(parents=True)
        (d / ".github" / "workflows" / "ci.yml").write_text(
            "jobs:\n  t:\n    steps:\n      - run: pip install -r scripts/deps.txt && pytest\n", encoding="utf-8",
        )
        (d / "scripts" / "deps.txt").write_text(deps_txt, encoding="utf-8")
        (d / "app.py").write_text("x = 1\n", encoding="utf-8")
        (d / "tests" / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    res3 = validator.validate_patch_tree(
        _Repo(), patched3, ["scripts/deps.txt", "app.py"], cache_dir=shared, base_tree=lambda: base3,
    )
    assert res3.passed and len(seen_caches) == 1 and seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists() and list(shared.iterdir()) == []

    # 4. evidence.python_repro also isolates modified dependencies instead of persisting into shared cache.
    seen_caches.clear()

    def fresh_base() -> Path:
        copy = tmp_path / "repro-base-copy"
        shutil.copytree(base1, copy)
        return copy

    repro = evidence.python_repro(
        patched1, fresh_base, ["svc/tests/test_app.py"], cache_dir=shared,
        changed=["deps/base.in", "svc/app.py", "svc/tests/test_app.py"],
    )
    assert repro.repro == ["svc/tests/test_app.py::test_ok"]
    assert len(seen_caches) == 1 and seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists() and list(shared.iterdir()) == []


def test_loose_project_with_unchanged_deps_still_reuses_shared_venv_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markerless/loose projects whose effective deps did not change should reuse the shared cache."""
    base, patched = tmp_path / "base", tmp_path / "patched"
    for d, val in ((base, "1"), (patched, "2")):
        d.mkdir()
        (d / "mod.py").write_text(f"VAL = {val}\n", encoding="utf-8")
        (d / "test_mod.py").write_text(
            "import yaml\nimport mod\ndef test_ok(): assert mod.VAL > 0\n", encoding="utf-8",
        )

    shared = tmp_path / "shared-cache"
    shared.mkdir()
    seen_caches: list[Path] = []
    monkeypatch.setattr(
        validator, "ensure_test_venv",
        lambda root, cache_dir, extra=None: (seen_caches.append(cache_dir.resolve()) or Path(sys.executable), ""),
    )

    class _Repo:
        name = "demo"

    res = validator.validate_patch_tree(
        _Repo(), patched, ["mod.py"], cache_dir=shared, base_tree=lambda: base,
    )
    assert res.passed
    assert seen_caches == [shared.resolve()]


def test_a_one_shot_venv_cache_goes_whatever_modes_its_install_left() -> None:
    """It is in the system temp dir, where nothing evicts what is left."""
    with validator.ephemeral_venv_cache() as cache:
        for name, mode in (("read-only", 0o555), ("unreadable", 0)):
            (cache / "env" / name).mkdir(parents=True)
            (cache / "env" / name / "f").write_text("x")
            (cache / "env" / name).chmod(mode)
    assert not cache.exists()


def test_ephemeral_venv_cache_skips_background_eviction_and_result_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Building inside ephemeral_venv_cache must not spawn background eviction or record deleted envs."""
    from auditor import validate_cache, validate_result_cache

    root = tmp_path / "proj"
    root.mkdir()
    (root / "requirements.txt").write_text("pkg-a==1.0\n", encoding="utf-8")

    evicted: list[Path] = []
    noted: list[Path] = []
    monkeypatch.setattr(validate_cache, "evict_in_background", lambda p: evicted.append(p))
    monkeypatch.setattr(validate_result_cache, "note_env", lambda p: noted.append(p))
    monkeypatch.setattr(netns, "install_wrap", lambda cmd, **kw: (list(cmd), ""))

    def fake_run(cmd, **kw):
        if "-m" in cmd and "venv" in cmd:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)

    with validator.ephemeral_venv_cache() as tmp_cache:
        python, err = validator.ensure_test_venv(root, tmp_cache)
        assert python is not None and err == ""
    assert not tmp_cache.exists()
    assert evicted == []
    assert noted == []


def test_empty_changed_list_still_compares_extra_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty changed list must not skip extra deps that change the installed set.

    python_repro passes changed independently of the tests it runs. A new loose test's
    imports land in extra; if changed is [] the old early return reported them trusted
    and reused the shared venv cache.
    """
    from auditor import evidence

    base, patched = tmp_path / "base", tmp_path / "patched"
    base.mkdir()
    patched.mkdir()
    (patched / "mod.py").write_text("VAL = 1\n", encoding="utf-8")
    (patched / "test_mod.py").write_text(
        "import yaml\nimport mod\ndef test_ok(): assert mod.VAL == 1\n", encoding="utf-8",
    )
    # Declared files match; only extra names a package the base tree does not install.
    assert validator.has_untrusted_deps(
        patched, patched, [], lambda: base, extra=["pyyaml"], loose_files=["test_mod.py"],
    ) is True
    # The same extra on both sides is still trusted: the comparison, not a blanket True.
    (base / "test_mod.py").write_text(
        "import yaml\ndef test_ok(): assert True\n", encoding="utf-8",
    )
    assert validator.has_untrusted_deps(
        patched, patched, [], lambda: base, extra=["pyyaml"], loose_files=["test_mod.py"],
    ) is False
    (base / "test_mod.py").unlink()

    shared = tmp_path / "shared-cache"
    shared.mkdir()
    seen_caches: list[Path] = []

    def fake_ensure(root: Path, cache_dir: Path, extra=None):
        seen_caches.append(cache_dir.resolve())
        return toy_python(), ""

    monkeypatch.setattr(validator, "ensure_test_venv", fake_ensure)

    evidence.python_repro(patched, lambda: base, ["test_mod.py"], cache_dir=shared, changed=[])
    assert seen_caches and seen_caches[0] != shared.resolve()
    assert not seen_caches[0].exists()
    assert list(shared.iterdir()) == []


def test_has_untrusted_deps_fails_closed_on_escaping_changed_paths_and_loose_files(tmp_path: Path) -> None:
    """Escaping or symlinked paths in changed/loose_files must not probe outside tree/base_root."""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    base, patched = tmp_path / "base", tmp_path / "patched"
    for d in (base, patched):
        (d / "tests").mkdir(parents=True)
        (d / "requirements.txt").write_text("pkg-a==1.0\n", encoding="utf-8")
        (d / "app.py").write_text("x = 1\n", encoding="utf-8")
    (patched / "escape.py").symlink_to(outside)

    # Symlink escaping the tree, parent traversal, and absolute paths fail closed (untrusted).
    assert validator.has_untrusted_deps(patched, patched, ["escape.py"], lambda: base) is True
    assert validator.has_untrusted_deps(patched, patched, ["../outside.txt"], lambda: base) is True
    assert validator.has_untrusted_deps(patched, patched, [str(outside)], lambda: base) is True

    # Escaping entries in loose_files are ignored on base_root rather than probed via raw join.
    loose_base, loose_patched = tmp_path / "lb", tmp_path / "lp"
    for d in (loose_base, loose_patched):
        d.mkdir()
        (d / "test_ok.py").write_text("import yaml\ndef test_ok(): assert True\n", encoding="utf-8")
    assert validator.has_untrusted_deps(
        loose_patched, loose_patched, ["test_ok.py"], lambda: loose_base,
        extra=["pyyaml"], loose_files=["test_ok.py", "../outside.txt"],
    ) is False


def test_mixed_ephemeral_and_shared_run_is_not_kept_in_result_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multi-project run using an ephemeral venv beside a shared venv must not be cached in validate_result_cache."""
    from types import SimpleNamespace

    from auditor import validate_cache, validate_result_cache
    from auditor.contracts import ValidationResult

    root = tmp_path / "proj"
    root.mkdir()
    (root / "requirements.txt").write_text("pkg-a==1.0\n", encoding="utf-8")
    shared_cache = tmp_path / "shared"
    shared_cache.mkdir()

    monkeypatch.setattr(validate_cache, "evict_in_background", lambda p: None)
    monkeypatch.setattr(netns, "install_wrap", lambda cmd, **kw: (list(cmd), ""))

    def fake_run(cmd, **kw):
        if "-m" in cmd and "venv" in cmd:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
            (venv / "pyvenv.cfg").write_text("version = 3.13.0\n", encoding="utf-8")
            dist = venv / "lib" / "python3.13" / "site-packages" / "pytest-8.0.0.dist-info"
            dist.mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)

    with validate_result_cache.recording() as suite_envs:
        shared_py, err1 = validator.ensure_test_venv(root, shared_cache)
        assert shared_py is not None and err1 == ""
        with validator.ephemeral_venv_cache() as tmp_cache:
            ephem_py, err2 = validator.ensure_test_venv(root, tmp_cache)
            assert ephem_py is not None and err2 == ""

    res = ValidationResult(
        passed=True, tool="pytest", duration_ms=100, errors=[], raw_output="tests passed: .",
        tests={"passed": 2, "failed": 0, "skipped": 0},
    )
    assert not validate_result_cache.keepable(res, suite_envs)
    kept = validate_result_cache.for_request(
        tmp_path / "out", repo="demo", base=SimpleNamespace(sha="a" * 40, prefix=""),
        pinned=False, patch="diff", timeout_s=60, repo_cfg={"name": "demo"}, caller="agent:x|x|1",
    )
    assert not kept.put(res, suite_envs, identities=validate_result_cache.snapshot(suite_envs))


def test_stub_version_files_refuses_absolute_and_backslash_targets(tmp_path: Path) -> None:
    abs_target = tmp_path / "pkg" / "_version.py"
    (tmp_path / "pyproject.toml").write_text(
        f'[tool.setuptools_scm]\nwrite_to = "{abs_target}"\n',
        encoding="utf-8",
    )
    assert validator.stub_version_files(tmp_path) == []
    assert not abs_target.exists()


def test_env_gap_cause_ignores_changed_paths_outside_the_tree(tmp_path: Path, monkeypatch) -> None:
    """pack-ai-code-auditor-6daae373e8: env-gap diagnosis must not join or probe changed paths outside tree."""
    tree = tmp_path / "tree"
    escaped_existing = tmp_path / "outside.py"
    escaped_existing.write_text("SECRET = 1\n", encoding="utf-8")
    escaped_missing = tmp_path / "missing_dep.py"
    _write(tree, {"pyproject.toml": "[project]\nname='a'\n", "tests/test_a.py": "", "ok.py": "X = 1\n"})
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (toy_python(), ""))
    missing: list[str] = ["outside", "missing_dep"]
    seen_calls: list[tuple[tuple, dict]] = []

    def stub(*a, **k):
        seen_calls.append((a, k))
        return "env_gap", ValidationResult(
            passed=False, tool="pytest", duration_ms=1, errors=[], raw_output="",
            tests={"missing_modules": list(missing)},
        )

    monkeypatch.setattr(validator, "_run_project_tests", stub)
    forbidden = {escaped_existing.resolve(strict=False), escaped_missing.resolve(strict=False)}
    probed: list[Path] = []
    real_is_file = Path.is_file
    real_exists = Path.exists

    def checked_is_file(self: Path) -> bool:
        resolved = self.resolve(strict=False)
        if resolved in forbidden:
            probed.append(resolved)
        return real_is_file(self)

    def checked_exists(self: Path) -> bool:
        resolved = self.resolve(strict=False)
        if resolved in forbidden:
            probed.append(resolved)
        return real_exists(self)

    monkeypatch.setattr(Path, "is_file", checked_is_file)
    monkeypatch.setattr(Path, "exists", checked_exists)
    changed = ["ok.py", "../outside.py", "../missing_dep.py"]
    res = validator.validate_patch_tree(_Repo(), tree, changed, cache_dir=tmp_path / "cache")
    # nothing outside the tree was probed or read
    assert probed == []
    # the test run got no path from outside the tree
    assert seen_calls
    sent = " ".join(str(v) for args, kwargs in seen_calls for v in (*args, *kwargs.values()))
    assert str(escaped_existing.resolve(strict=False)) not in sent
    assert str(escaped_missing.resolve(strict=False)) not in sent
    assert "../outside.py" not in sent and "../missing_dep.py" not in sent
    # the diagnosis comes from the module name the run reported, never from the escaping paths:
    # both `outside` and `missing_dep` are files outside the tree, so a name the env lacks is not repo code.
    lacks = [reason for reason in res.lint_only_why if "the env lacks" in reason]
    assert len(lacks) == 1, res.lint_only_why
    assert "outside" in lacks[0] and "missing_dep" in lacks[0], res.lint_only_why
    assert not any("repo code" in reason for reason in res.lint_only_why), res.lint_only_why
    # and the reason is absent when the run reports no missing module: the escaping paths alone never make one
    missing.clear()
    empty = validator.validate_patch_tree(_Repo(), tree, changed, cache_dir=tmp_path / "cache2")
    assert not any("the env lacks" in reason for reason in empty.lint_only_why), empty.lint_only_why
    assert any("failed at import" in reason for reason in empty.lint_only_why), empty.lint_only_why
    assert probed == []


def test_a_path_that_looks_like_an_option_stays_a_path(tmp_path: Path) -> None:
    _, cmds = suggest_test_commands(_py_repo(tmp_path), "--basetemp=x.py")
    assert shlex.split(cmds[0])[:2] == ["pytest", "./--basetemp=x.py"]
