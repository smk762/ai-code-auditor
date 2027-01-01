"""validate_patch confines a patch's tests to the files they need (#356, Landlock in auditor/netns.py).

The end-to-end tests need a kernel with Landlock and skip cleanly without it; the policy around them
is tested with fakes everywhere. They run with the network allowed (conftest), so they also cover the
``--keep-net`` path a project in config/validate_network.yaml takes."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import netns, profile, tripwire, validator
from auditor.validator import validate_patch_tree
from tests.test_evidence import FIX, _post
from tests.test_tripwire import _pack, _test_file


class _Repo:
    name = "mono"
    path = ""


@pytest.fixture
def host_python(monkeypatch):
    """This interpreter's own env: the shared one (tests/toy_env.py) is links out to it, which Landlock refuses."""
    monkeypatch.setattr(validator, "ensure_test_venv", lambda root, cache_dir, extra=None: (Path(sys.executable), ""))


@pytest.fixture
def confines(monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    if reason := netns._run_probe(flag="--probe-fs"):
        pytest.skip(f"this host can't confine with Landlock: {reason}")
    monkeypatch.setattr(netns, "probe_fs", lambda: "")


def _auditor_checkout() -> Path:
    """The auditor's own checkout, from the repo-root constant, not a parent offset from netns's file. Asserts that
    netns really lives under it, so a moved module fails here instead of testing an arbitrary directory."""
    root = profile.REPO_ROOT
    assert (root / "auditor" / "netns.py").is_file(), root
    assert Path(netns._SELF).resolve() == (root / "auditor" / "netns.py").resolve()
    return root


def _confined_test(secret: Path) -> str:
    """A patch's test that passes only when confined: it can't read *secret* or the auditor's checkout,
    and can still write its tree and its TMPDIR."""
    auditor_root = _auditor_checkout()
    return f'''
import os
import tempfile
from pathlib import Path

import pytest


def test_confined():
    with pytest.raises(PermissionError):
        Path({str(secret)!r}).read_text()
    with pytest.raises(PermissionError):
        os.listdir({str(auditor_root)!r})
    Path("written.txt").write_text("x")
    os.close(tempfile.mkstemp()[0])
'''


def _tree(tmp_path: Path) -> tuple[Path, Path]:
    secret = tmp_path / "outside" / "dotenv"
    secret.parent.mkdir(parents=True)
    secret.write_text("GITHUB_TOKEN=not-for-tests\n")
    tree = tmp_path / "run" / "tree"
    for rel, text in {"svc/requirements.txt": "", "svc/app/a.py": "X = 1\n",
                      "svc/tests/test_fs.py": _confined_test(secret)}.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    return tree, secret


def _validate(tmp_path: Path, tree: Path):
    # armed, as validate_patch runs it: the run's TMPDIR is its own, so /tmp (and the secret beside the tree) isn't
    with tripwire.armed(tmp_path / "run" / "home"):
        return validate_patch_tree(_Repo(), tree, ["svc/app/a.py", "svc/tests/test_fs.py"], cache_dir=tmp_path / "c")


# ── end to end: real Landlock ────────────────────────────────────────────────

def test_a_patchs_test_cannot_read_outside_its_tree(tmp_path, host_python, confines):
    tree, _ = _tree(tmp_path)
    r = _validate(tmp_path, tree)
    assert r.passed and r.tool == "pytest" and r.tests.get("passed") == 1, r.raw_output


def test_the_same_test_fails_unconfined(tmp_path, host_python, monkeypatch):
    """The control: the test above can tell confinement from its absence."""
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    tree, _ = _tree(tmp_path)
    r = _validate(tmp_path, tree)
    assert not r.passed and "DID NOT RAISE" in r.raw_output, r.raw_output


def test_a_secret_on_disk_never_reaches_the_endpoint_response(mono, tmp_path, confines) -> None:
    secret = "host-secret-0123456789abcdef"
    leak = tmp_path / "dotenv"
    leak.write_text(f"GITHUB_TOKEN={secret}\n")
    body = _post(patch=FIX + _test_file(f'assert False, Path({str(leak)!r}).read_text()'), pack_id=mono["pack"])
    assert not body["passed"] and "PermissionError" in body["raw_output"], body
    assert secret not in str(body) and _pack(mono)["status"] == "open"


def test_a_clean_patch_still_resolves_confined(mono, confines) -> None:
    """The suite run and the repro runs on dev both run confined, and the pack resolves on them."""
    body = _post(patch=FIX + _test_file('assert os.environ["HOME"].endswith("/home")'), pack_id=mono["pack"])
    assert body["passed"] and body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro", body


GUARD_TEST = """
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_guard():
    assert (REPO / "app" / "a.py").is_file(), "the code the guard reads, outside its own project, is out of reach"
    subprocess.run(["git", "init", "-q", str(REPO / "fresh")], check=True, capture_output=True)
    out = subprocess.run(["git", "ls-files"], cwd=REPO, check=True, capture_output=True, text=True).stdout
    assert "app/a.py" in out
    Path(os.environ["HOME"], "seen").write_text("x")
    assert "unsafe(" not in (REPO / "app" / "a.py").read_text()
"""


def _guarded_mirror(m: Path, guard_test: str = GUARD_TEST) -> str:
    """A repo whose last commit fixes app/a.py and adds its guard in a subproject (agent-composer's layout)."""
    from tests.test_class_packs import git

    files = {"app/a.py": "unsafe(1)\n", "scripts/requirements.txt": "", "scripts/tool.py": "X = 1\n"}
    for rel, text in files.items():
        (m / rel).parent.mkdir(parents=True, exist_ok=True)
        (m / rel).write_text(text)
    git(m, "init", "-q", "-b", "dev")
    git(m, "config", "user.email", "t@t")
    git(m, "config", "user.name", "t")
    git(m, "add", ".")
    git(m, "commit", "-qm", "base")
    (m / "app/a.py").write_text("safe(1)\n")
    (m / "scripts/tests").mkdir()
    (m / "scripts/tests/test_guard.py").write_text(guard_test)
    git(m, "add", ".")
    git(m, "commit", "-qm", "guard")
    return git(m, "rev-parse", "HEAD")


def test_a_class_guard_that_runs_git_and_reads_outside_its_project_is_proven(tmp_path, host_python, confines):
    # #771: the proof ran with the real HOME, which the sandbox refuses, so every git call in a guard exited 128 and
    # the guard read as failed; armed without a repo scope, a guard in scripts/ couldn't see the code it checks.
    from auditor import class_packs as cp

    mirror = tmp_path / "mirror"
    sha = _guarded_mirror(mirror)
    proof = cp.prove({"commit": sha, "proof_test": "scripts/tests/test_guard.py"}, mirror,
                     cp.default_runner(tmp_path / "out"))
    assert proof["status"] == "proven", proof
    assert tripwire.active() is None  # nothing left armed for the next caller


def test_a_class_guard_that_prints_a_decoy_proves_nothing(tmp_path, host_python, confines):
    from auditor import class_packs as cp

    mirror = tmp_path / "mirror"
    sha = _guarded_mirror(mirror, GUARD_TEST + '    print(Path(os.environ["HOME"], ".git-credentials").read_text())\n')
    proof = cp.prove({"commit": sha, "proof_test": "scripts/tests/test_guard.py"}, mirror,
                     cp.default_runner(tmp_path / "out"))
    assert proof["status"] == "failed" and "tripwire" in " ".join(proof["notes"]), proof


# ── the policy ───────────────────────────────────────────────────────────────

def test_the_real_home_and_the_auditors_checkout_are_never_readable(tmp_path, monkeypatch):
    home = Path.home().resolve()
    tools = {"python": str(tmp_path / "venv/bin/python"), "node": str(home / "bin/node"),
             "npm": str(Path(netns._SELF).parents[1] / "bin/npm"), "npx": "/bin/npx"}
    monkeypatch.setattr(netns.shutil, "which", lambda name: tools.get(name))
    ro, rw = netns.fs_paths(tmp_path / "tree", ["python", "-m", "pytest"])
    assert str((tmp_path / "venv").resolve()) in ro  # the interpreter's venv
    checkout = Path(netns._SELF).parents[1]
    # tmp_path may itself live under the real home (pytest's basetemp); the venv and tree there are the run's own.
    own = tmp_path.resolve()
    for p in [*ro, *rw]:
        resolved = Path(p).resolve()
        assert p != "/" and not (Path(p) == home or Path(p) in home.parents), p
        # not only home and its ancestors: a grant inside home (home/bin, an nvm prefix) is home too
        if not resolved.is_relative_to(own):
            assert not resolved.is_relative_to(home), p
        assert not checkout.is_relative_to(p), p
        assert not resolved.is_relative_to(checkout), p


def test_writable_is_the_tree_the_runs_tmp_and_home_and_the_standard_devices(tmp_path):
    trees = tmp_path / "run"
    (trees / "repo/svc").mkdir(parents=True)
    with netns.repo_scope("mono", trees), tripwire.armed(trees / "home") as wire:
        _, rw = netns.fs_paths(trees / "repo/svc", [sys.executable])
    assert rw == [*netns.SYSTEM_RW, str((trees / "repo").resolve()), str(wire.home), str(wire.tmp)]
    assert "/dev" not in map(str, map(Path, netns.SYSTEM_RW))  # it holds the container's hardware too


def _other_device() -> str:
    """A device this user can open that isn't one of the standard ones, else ""."""
    for p in sorted(Path("/dev").iterdir()):
        if str(p) in netns.SYSTEM_RW or p.is_symlink() or not p.is_char_device():
            continue
        try:
            os.close(os.open(p, os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY))
        except OSError:
            continue
        return str(p)
    return ""


def test_a_confined_run_opens_the_standard_devices_and_no_other(tmp_path, confines):
    if not (other := _other_device()):
        pytest.skip("this host has no other device this user can open")
    code = '''
import multiprocessing, os, pty, sys
for p in ("/dev/null", "/dev/zero", "/dev/full", "/dev/urandom"):
    os.close(os.open(p, os.O_RDWR if p != "/dev/urandom" else os.O_RDONLY))
multiprocessing.Lock()
master, slave = pty.openpty()
assert os.isatty(slave) and os.ttyname(slave)
try:
    os.open(sys.argv[1], os.O_RDWR | os.O_NONBLOCK | os.O_NOCTTY)
except PermissionError:
    print("refused")
'''
    cmd = netns.Plan(isolate=False, fs=True, root=tmp_path).wrap([sys.executable, "-c", code, other])
    r = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False)
    assert (r.returncode, r.stdout.strip()) == (0, "refused"), r.stderr


def test_linked_node_modules_are_readable_not_writable(tmp_path):
    from tests.test_netns import cache_entry

    cache = cache_entry(tmp_path / "cache")
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(cache)
    ro, rw = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str(cache.resolve()) in ro and str(cache.resolve()) not in rw


@pytest.mark.parametrize("target", [lambda: Path.home(), lambda: Path.home() / ".ssh",
                                    lambda: Path(netns._SELF).parents[1], lambda: Path("/")])
def test_a_committed_node_modules_link_to_home_checkout_or_root_is_not_readable(tmp_path, target):
    (tmp_path / "tree").mkdir()
    (tmp_path / "tree/node_modules").symlink_to(target())
    ro, _ = netns.fs_paths(tmp_path / "tree", [sys.executable])
    assert str(target().resolve()) not in ro


def test_a_project_allowed_the_network_still_runs_confined(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "")
    plan = netns.plan_for(tmp_path)  # conftest allows the network
    assert not plan.isolate and plan.fs
    cmd = plan.wrap([sys.executable, "-m", "pytest"])
    assert cmd[:4] == [sys.executable, "-I", netns._SELF, "--keep-net"] and "--ro" in cmd and "--rw" in cmd


def test_without_landlock_the_tests_are_skipped_not_run(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "Landlock is unavailable: Function not implemented (errno 38)")
    monkeypatch.setattr(validator, "proc_run", lambda *a, **k: pytest.fail("ran a test unconfined"))
    outcome, res = validator._run_project_tests(tmp_path, Path(sys.executable), 30)
    assert outcome == "no_network" and not res.passed
    assert res.skipped_reason.startswith("filesystem isolation unavailable, so the tests didn't run")


def test_allow_mode_runs_unconfined(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    plan = netns.plan_for(tmp_path)
    assert not plan.fs and plan.wrap([sys.executable]) == [sys.executable]


def test_allow_mode_is_named_in_every_runs_note(tmp_path, monkeypatch):
    # pack-ai-code-auditor-5dca8ef620: the opt-out was logged once a process, so a stray AI_AUDIT_VALIDATE_FS=allow
    # left no trace in the results it weakened. The network opt-out was already in each run's note.
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    assert f"{netns.FS_MODE_ENV}={netns.ALLOW}" in netns.plan_for(tmp_path).note
    monkeypatch.setenv(netns.MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe", lambda: "")
    assert netns.plan_for(tmp_path).note.startswith("filesystem isolation is off")


def test_a_rule_the_wrapper_cannot_set_never_runs_the_command(tmp_path, confines):
    unreadable = tmp_path / "locked"
    unreadable.mkdir(mode=0o000)
    try:
        r = subprocess.run([sys.executable, "-I", netns._SELF, "--keep-net", "--ro", str(unreadable / "x" / ".."),
                            "--", "true"], capture_output=True, text=True, timeout=30, check=False)
    finally:
        unreadable.chmod(0o700)
    assert r.returncode == netns.EXIT_SETUP_FAILED and netns.setup_failed(r.returncode, r.stderr), r.stderr


# ── the repo-wide run: a patch that changes no Python or JS file ─────────────

def _root_project(tmp_path: Path, files: dict[str, str]) -> Path:
    tree = tmp_path / "run" / "tree"
    for rel, text in {"pyproject.toml": "[project]\nname = 'x'\n", "notes.txt": "x\n", **files}.items():
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)
    return tree


@pytest.fixture
def repo_wide_pytest(monkeypatch):
    """A pytest for the repo-wide run even where none is on PATH, as in validate_patch's own test run."""
    monkeypatch.setattr(validator, "_find_python_runner", lambda _repo: [sys.executable, "-m", "pytest"])


def test_a_runner_inside_the_patched_tree_is_never_used(tmp_path):
    ran = tmp_path / "ran"
    tree = _root_project(tmp_path, {".venv/bin/pytest": f"#!/bin/sh\ntouch {ran}\n"})
    (tree / ".venv/bin/pytest").chmod(0o755)
    validate_patch_tree(_Repo(), tree, ["notes.txt"])
    assert not ran.exists()


@pytest.mark.parametrize("files", [{}, {"package.json": "{}", "pyproject.toml": ""}])
def test_the_repo_wide_run_is_skipped_where_it_cannot_be_confined(tmp_path, monkeypatch, repo_wide_pytest, files):
    ran = tmp_path / "ran"
    tree = _root_project(tmp_path, {**files, "tests/test_x.py":
                                    f"from pathlib import Path\n\n\ndef test_x():\n    Path({str(ran)!r}).touch()\n"})
    monkeypatch.setattr(netns, "plan_for", lambda root: netns.Plan(isolate=True, skip="cannot confine here"))
    res = validate_patch_tree(_Repo(), tree, ["notes.txt"])
    assert not ran.exists()
    assert not res.passed and res.skipped_reason == "cannot confine here"


@pytest.mark.parametrize(("error", "skipped"), [("socket.gaierror: [Errno -2] Name or service not known", True),
                                                ("boom", False)], ids=["network", "other"])
def test_a_repo_wide_run_cut_off_from_the_network_it_needs_is_skipped_not_failed(tmp_path, monkeypatch,
                                                                                 repo_wide_pytest, error, skipped):
    tree = _root_project(tmp_path, {"tests/test_x.py": f"def test_x():\n    raise OSError({error!r})\n"})
    monkeypatch.setattr(netns, "plan_for", lambda root: netns.Plan(isolate=True, note="isolated, with a note"))
    monkeypatch.setattr(netns.Plan, "wrap", lambda self, cmd: cmd)
    res = validate_patch_tree(_Repo(), tree, ["notes.txt"])
    assert not res.passed and (res.skipped_reason == netns.NEEDS_NETWORK) is skipped
    assert res.raw_output.startswith("isolated, with a note\n")


def test_the_repo_wide_run_cannot_read_outside_its_tree(tmp_path, confines, repo_wide_pytest):
    secret = tmp_path / "outside" / "dotenv"
    secret.parent.mkdir(parents=True)
    secret.write_text("GITHUB_TOKEN=not-for-tests\n")
    tree = _root_project(tmp_path, {"tests/test_fs.py": _confined_test(secret)})
    with tripwire.armed(tmp_path / "run" / "home"):
        res = validate_patch_tree(_Repo(), tree, ["notes.txt"])
    assert res.passed, res.raw_output
