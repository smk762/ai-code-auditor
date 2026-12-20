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
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "secret")  # set, so the allowlist assertion below can fail
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None and validator.venv_python_version(python) == "3.99.1"
    uv_cmd, kw = calls[0]
    assert uv_cmd[1:5] == ["venv", "--seed", "--python", "3.99"]
    cache = (tmp_path / "cache").resolve()
    assert Path(kw["env"]["UV_PYTHON_INSTALL_DIR"]).parent == cache  # writable, never HOME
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


def _fake_builds(monkeypatch) -> list[list[str]]:
    """Stands in for uv and pip: a uv env's python links into UV_PYTHON_INSTALL_DIR by absolute path, as uv makes it."""
    built: list[list[str]] = []

    def run(cmd, **kw):
        if "venv" in cmd and "--python" in cmd:
            home = Path(kw["env"]["UV_PYTHON_INSTALL_DIR"]) / "cpython" / "bin" / "python"
            home.parent.mkdir(parents=True, exist_ok=True)
            home.write_text("")
            bin_ = Path(cmd[-1]) / "bin"
            bin_.mkdir(parents=True)
            (bin_ / "python").symlink_to(home)
            built.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", run)
    return built


def test_an_env_built_under_another_path_of_the_cache_is_never_reused(tmp_path: Path, monkeypatch) -> None:
    """#1294: the host and the API container share the cache under two paths."""
    built = _fake_builds(monkeypatch)
    monkeypatch.setattr(validator, "test_python", lambda root: ("3.9", ""))
    proj, host, container = _proj(tmp_path, "==3.9.*"), tmp_path / "host", tmp_path / "container"
    one, err = validator.ensure_test_venv(proj, host)
    assert one and one.exists(), err
    host.rename(container)  # the same files, seen at the other path: the host's links lead nowhere
    two, err = validator.ensure_test_venv(proj, container)
    assert two and two.exists() and two.parent.parent.name != one.parent.parent.name, err
    assert validator.ensure_test_venv(proj, container) == (two, "") and len(built) == 2  # then cached


def test_an_env_whose_interpreter_is_gone_is_rebuilt(tmp_path: Path, monkeypatch) -> None:
    built = _fake_builds(monkeypatch)
    monkeypatch.setattr(validator, "test_python", lambda root: ("3.9", ""))
    proj, cache = _proj(tmp_path, "==3.9.*"), tmp_path / "cache"
    python, _ = validator.ensure_test_venv(proj, cache)
    python.resolve().unlink()
    assert not python.exists()
    again, err = validator.ensure_test_venv(proj, cache)
    assert again == python and python.exists() and len(built) == 2, err
