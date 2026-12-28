"""validate_patch runs a patch's tests with no network route out (#274, auditor/netns.py).

The end-to-end tests need a host that can make an unprivileged user + network namespace and skip
cleanly where it can't; the policy around them (what runs, what is skipped, what a note says) is
tested with fake runners everywhere."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import evidence, netns, validate_node, validator
from auditor.validator import validate_patch_tree

WRAPPER = [sys.executable, "-I", netns._SELF, "--"]


class _Repo:
    name = "mono"
    path = ""


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


@pytest.fixture
def host_python(monkeypatch):
    """This interpreter (it has pytest) instead of a per-project venv."""
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (Path(sys.executable), ""))


@pytest.fixture
def lint_passes(monkeypatch):
    """The fatal-only lint also goes through ``proc_run``, which these tests fake for the test runs."""
    monkeypatch.setattr(validator, "_lint_files", lambda tree, files, t: validator.ValidationResult(
        passed=True, tool="lint_only", duration_ms=0, errors=[], raw_output=""))


@pytest.fixture
def can_isolate(monkeypatch):
    monkeypatch.setenv(netns.MODE_ENV, netns.ISOLATE)  # the suite's default is allow (conftest)
    reason = netns._run_probe()
    if reason:
        pytest.skip(f"this host can't make a network namespace: {reason}")
    monkeypatch.setattr(netns, "probe", lambda: "")


@pytest.fixture
def cannot_isolate(monkeypatch):
    monkeypatch.setenv(netns.MODE_ENV, netns.ISOLATE)  # the suite's default is allow (conftest)
    monkeypatch.setattr(netns, "probe", lambda: "unshare(CLONE_NEWUSER|CLONE_NEWNET) failed: Operation not permitted")


@pytest.fixture
def isolates(monkeypatch):
    """Isolation available, as far as the policy can tell; the runner is faked by the test."""
    monkeypatch.setenv(netns.MODE_ENV, netns.ISOLATE)  # the suite's default is allow (conftest)
    monkeypatch.setattr(netns, "probe", lambda: "")


# A patch's test that passes only where there is no way out: loopback works, nothing else does.
NO_WAY_OUT_TEST = '''
import socket


def test_no_way_out():
    assert [n for _, n in socket.if_nameindex()] == ["lo"]
    for addr in [("192.168.1.1", 80), ("10.0.0.1", 80), ("172.17.0.1", 80), ("1.1.1.1", 443), ("8.8.8.8", 53)]:
        with socket.socket() as s:
            s.settimeout(3)
            assert s.connect_ex(addr) != 0, addr
    try:
        socket.getaddrinfo("github.com", 443)
    except OSError:
        pass
    else:
        raise AssertionError("github.com resolved")
    with socket.socket() as srv:  # a test's own local server still works
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        socket.create_connection(srv.getsockname(), timeout=5).close()
'''


def _no_way_out_tree(tmp_path: Path) -> Path:
    tree = tmp_path / "tree"
    _write(tree, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_net.py": NO_WAY_OUT_TEST})
    return tree


# ── end to end: a real namespace ─────────────────────────────────────────────

def test_a_patchs_test_cannot_open_a_socket_to_a_lan_address_or_the_internet(tmp_path, host_python, can_isolate):
    tree = _no_way_out_tree(tmp_path)
    r = validate_patch_tree(_Repo(), tree, ["svc/app/a.py", "svc/tests/test_net.py"], cache_dir=tmp_path / "c")
    assert r.passed and r.tool == "pytest" and r.tests.get("passed") == 1, r.raw_output
    # the repro runs ("fails on dev") execute the patch's tests too
    outcomes, out = evidence._pytest(tree / "svc", Path(sys.executable), ["tests/test_net.py"], 60)
    assert outcomes == {"tests/test_net.py::test_no_way_out": "passed"}, out


def test_the_same_test_fails_with_the_network_allowed(tmp_path, host_python, monkeypatch):
    """The control: the test above can tell isolation from its absence."""
    if [n for _, n in socket.if_nameindex()] == ["lo"]:
        pytest.skip("this host has no interface but lo")
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)
    tree = _no_way_out_tree(tmp_path)
    r = validate_patch_tree(_Repo(), tree, ["svc/app/a.py", "svc/tests/test_net.py"], cache_dir=tmp_path / "c")
    assert not r.passed and "test_no_way_out" in r.raw_output


@pytest.mark.skipif(shutil.which("npm") is None or shutil.which("node") is None, reason="needs node and npm")
def test_an_npm_check_reaching_for_the_network_is_skipped_never_passed(tmp_path, can_isolate):
    reach = ("const s = require('net').connect(443, '1.1.1.1');"
             "s.on('connect', () => process.exit(0));"
             "s.on('error', e => { console.error(e.message); process.exit(1); });")
    pkg = {"name": "web", "version": "1.0.0", "private": True, "scripts": {"test": "node reach.js"}}
    lock = {"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": True,
            "packages": {"": {"name": "web", "version": "1.0.0"}}}
    tree = tmp_path / "tree"
    _write(tree / "web", {"package.json": json.dumps(pkg), "package-lock.json": json.dumps(lock),
                          "reach.js": reach, "src/a.js": "module.exports = 1;\n"})
    r = validate_patch_tree(_Repo(), tree, ["web/src/a.js"], cache_dir=tmp_path / "v", node_cache_dir=tmp_path / "n")
    assert not r.passed and r.tool == "skipped", r.raw_output
    assert netns.NEEDS_NETWORK in r.skipped_reason and "ENETUNREACH" in r.raw_output


def test_the_wrapper_runs_the_command_as_the_same_user_with_only_loopback(can_isolate):
    code = "import os, socket; print(os.getuid(), [n for _, n in socket.if_nameindex()])"
    out = subprocess.run([*WRAPPER, sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                         check=True).stdout
    import os

    assert out.strip() == f"{os.getuid()} ['lo']"


# ── the probe ────────────────────────────────────────────────────────────────

def test_the_probe_reports_why_a_namespace_could_not_be_made() -> None:
    def runner(rc, err="", exc=None):
        def run(cmd, **kw):
            assert cmd == [sys.executable, "-I", netns._SELF, "--probe"]
            if exc:
                raise exc
            return subprocess.CompletedProcess(cmd, rc, "", err)
        return run

    assert netns._run_probe(runner(0)) == ""
    refused = f"{netns.SENTINEL} unshare(CLONE_NEWUSER|CLONE_NEWNET) failed: Operation not permitted (errno 1)\n"
    assert netns._run_probe(runner(125, refused)).startswith("unshare(CLONE_NEWUSER|CLONE_NEWNET) failed")
    assert "could not run" in netns._run_probe(runner(0, exc=OSError("no python")))
    assert netns._run_probe(runner(1)) == "the probe exited 1"


# ── isolation unavailable: skipped, never run, never passed ─────────────────

def _must_not_run(*a, **k):
    pytest.fail("a test ran although it couldn't be isolated")


@pytest.mark.usefixtures("host_python", "cannot_isolate", "lint_passes")
def test_without_isolation_python_tests_are_skipped_not_run_and_lint_never_stands_in(tmp_path, monkeypatch):
    monkeypatch.setattr(validator, "proc_run", _must_not_run)
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n",
                      "svc/tests/test_a.py": "def test_a(): pass\n",
                      "scripts/run.py": "Y = 1\n", "scripts/test_run.py": "def test_r(): pass\n"})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py", "scripts/run.py"], cache_dir=tmp_path / "c")
    assert not r.passed and r.tool == "skipped"
    assert "network isolation unavailable" in r.skipped_reason and "Operation not permitted" in r.skipped_reason
    assert "svc:" in r.skipped_reason and "scripts:" in r.skipped_reason  # a project and loose tests


def test_without_isolation_npm_checks_are_skipped_not_run(tmp_path, cannot_isolate, monkeypatch):
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(validate_node, "ensure_node_modules", lambda root, cache: (tmp_path / "mods", ""))
    monkeypatch.setattr(validate_node.subprocess, "Popen", _must_not_run)
    _write(tmp_path, {"web/package.json": json.dumps({"scripts": {"test": "vitest run"}}), "web/src/a.ts": ""})
    r = validate_patch_tree(_Repo(), tmp_path, ["web/src/a.ts"], cache_dir=tmp_path / "c")
    assert not r.passed and r.tool == "skipped" and "network isolation unavailable" in r.skipped_reason
    # vitest's repro runs go through the same runner
    res = validate_node._run(["vitest", "run"], tmp_path / "web", 30, tool="vitest")
    assert not res.passed and "network isolation unavailable" in res.skipped_reason


def test_without_isolation_there_is_no_repro(tmp_path, cannot_isolate, monkeypatch):
    monkeypatch.setattr(evidence, "proc_run", _must_not_run)
    outcomes, out, full = evidence._pytest_run(tmp_path, Path(sys.executable), ["test_a.py"], 30)
    assert outcomes == {} and full == "" and "network isolation unavailable" in out


def test_a_wrapper_that_fails_to_isolate_is_never_a_result(tmp_path, isolates, monkeypatch):
    failed = subprocess.CompletedProcess([], netns.EXIT_SETUP_FAILED, "",
                                         f"{netns.SENTINEL} the namespace has interfaces besides lo: ['eth0', 'lo']\n")
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: failed)
    outcome, res = validator._run_project_tests(tmp_path, Path(sys.executable), 30)
    assert outcome == "no_network" and not res.passed and "besides lo" in res.skipped_reason
    monkeypatch.setattr(evidence, "proc_run", lambda cmd, **kw: failed)
    assert evidence._pytest_run(tmp_path, Path(sys.executable), ["test_a.py"], 30)[0] == {}


# ── what runs where ──────────────────────────────────────────────────────────

def test_every_patch_test_run_goes_through_the_wrapper(tmp_path, isolates, monkeypatch):
    seen: list[list[str]] = []

    def fake(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "1 passed in 0.01s\n", "")

    monkeypatch.setattr(validator, "proc_run", fake)
    monkeypatch.setattr(evidence, "proc_run", fake)
    validator._run_project_tests(tmp_path, Path(sys.executable), 30)
    evidence._pytest_run(tmp_path, Path(sys.executable), ["test_a.py"], 30)

    class FakePopen:
        returncode = 0
        pid = 0

        def __init__(self, cmd, **kw):
            seen.append(cmd)

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setattr(validate_node.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(validate_node.validate_cache, "touch_linked", lambda cwd: True)
    monkeypatch.setattr(validate_node.shutil, "which", lambda name: f"/usr/bin/{name}")
    validate_node._run(["npm", "run", "-s", "test"], tmp_path, 30)
    assert len(seen) == 3 and all(cmd[:4] == WRAPPER for cmd in seen), seen
    validate_node._syntax_check(tmp_path, ["a.js"], 30)  # node --check only parses: it runs nothing
    assert seen[-1][0] == "node"


def test_a_missing_interpreter_is_still_an_env_gap_when_isolating(tmp_path, isolates):
    outcome, _ = validator._run_project_tests(tmp_path, tmp_path / "no" / "python", 30)
    assert outcome == "env_gap"


def test_allow_mode_runs_without_isolation_and_says_so(tmp_path, host_python, lint_passes, monkeypatch):
    monkeypatch.setenv(netns.MODE_ENV, "ALLOW ")
    monkeypatch.setattr(netns, "probe", lambda: pytest.fail("allow mode never probes"))
    seen: list[list[str]] = []
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(
        cmd, 0, "1 passed in 0.01s\n", ""))
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": ""})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"], cache_dir=tmp_path / "c")
    assert r.passed and seen and seen[0][0] == sys.executable and seen[0][:4] != WRAPPER
    assert "network isolation is off (AI_AUDIT_VALIDATE_NETWORK=allow)" in r.raw_output


def test_an_unknown_mode_isolates(monkeypatch, cannot_isolate):
    monkeypatch.setenv(netns.MODE_ENV, "off")
    assert netns.mode() == netns.ISOLATE
    assert netns.plan_for(Path("/x")).skip


@pytest.mark.usefixtures("host_python", "lint_passes", "isolates")
def test_a_failure_reaching_for_the_network_is_skipped_not_failed(tmp_path, monkeypatch):
    out = ("FAILED tests/test_a.py::test_fetch - OSError: [Errno 101] Network is unreachable\n"
           "1 failed in 0.1s\n")
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, out, ""))
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": ""})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py"], cache_dir=tmp_path / "c")
    assert not r.passed and r.tool == "skipped" and netns.NEEDS_NETWORK in r.skipped_reason


@pytest.mark.usefixtures("host_python", "lint_passes", "isolates")
def test_a_failure_of_its_own_beside_a_network_one_still_fails(tmp_path, monkeypatch):
    def fake(cmd, **kw):
        cwd = Path(kw["cwd"]).name
        if cwd == "svc":
            return subprocess.CompletedProcess(cmd, 1, "FAILED tests/test_a.py::t - Network is unreachable\n"
                                                       "1 failed in 0.1s\n", "")
        return subprocess.CompletedProcess(cmd, 1, "FAILED tests/test_b.py::t - assert 1 == 2\n1 failed in 0.1s\n", "")

    monkeypatch.setattr(validator, "proc_run", fake)
    _write(tmp_path, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": "",
                      "lib/requirements.txt": "", "lib/b.py": "Y = 1\n", "lib/tests/test_b.py": ""})
    r = validate_patch_tree(_Repo(), tmp_path, ["svc/app/a.py", "lib/b.py"], cache_dir=tmp_path / "c")
    assert not r.passed and r.tool == "pytest" and not r.skipped_reason


# ── the per-project allowance ───────────────────────────────────────────────

def test_an_allowance_covers_only_its_repo_and_project(tmp_path, cannot_isolate, monkeypatch):
    entries = [{"repo": "argus-x", "project": "svc", "reason": "calls the vendor sandbox, no local fake"},
               {"repo": "argus-y", "project": ".", "reason": "root project downloads fixtures at test time"}]
    monkeypatch.setattr(netns, "load_allowances", lambda path=None: entries)
    trees = tmp_path / "run"
    assert netns.plan_for(trees / "repo" / "svc").skip  # no scope: nothing is allowed
    with netns.repo_scope("argus-x", trees):
        for tree in ("repo", "base", "repro_base"):  # every tree of the run
            p = netns.plan_for(trees / tree / "svc")
            assert not p.isolate and not p.skip and "vendor sandbox" in p.note
        assert netns.plan_for(trees / "repo" / "other").skip
        assert netns.plan_for(trees / "repo" / "svc" / "sub").skip
        assert netns.plan_for(trees / "repo").skip
        assert netns.plan_for(tmp_path / "elsewhere" / "repo" / "svc").skip
    with netns.repo_scope("argus-y", trees):
        assert not netns.plan_for(trees / "repo").isolate
        assert netns.plan_for(trees / "repo" / "svc").skip
    assert netns.plan_for(trees / "repo" / "svc").skip  # the scope ends with its block


@pytest.mark.usefixtures("host_python", "lint_passes", "cannot_isolate")
def test_an_allowed_project_says_so_on_the_result(tmp_path, monkeypatch):
    monkeypatch.setattr(netns, "load_allowances", lambda path=None: [
        {"repo": "mono", "project": "svc", "reason": "its tests call the vendor sandbox API"}])
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, "1 passed in 0.01s\n", ""))
    tree = tmp_path / "repo"
    _write(tree, {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n", "svc/tests/test_a.py": ""})
    with netns.repo_scope("mono", tmp_path):
        r = validate_patch_tree(_Repo(), tree, ["svc/app/a.py"], cache_dir=tmp_path / "c")
    assert r.passed and r.tool == "pytest" and "svc: network allowed for this project" in r.raw_output


def test_the_allow_list_is_validated(tmp_path) -> None:
    f = tmp_path / "validate_network.yaml"
    for bad, msg in [("allow: {}", "must be a list"), ("allow: [{repo: x}]", "reason"),
                     ("allow: [{reason: 'a long enough reason here'}]", "names no repo"),
                     ("allow: [{repo: x, reason: 'a long enough reason here', why: y}]", "only"),
                     ("allow: [{repo: x, project: ../y, reason: 'a long enough reason here'}]", "inside the repo"),
                     ("- x", "mapping")]:
        f.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError, match=msg):
            netns.load_allowances(f)
    f.write_text("allow: [{repo: x, reason: 'a long enough reason here'}]", encoding="utf-8")
    assert netns.load_allowances(f) == [{"repo": "x", "project": ".", "reason": "a long enough reason here"}]


def test_the_checked_in_allow_list_loads() -> None:
    netns.load_allowances(Path(__file__).resolve().parents[1] / "config" / netns.CONFIG_FILE)


def test_an_unreadable_allow_list_allows_nothing(tmp_path, monkeypatch) -> None:
    def broken(path=None):
        raise ValueError("bad")

    monkeypatch.setattr(netns, "load_allowances", broken)
    with netns.repo_scope("mono", tmp_path):
        assert netns.allowance(tmp_path / "repo" / "svc") == ""


# ── deployment ──────────────────────────────────────────────────────────────

def test_compose_lets_the_containers_make_the_namespace_and_nothing_more() -> None:
    import yaml

    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))
    base = compose["x-auditor-base"]
    assert "seccomp=./docker/seccomp-userns.json" in base["security_opt"]
    assert compose["services"]["audit-api"]["security_opt"] == base["security_opt"]
    profile = json.loads((root / "docker" / "seccomp-userns.json").read_text(encoding="utf-8"))
    extra = [r for r in profile["syscalls"] if "unshare" in r["names"] and "includes" not in r]
    assert extra == [{"names": ["unshare"], "action": "SCMP_ACT_ALLOW", "comment": extra[0]["comment"],
                      "args": [{"index": 0, "value": 0x50000000, "op": "SCMP_CMP_EQ"}]}]
    assert profile["defaultAction"] == "SCMP_ACT_ERRNO"


# ── measuring: test-env collects as validate_patch runs ─────────────────────

def test_test_env_collects_isolated_and_marks_a_project_that_needs_the_network(tmp_path, isolates, monkeypatch):
    from auditor import test_env_readiness as ter

    seen: list[list[str]] = []

    def fake(cmd, **kw):
        seen.append(cmd)
        if cmd[:4] == WRAPPER:
            return subprocess.CompletedProcess(cmd, 2, "ERROR tests/test_a.py\n1 error in 0.1s\n", "")
        return subprocess.CompletedProcess(cmd, 0, "3 tests collected in 0.1s\n", "")

    monkeypatch.setattr(ter.subprocess, "run", fake)
    res = ter._collect(tmp_path, Path(sys.executable), 30)
    assert res["status"] == "collect_errors" and res["needs_network_to_collect"] and res["network"] == "isolated"
    assert seen[0][:4] == WRAPPER and seen[1][:4] != WRAPPER


@pytest.mark.parametrize("how", ["setup_failed", "oserror"])
def test_test_env_does_not_blame_the_network_for_a_failed_sandbox(tmp_path, isolates, monkeypatch, how) -> None:
    # pack-ai-code-auditor-a1908dfa8a: isolation that never got to collect (its own setup failing, or an
    # OSError spawning it) is an env_failed cause, not "this project needs the network to collect".
    from auditor import test_env_readiness as ter

    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache, extra=None: (Path(sys.executable), ""))

    def fake(cmd, **kw):
        if cmd[:4] == WRAPPER:
            if how == "oserror":
                raise OSError("spawning the sandbox failed: EAGAIN")
            return subprocess.CompletedProcess(
                cmd, netns.EXIT_SETUP_FAILED, "", f"{netns.SENTINEL} unshare(CLONE_NEWUSER) failed: EPERM\n")
        return subprocess.CompletedProcess(cmd, 0, "3 tests collected in 0.1s\n", "")

    monkeypatch.setattr(ter.subprocess, "run", fake)
    res = ter.check_python(tmp_path, tmp_path / "v")
    assert res["status"] == "env_failed" and res["network"] == "isolated", res
    assert "needs_network_to_collect" not in res, res


def test_test_env_says_when_it_could_not_isolate(tmp_path, cannot_isolate, monkeypatch):
    from auditor import test_env_readiness as ter

    monkeypatch.setattr(ter.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, "3 tests collected in 0.1s\n", ""))
    res = ter._collect(tmp_path, Path(sys.executable), 30)
    assert res["status"] == "ready" and res["network"].startswith("not isolated: network isolation unavailable")
