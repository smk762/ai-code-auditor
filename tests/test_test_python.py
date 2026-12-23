"""#141: a project's tests run on the interpreter its requires-python asks for."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auditor import validator


def _proj(tmp_path: Path, spec: str | None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    body = '[project]\nname = "p"\nversion = "0"\n' + (f'requires-python = "{spec}"\n' if spec is not None else "")
    (tmp_path / "pyproject.toml").write_text(body)
    return tmp_path


@pytest.mark.parametrize(("spec", "here", "want"), [
    (None, "3.11", "3.11"),            # nothing declared: the image's interpreter, as before
    (">=3.11", "3.11", "3.11"),        # the image satisfies it: no download, same cache keys
    (">=3.12", "3.11", "3.12"),        # argus-scout: the oldest that satisfies it
    (">=3.11,<3.13", "3.13", "3.11"),  # argus-echo's Miso on a 3.13 host
    ("~=3.12.4", "3.11", "3.12"),      # a patch-level floor still picks the minor
    ("<3.12.5", "3.13", "3.9"),
    ("not a spec", "3.11", "3.11"),    # unreadable: keep the old behaviour rather than refuse
])
def test_test_python_picks_the_interpreter(tmp_path: Path, spec, here, want) -> None:
    assert validator.test_python(_proj(tmp_path, spec), here) == (want, "")


@pytest.mark.parametrize("value", ['"x"', "1", '["x"]'])
def test_a_project_that_is_not_a_table_reads_as_undeclared(tmp_path: Path, value: str) -> None:
    (tmp_path / "pyproject.toml").write_text(f"project = {value}\n")
    assert validator.requires_python(tmp_path) == ""
    assert validator.test_python(tmp_path, "3.11") == ("3.11", "")
    assert validator._declared_deps(tmp_path) == ([], [])


@pytest.mark.parametrize("body", [
    "dependencies = 1\n",
    'dependencies = "requests"\n',       # not one spec per character
    'optional-dependencies = "dev"\n',
    "[project.optional-dependencies]\ndev = 1\n",
])
def test_malformed_dependencies_declare_nothing(tmp_path: Path, body: str) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "p"\n' + body)
    assert validator._declared_deps(tmp_path) == ([], [])


def test_no_supported_python_is_an_error(tmp_path: Path) -> None:
    minor, why = validator.test_python(_proj(tmp_path, "==2.7.*"), "3.11")
    assert minor == "" and "==2.7.*" in why


def test_a_project_the_image_cannot_run_builds_its_env_with_uv(tmp_path: Path, monkeypatch) -> None:
    root = _proj(tmp_path / "scout", ">=3.99")
    monkeypatch.setattr(validator, "TEST_PYTHONS", ("3.99",))
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kw):
        calls.append((list(cmd), kw))
        if cmd[1:3] == ["venv", "--seed"]:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True)
            (venv / "pyvenv.cfg").write_text("home = /x\nversion_info = 3.99.1\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator.subprocess, "run", lambda *a, **k: pytest.fail("python -m venv used"))
    monkeypatch.setattr(validator, "_interpreter_starts", lambda python: True)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "secret")  # set, so the allowlist assertion below can fail
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None and validator.venv_python_version(python) == "3.99.1"
    uv_cmd, kw = calls[0]
    assert uv_cmd[1:5] == ["venv", "--seed", "--python", "3.99"]
    cache = (tmp_path / "cache").resolve()
    assert Path(kw["env"]["UV_PYTHON_INSTALL_DIR"]).parent == cache          # writable, never HOME
    assert "AI_AUDIT_API_TOKEN" not in kw["env"]                             # still the child allowlist
    assert "secret" not in kw["env"].values()
    assert calls[1][0][1:4] == ["-m", "pip", "install"]                      # the same install as ever
    # a second call reuses the env; a different interpreter would be a different env
    assert validator.ensure_test_venv(root, tmp_path / "cache")[0] == python and len(calls) == 2


def test_an_unsatisfiable_requires_python_builds_nothing(tmp_path: Path, monkeypatch) -> None:
    root = _proj(tmp_path / "old", "==2.7.*")
    monkeypatch.setattr(validator, "proc_run", lambda *a, **k: pytest.fail("built"))
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert python is None and "requires-python" in err


def _ci(root: Path, *versions: str) -> Path:
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    for i, v in enumerate(versions):
        (wf / f"w{i}.yml").write_text(f"jobs:\n  t:\n    steps:\n      - uses: actions/setup-python@v5\n"
                                      f"        with:\n          python-version: {v}\n")
    return root


@pytest.mark.parametrize(("spec", "pins", "here", "want"), [
    (">=3.11", ['"3.12"', "'3.12'"], "3.11", "3.12"),  # CI runs 3.12, the image 3.11 (ai-code-auditor before #557)
    (None, ["3.12.4"], "3.11", "3.12"),                 # a patch pin names its minor; no spec still follows CI
    (">=3.11", ['"3.12"', '"3.13"'], "3.11", "3.11"),   # CI disagrees with itself: the old rule
    (">=3.11", ["${{ matrix.python }}"], "3.11", "3.11"),  # a matrix: not one version
    (">=3.11", ['["3.11", "3.12"]'], "3.11", "3.11"),   # a list: not one version
    (">=3.13", ['"3.12"'], "3.11", "3.13"),             # a CI pin requires-python rules out is never used
    (">=3.11", [], "3.11", "3.11"),                     # no pin: the old rule
])
def test_the_interpreter_ci_pins_wins_when_it_is_allowed(tmp_path: Path, set_limits, spec, pins, here, want) -> None:
    set_limits({"validate.use_ci_python": True})
    root = _ci(_proj(tmp_path / "p", spec), *pins)
    assert validator.test_python(root, here) == (want, "")


def test_a_project_below_its_repo_reads_the_repos_workflows(tmp_path: Path) -> None:
    repo = _ci(tmp_path / "repo", '"3.12"')
    assert validator.ci_python(_proj(repo / "svc", ">=3.11")) == "3.12"


@pytest.mark.parametrize(("spec", "pins"), [(">=3.11", ['"3.12"']), (None, ['"3.12"'])])
def test_off_by_default_the_image_interpreter_rule_stands(tmp_path: Path, spec, pins) -> None:
    # agent-composer, argus-cull and argus-realms pin 3.12 in CI; on 3.12 ai-code-auditor's suite
    # passed the 600 s per-run limit and every validation timed out (#545), so the setting ships off.
    root = _ci(_proj(tmp_path / "p", spec), *pins)
    assert validator.ci_python(root) == "3.12"
    assert validator.test_python(root, "3.11") == ("3.11", "")


def test_the_checked_in_limits_keep_ci_python_off() -> None:
    import yaml

    real = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "limits.yaml").read_text())
    assert real["validate"]["use_ci_python"] is False


def test_a_ci_python_env_is_never_served_once_the_setting_is_off(tmp_path: Path, set_limits, monkeypatch) -> None:
    """The venv cache keys on the interpreter: a 3.12 env built while the setting was on is a different entry
    from the image interpreter's env the old rule asks for, so turning it off never reuses the 3.12 env."""
    import sys

    here = f"{sys.version_info[0]}.{sys.version_info[1]}"
    other = "3.12" if here != "3.12" else "3.13"
    root = _ci(_proj(tmp_path / "p", ">=3.11"), f'"{other}"')

    def fake_build(cmd, **kw):
        if "venv" in cmd:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "pyvenv.cfg").write_text("home = /x\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_build)
    monkeypatch.setattr(validator.subprocess, "run", fake_build)
    set_limits({"validate.use_ci_python": True})
    assert validator.test_python(root) == (other, "")
    on, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    set_limits({"validate.use_ci_python": False})
    assert validator.test_python(root) == (here, "")
    off, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    assert on is not None and off is not None and on.parent.parent != off.parent.parent


def _fake_uv(monkeypatch) -> list[list[str]]:
    """uv and pip without a network: an env whose interpreter is linked, by absolute path, through uv's directory
    in the cache it was built in. Returns the uv commands run."""
    import sys

    built: list[list[str]] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["venv", "--seed"]:
            built.append(list(cmd))
            base = Path(kw["env"]["UV_PYTHON_INSTALL_DIR"]) / "cpython-3.99" / "python"
            base.parent.mkdir(parents=True, exist_ok=True)
            if not base.is_symlink():
                base.symlink_to(sys.executable)
            (Path(cmd[-1]) / "bin").mkdir(parents=True)
            (Path(cmd[-1]) / "bin" / "python").symlink_to(base)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "TEST_PYTHONS", ("3.99",))
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator.netns, "install_wrap", lambda cmd, **kw: (cmd, ""))
    return built


def test_a_cache_seen_under_another_path_builds_its_own_env(tmp_path: Path, monkeypatch) -> None:
    """The host and the API container share the cache under two paths (#1294): neither is handed the other's env."""
    built = _fake_uv(monkeypatch)
    root = _proj(tmp_path / "miso", ">=3.99")
    host, container = tmp_path / "host", tmp_path / "container"
    on_host, _ = validator.ensure_test_venv(root, host / "cache")
    container.mkdir()
    (host / "cache").rename(container / "cache")  # the same files, and the host's path is gone, as in the container
    python, err = validator.ensure_test_venv(root, container / "cache")
    assert err == "" and len(built) == 2
    assert subprocess.run([str(python), "-c", ""], check=False).returncode == 0
    assert python.parent.parent.name != on_host.parent.parent.name  # the host's env is left alone
    assert (container / "cache" / on_host.parent.parent.name / ".ready").exists()
    assert validator.ensure_test_venv(root, container / "cache") == (python, "") and len(built) == 2


def test_an_env_whose_interpreter_is_gone_is_built_again(tmp_path: Path, monkeypatch) -> None:
    built = _fake_uv(monkeypatch)
    root = _proj(tmp_path / "miso", ">=3.99")
    python, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    python.resolve(strict=True)
    Path(python.readlink()).unlink()
    again, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert (again, err) == (python, "") and len(built) == 2
    assert subprocess.run([str(again), "-c", ""], check=False).returncode == 0


SANDBOXED = ["python", "netns.py", "--"]   # stands for the wrapper's own argv


def _check_answers(monkeypatch, *outcomes) -> list[list[str]]:
    """The interpreter check, through the sandbox wrapper, gets each of *outcomes* in turn, then the last again."""
    left, ran = list(outcomes), []

    def run(cmd, **k):
        ran.append(list(cmd))
        outcome = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(validator.subprocess, "run", run)
    monkeypatch.setattr(validator.netns, "install_wrap", lambda cmd, **kw: ([*SANDBOXED, *cmd], ""))
    monkeypatch.setattr(validator.time, "sleep", lambda s: None)
    return ran


def _exit(code: int, stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, b"", stderr.encode())


SAYS_NOTHING = [
    subprocess.TimeoutExpired("python", 60), OSError(11, "no more processes"),
    OSError(2, "No such file or directory"),                     # the wrapper's interpreter, not the env's
    _exit(-9),
    _exit(125, "ai-audit-netns: landlock_create_ruleset failed: Too many open files (errno 24)"),
    _exit(125),
    _exit(127, "{python}: Cannot allocate memory\n"), _exit(127, "{python}: Text file busy\n"),
    _exit(127, "{python}: Operation not permitted\n"),           # an exec error that isn't about the path
    _exit(127, "{python}: error while loading shared libraries: libc.so.6: failed to map segment from shared object:"
               " Cannot allocate memory\n"),
    _exit(1, f"Traceback (most recent call last):\n  File \"{Path(validator.netns.__file__).resolve()}\", line 1, in main\nOSError\n"),
    _exit(1, "MemoryError\n"),
]


def _named(outcome, python: Path):
    if isinstance(outcome, subprocess.CompletedProcess):
        return _exit(outcome.returncode, outcome.stderr.decode().replace("{python}", str(python)))
    return outcome


@pytest.mark.parametrize("outcome", SAYS_NOTHING)
def test_a_check_that_could_not_run_keeps_the_env(tmp_path: Path, monkeypatch, outcome) -> None:
    """Another run may be using it: only an interpreter that can't start here is a reason to remove the env. Nor is
    the env handed out on a check that said nothing, and the interpreter is never run without the sandbox."""
    built = _fake_uv(monkeypatch)
    root = _proj(tmp_path / "miso", ">=3.99")
    python, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    env = python.parent.parent
    with monkeypatch.context() as m:
        ran = _check_answers(m, _named(outcome, python))
        assert validator._interpreter_starts(python) is None
        got, err = validator.ensure_test_venv(root, tmp_path / "cache")
        assert got is None and "neither used nor removed" in err and str(tmp_path) not in err
        assert "validate again" in validator.public_cause(err)   # what a PR comment says: not a build that failed
        tries = 1 if isinstance(outcome, subprocess.TimeoutExpired) else 3
        assert len(ran) == 2 * tries and all(c[:3] == SANDBOXED for c in ran)   # tried again, always confined
    assert (env / ".ready").exists() and python.is_symlink() and len(built) == 1
    assert validator.ensure_test_venv(root, tmp_path / "cache") == (python, "") and len(built) == 1


def test_a_check_that_fails_once_for_the_hosts_reasons_is_tried_again(tmp_path: Path, monkeypatch) -> None:
    python = tmp_path / "bin" / "python"
    ran = _check_answers(monkeypatch, _exit(125), _exit(0))
    assert validator._interpreter_starts(python) is True and len(ran) == 2


@pytest.mark.parametrize("outcome", [
    _exit(127, "{python}: No such file or directory\n"), _exit(127, "{python}: Permission denied\n"),
    _exit(127, "{python}: Exec format error\n"),
    _exit(127, "{python}: error while loading shared libraries: libpython3.99.so: cannot open shared object file\n"),
    _exit(1, "Fatal Python error: init_fs_encoding\n"), _exit(-11)])
def test_an_env_whose_interpreter_cannot_start_is_built_again(tmp_path: Path, monkeypatch, outcome) -> None:
    built = _fake_uv(monkeypatch)
    root = _proj(tmp_path / "miso", ">=3.99")
    python, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    (python.parent / "old").touch()
    with monkeypatch.context() as m:
        ran = _check_answers(m, _named(outcome, python))
        assert validator._interpreter_starts(python) is False and len(ran) == 1
        assert validator.ensure_test_venv(root, tmp_path / "cache") == (python, "") and len(built) == 2
    assert not (python.parent / "old").exists()


def test_the_check_tells_a_busy_file_from_a_broken_one_through_the_real_sandbox(tmp_path: Path, monkeypatch) -> None:
    import shutil

    from auditor import netns

    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    if reason := netns.probe_fs():
        pytest.skip(f"this host can't confine with Landlock: {reason}")
    monkeypatch.setattr(validator.time, "sleep", lambda s: None)
    python = tmp_path / "env" / "bin" / "python"
    python.parent.mkdir(parents=True)
    assert validator._interpreter_starts(python) is False   # gone
    python.write_bytes(b"\x00not a program")
    python.chmod(0o755)
    assert validator._interpreter_starts(python) is False   # not a program
    shutil.copy(shutil.which("true"), python)
    assert validator._interpreter_starts(python) is True
    with open(python, "r+b"):   # being written: ETXTBSY
        # The spawn must raise, or this host never hit the busy-file case and the None check would be skipped.
        with pytest.raises(OSError):
            subprocess.run([str(python)], check=False)
        assert validator._interpreter_starts(python) is None
    assert validator._interpreter_starts(python) is True


def test_the_interpreter_check_runs_what_the_install_left_only_confined(tmp_path: Path, monkeypatch) -> None:
    """The install may write its whole env, the interpreter's own path included: the check runs that file as an
    install runs, never with the service's own reach, and not at all where it can't be confined."""
    from auditor import netns

    out = tmp_path / "outside"
    out.mkdir()
    env = tmp_path / "env" / "bin"
    env.mkdir(parents=True)
    python = env / "python"
    python.write_text(f"#!/bin/sh\necho ran > {out}/ran\nexit 0\n")
    python.chmod(0o755)
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    reason = netns.probe_fs()
    monkeypatch.setattr(netns, "probe_fs", lambda: "Landlock is unavailable: no")
    assert validator._interpreter_starts(python) is None and not (out / "ran").exists()   # not run, so not trusted
    if reason:
        pytest.skip(f"this host can't confine with Landlock: {reason}")
    monkeypatch.setattr(netns, "probe_fs", lambda: "")
    validator._interpreter_starts(python)
    assert not (out / "ran").exists()
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)   # the host-wide opt-out: it does run, so the test can tell
    assert validator._interpreter_starts(python) and (out / "ran").exists()


def test_the_interpreter_check_runs_no_installed_package_code(tmp_path: Path) -> None:
    """A .pth file runs at start-up, and the patch under test picks the packages: the check is outside the sandbox."""
    import sys
    import venv

    venv.create(tmp_path / "env", with_pip=False)
    site = next((tmp_path / "env" / "lib").glob("python*/site-packages"))
    (site / "x.pth").write_text(f"import pathlib; pathlib.Path({str(tmp_path / 'ran')!r}).touch()\n")
    python = tmp_path / "env" / "bin" / "python"
    assert validator._interpreter_starts(python) and not (tmp_path / "ran").exists()
    subprocess.run([str(python), "-c", ""], check=True)
    assert (tmp_path / "ran").exists(), sys.version  # the file does run in a normal start
