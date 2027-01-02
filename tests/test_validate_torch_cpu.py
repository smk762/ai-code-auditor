"""#1295: a validation env installs the CPU builds of the torch packages a project pins. PyPI's Linux wheels bring
the CUDA libraries (most of a 8 GB env that no test uses); PyTorch's CPU index has the same versions without them.

Installs run for untrusted patches, so what matters most here is what a requirements line can't do: pick the index,
add a package to the CPU step, or pass pip an option through it."""
from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import netns, validator
from tests.test_confined_install import _flags

PINS = ["torch==2.9.1", "torchaudio==2.9.1", "torchcodec==0.9.1"]


@pytest.fixture
def cpu_on(set_limits) -> None:
    set_limits({"validate.torch_cpu": True})


def test_exact_pins_of_the_torch_packages_are_the_cpu_step(cpu_on) -> None:
    lines = [*PINS, "Torch_Vision==0.24.1", "moshi==0.2.13", "transformers==4.57.6", "numpy==2.3.0",
             'bitsandbytes==0.49.2; sys_platform == "linux"']
    assert validator.torch_cpu_pins(lines, "3.12") == sorted(PINS)  # torch_vision is no torch package of ours
    assert validator.torch_cpu_pins(["torchvision==0.24.1 ; python_version >= '3.10'"], "3.12") == ["torchvision==0.24.1"]


@pytest.mark.parametrize("line", [
    "torch>=2.6",                                   # a range: the version is the resolver's to pick
    "torch",
    "torch==2.9.*",
    "torch===2.9.1",
    "torch==2.9.1+cu124",                           # the project asked for a CUDA build
    "torch==2.9.1,!=2.9.0",
    "torch @ https://example.invalid/torch-2.9.1-cp312-cp312-linux_x86_64.whl",
    "torch==2.9.1; python_version < '3.10'",       # not for this interpreter
    "torch==2.9.1 --index-url https://example.invalid/simple",   # no requirement at all: pip's to refuse
    "torch==2.9.1 --no-deps -r /etc/passwd",
    "numpy==2.3.0",                                 # the CPU index has a copy; it is never asked for one
    "requests==2.32.0",
], ids=lambda s: s[:28])
def test_anything_else_is_left_to_the_usual_install(cpu_on, line: str) -> None:
    assert validator.torch_cpu_pins([line], "3.12") == []


def test_only_a_parsed_name_and_version_reach_the_cpu_step(cpu_on) -> None:
    """Never the line: what comes back can't carry an option, a URL or a marker to pip."""
    got = validator.torch_cpu_pins(["  TORCH == 2.9.1 ; python_version >= '3.9'  ", "torchaudio==2.9.1"], "3.12")
    assert got == ["torch==2.9.1", "torchaudio==2.9.1"]


def test_two_pins_of_one_name_or_an_index_of_the_projects_own_leave_it_alone(cpu_on) -> None:
    assert validator.torch_cpu_pins(["torch==2.9.1", "torch==2.4.0", "torchaudio==2.9.1"], "3.12") == ["torchaudio==2.9.1"]
    assert validator.torch_cpu_pins(["torch==2.9.1", "torch>=2"], "3.12") == []
    for opt in ("--extra-index-url https://download.pytorch.org/whl/cu124", "-i https://example.invalid/simple",
                "--index-url=https://example.invalid/simple", "--find-links wheels/", "-f wheels/", "--no-index",
                # pip also reads a short option with its value attached, and any unambiguous start of a long one
                "-ihttps://example.invalid/simple", "-fwheels/", "--index https://example.invalid/simple",
                "--extra-index https://example.invalid/simple", "--find wheels/", "--no-i"):
        assert validator.torch_cpu_pins([opt, *PINS], "3.12") == [], opt
    for opt in ("--pre", "--prefer-binary", "--trusted-host example.invalid", "--only-binary :all:"):   # no index named
        assert validator.torch_cpu_pins([opt, *PINS], "3.12") == sorted(PINS), opt


def test_torch_keeps_its_usual_build_unless_every_torch_package_named_takes_the_cpu_one(cpu_on) -> None:
    """PyPI's torchaudio and torchvision wheels load libtorch_cuda.so, which a CPU torch doesn't have: a CPU torch
    beside one of them is an env whose native code doesn't load. The other way round works.

    torchaudio is returned when that name is one exact pin, with or without an extra: ``torchaudio[opt]==2.9.1``
    is the same distribution as ``torchaudio==2.9.1`` (the extra only names dependencies the usual install adds),
    so both cases return ``torchaudio==2.9.1`` and torch keeps the CPU build when every other named torch package
    is one exact pin too. It is not returned when the torchaudio line itself is not one exact pin — a range leaves
    that name, and torch with it, to the usual install. Two pins of torchvision are that case for torchvision,
    which is why torchaudio comes back alone there and torch does not."""
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchaudio>=2.9"], "3.12") == []
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchvision"], "3.12") == []
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchaudio==2.9.1", "torchvision==0.24.1", "torchvision==0.24.0"],
                                    "3.12") == ["torchaudio==2.9.1"]
    # same distribution as the pin above; brackets are not part of what is returned
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchaudio[opt]==2.9.1", "torchcodec==0.9.1"],
                                    "3.12") == ["torch==2.9.1", "torchaudio==2.9.1", "torchcodec==0.9.1"]
    assert validator.torch_cpu_pins(["torch[opt]==2.9.1"], "3.12") == ["torch==2.9.1"]
    # one that isn't installed on this interpreter is no part of the env
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchvision>=0.20; python_version < '3.10'"],
                                    "3.12") == ["torch==2.9.1"]


def test_unevaluable_marker_is_unpinned_so_torch_keeps_the_usual_build(cpu_on) -> None:
    """A marker packaging can't evaluate is not a false one: the line may still install from PyPI, so the name
    counts as not exactly pinned (empty sentinel) and torch keeps its usual build beside it. A false marker is
    not installed on this interpreter, so it does not take torch with it."""
    from packaging.requirements import Requirement

    env = {"python_version": "3.12", "python_full_version": "3.12.0", "extra": ""}
    # ``~=`` is a marker operator with no string fallback. A non-version lhs (sys_platform) makes Specifier
    # raise InvalidVersion, which packaging then reports as ValueError rather than true or false.
    candidates = (
        "torchvision==0.24.1; sys_platform ~= '1.0'",
        "torchvision==0.24.1; python_version ~= '1'",
        "torchvision==0.24.1; os_name ~= '1.0'",
    )
    sibling = ""
    seen: list[str] = []
    for line in candidates:
        marker = Requirement(line).marker
        assert marker is not None
        try:
            seen.append(f"{line} -> {marker.evaluate(env)!r}")
        except ValueError:
            sibling = line
            break
    if not sibling:
        import inspect

        from packaging import markers

        src = inspect.getsource(markers._eval_op)
        keep = [ln.strip() for ln in src.splitlines()
                if any(k in ln for k in ("except", "raise", "Invalid", "oper", "ValueError"))]
        raise AssertionError("no ValueError; " + " ; ".join(seen) + " || " + " | ".join(keep))
    # CPU torch beside a sibling pip may take from PyPI doesn't load; a CPU sibling beside PyPI torch does
    assert validator.torch_cpu_pins(["torch==2.9.1", sibling], "3.12") == []
    assert validator.torch_cpu_pins(["torch==2.9.1", "torchaudio==2.9.1", sibling], "3.12") == ["torchaudio==2.9.1"]
    # the unevaluable name itself is not handed to the CPU step
    assert validator.torch_cpu_pins([sibling], "3.12") == []


def test_off_unless_the_setting_is_on(set_limits) -> None:
    assert validator.torch_cpu_pins(PINS, "3.12") == []          # the code default
    set_limits({"validate.torch_cpu": True})
    assert validator.torch_cpu_pins(PINS, "3.12") == sorted(PINS)


# ── the build ───────────────────────────────────────────────────────────────────────────────────────────────

def _project(root: Path, *lines: str) -> Path:
    root.mkdir(parents=True)
    (root / "requirements.txt").write_text("\n".join(lines) + "\n")
    return root


@pytest.fixture
def confined(monkeypatch) -> None:
    """Installs run confined, as in production (conftest turns the isolation off)."""
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "")


@pytest.fixture
def runs(monkeypatch, confined) -> list[tuple[list[str], dict]]:
    seen: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kw):
        seen.append((list(cmd), kw.get("env") or {}))
        if cmd[1:3] == ["venv", "--seed"]:
            (Path(cmd[-1]) / "bin").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    return seen


def _pip(cmd: list[str]) -> list[str]:
    """The pip command a confined install wraps."""
    return cmd[cmd.index("--") + 1:]


def test_the_cpu_wheels_go_in_first_from_the_fixed_index_and_nothing_else_does(tmp_path, cpu_on, runs, monkeypatch):
    monkeypatch.setenv("PIP_EXTRA_INDEX_URL", "https://mirror.invalid/simple")   # the host's, kept for the usual install
    monkeypatch.setenv("PIP_INDEX_URL", "https://mirror.invalid/simple")
    root = _project(tmp_path / "miso", *PINS, "moshi==0.2.13", "numpy==2.3.0")
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None
    (first, env1), (second, env2) = [(c, e) for c, e in runs if "pip" in c]
    assert _pip(first)[1:] == ["-m", "pip", "install", "-q", "--disable-pip-version-check", "--no-deps",
                               "--only-binary", ":all:", "--index-url", validator.TORCH_CPU_INDEX, *sorted(PINS)]
    assert validator.TORCH_CPU_INDEX == "https://download.pytorch.org/whl/cpu"
    # that step reads no other index: not the host's mirror, not a pip.conf
    assert "PIP_EXTRA_INDEX_URL" not in env1 and "PIP_INDEX_URL" not in env1 and env1["PIP_CONFIG_FILE"] == os.devnull
    # confined like the install itself, and it can't read the requirements file or the tree
    assert first[:2] == [sys.executable, "-I"] and "--keep-net" in first[:first.index("--")]
    assert str(root) not in _flags(first, "--ro") + _flags(first, "--rw")
    # then the same install as ever, from the usual index, with every line the project declared
    assert _pip(second)[1:6] == ["-m", "pip", "install", "-q", "--disable-pip-version-check"]
    assert validator.TORCH_CPU_INDEX not in second and "--no-deps" not in second
    assert env2["PIP_EXTRA_INDEX_URL"] == "https://mirror.invalid/simple"
    reqs = Path(_pip(second)[-1]).read_text().splitlines()
    assert set(PINS) <= set(reqs) and "numpy==2.3.0" in reqs


def test_a_requirements_extra_is_still_that_cpu_wheel(tmp_path, cpu_on, runs) -> None:
    """A project's requirements line is the way in. ``torchaudio[opt]==2.9.1`` is the torchaudio 2.9.1 wheel, so
    the CPU step pins that name and version — never the brackets — and torch keeps its CPU build. The usual
    install still sees the extra, which is only dependencies. Two version pins of one name are a different
    distribution: torchaudio is returned then and torch is not, which an extra does not cause."""
    root = _project(tmp_path / "miso", "torch==2.9.1", "torchaudio[opt]==2.9.1", "torchcodec==0.9.1")
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None
    (first, _), (second, _) = [(c, e) for c, e in runs if "pip" in c]
    pip = _pip(first)
    assert pip[pip.index("--index-url") + 1:] == [validator.TORCH_CPU_INDEX, "torch==2.9.1",
                                                  "torchaudio==2.9.1", "torchcodec==0.9.1"]
    assert all("[" not in arg for arg in pip)
    assert "torchaudio[opt]==2.9.1" in Path(_pip(second)[-1]).read_text().splitlines()


def test_a_project_without_a_pin_installs_exactly_as_before(tmp_path, cpu_on, runs, set_limits):
    root = _project(tmp_path / "svc", "torch>=2.6", "six")
    python, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    assert len([c for c, _ in runs if "pip" in c]) == 1
    set_limits({"validate.torch_cpu": False})
    assert validator.ensure_test_venv(root, tmp_path / "cache")[0] == python   # and under the same key


def test_a_cpu_env_is_not_the_env_the_same_lines_built_before(tmp_path, runs, set_limits):
    """An 8 GB env built before the setting must not be handed out as the CPU one, nor the reverse."""
    root = _project(tmp_path / "miso", *PINS)
    off, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    set_limits({"validate.torch_cpu": True})
    on, _ = validator.ensure_test_venv(root, tmp_path / "cache")
    assert off != on and len([c for c, _ in runs if "pip" in c]) == 3   # one install, then the CPU step and one


def test_a_version_with_no_cpu_build_gets_the_usual_install(tmp_path, cpu_on, confined, monkeypatch, caplog):
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(list(cmd))
        if "--no-deps" in cmd:
            raise subprocess.CalledProcessError(1, cmd, "", "ERROR: No matching distribution found for torch==2.9.1")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    root = _project(tmp_path / "miso", *PINS)
    with caplog.at_level("WARNING"):
        python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None and len(seen) == 2 and "--no-deps" not in seen[1]
    assert "no CPU build" in caplog.text


def test_a_cuda_companion_rebuild_is_stored_under_the_key_it_was_built_from(tmp_path, cpu_on, confined, monkeypatch,
                                                                            set_limits):
    """The fallback rebuilds with the default torch builds. That env is the one the same lines name with no
    torch-cpu line: marking the CPU-keyed directory ready would hand a CUDA torch to every later caller of that key."""
    cpu_dirs: list[Path] = []

    def fake_run(cmd, **kw):
        if "-r" in cmd and not cpu_dirs:
            site = next((tmp_path / "cache").glob("repo-*/lib/python*/site-packages"))
            cpu_dirs.append(site.parents[2])  # site-packages / pythonX.Y / lib / venv
            (site / "torchvision-0.24.1.dist-info").mkdir()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    root = _project(tmp_path / "vision", "torch==2.9.1", "timm==1.0.22")
    cache = tmp_path / "cache"
    python, err = validator.ensure_test_venv(root, cache)
    assert err == "" and python is not None
    env = python.parent.parent
    # the directory the CPU step started in is not the one handed out, and it is not ready
    assert cpu_dirs and env != cpu_dirs[0] and not (cpu_dirs[0] / ".ready").exists()
    assert (env / ".ready").read_text() == env.name.removeprefix("repo-")
    set_limits({"validate.torch_cpu": False})
    again, err = validator.ensure_test_venv(root, cache)
    assert err == "" and again == python  # the key with no torch-cpu line finds this env


def test_a_failed_companion_rebuild_is_removed_while_its_lock_is_held(tmp_path, cpu_on, confined, monkeypatch):
    """Another process may be waiting to build that same env: removed after the lock is let go, it is theirs that goes."""
    installs: list[Path] = []

    def fake_run(cmd, **kw):
        if "-r" in cmd:
            env = Path(cmd[cmd.index("--") + 1]).parent.parent
            installs.append(env)
            if len(installs) == 2:
                raise subprocess.CalledProcessError(1, cmd, "", "ERROR: no space left")
            site = next(env.glob("lib/python*/site-packages"))
            (site / "torchvision-0.24.1.dist-info").mkdir()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    checked: list[str] = []
    unlocked: list[str] = []
    rmtree = shutil.rmtree

    def watched(path, *args, **kw):
        p = Path(path)
        if p.is_dir() and p.name.startswith("repo-"):
            lock_file = p.parent / f".{p.name}.lock"
            assert lock_file.exists(), f"missing lock file {lock_file} while removing {p}"
            checked.append(p.name)
            with open(lock_file) as lock:
                with contextlib.suppress(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    unlocked.append(p.name)
        rmtree(path, *args, **kw)

    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator.shutil, "rmtree", watched)
    root = _project(tmp_path / "vision", "torch==2.9.1", "timm==1.0.22")
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert python is None and "no space left" in err
    assert len(installs) == 2 and installs[0] != installs[1] and not any(env.exists() for env in installs)
    assert set(checked) >= {env.name for env in installs}
    assert unlocked == []


def test_a_torch_package_another_dependency_brings_gets_the_env_built_the_usual_way(tmp_path, cpu_on, confined,
                                                                                       monkeypatch, caplog):
    """The project pins torch and names no torchvision, but a package it needs does. PyPI's torchvision doesn't
    import beside a CPU torch, so that env is built again without the CPU step."""
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(list(cmd))
        if "-r" in cmd and len(seen) == 2:   # the usual install after the CPU step: a dependency's torchvision
            site = next((tmp_path / "cache").glob("repo-*/lib/python*/site-packages"))
            (site / "torchvision-0.24.1.dist-info").mkdir()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    root = _project(tmp_path / "vision", "torch==2.9.1", "timm==1.0.22")
    with caplog.at_level("WARNING"):
        python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None
    assert ["--no-deps" in c for c in seen] == [True, False, False]   # the CPU step, the install, the install again
    assert not list(python.parent.parent.glob("lib/python*/site-packages/torchvision-*"))   # in a fresh env
    assert "torchvision came from the usual index" in caplog.text


def test_only_a_companion_the_cpu_step_did_not_install_beside_a_cpu_torch_counts(tmp_path) -> None:
    site = tmp_path / "lib" / "python3.12" / "site-packages"
    for name in ("torch-2.9.1+cpu", "torchaudio-2.9.1+cpu", "torchvision-0.24.1", "torchcodec-0.9.1"):
        (site / f"{name}.dist-info").mkdir(parents=True)
    assert validator.usual_torch_companions(tmp_path, ["torch==2.9.1", "torchaudio==2.9.1"]) == ["torchvision"]
    assert validator.usual_torch_companions(tmp_path, ["torch==2.9.1", "torchaudio==2.9.1", "torchvision==0.24.1"]) == []
    assert validator.usual_torch_companions(tmp_path, ["torchaudio==2.9.1"]) == []   # torch has its usual build
    assert validator.usual_torch_companions(tmp_path, []) == []


def test_a_uv_env_keeps_no_uv_cache_in_the_cache_dir(tmp_path, runs, monkeypatch):
    """uv's cache can't be trimmed a file at a time, so each build has its own and takes it away."""
    from tests.test_test_python import _proj

    monkeypatch.setattr(validator, "_interpreter_starts", lambda python: True)
    monkeypatch.setattr(validator, "TEST_PYTHONS", ("3.99",))
    root = _proj(tmp_path / "old", "==3.99.*")
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None
    uv_env = next(e for c, e in runs if c[1:3] == ["venv", "--seed"])
    cache = (tmp_path / "cache").resolve()
    assert cache in Path(uv_env["UV_CACHE_DIR"]).parents and not Path(uv_env["UV_CACHE_DIR"]).parent.exists()
    assert not (cache / ".uv-cache").exists()


def test_one_env_serves_a_project_whatever_its_directory_is_called(tmp_path, runs, monkeypatch) -> None:
    """A readiness check exports a commit to ``tree`` and a validation to ``repo``: one env, built once."""
    monkeypatch.setattr(validator, "_interpreter_starts", lambda python: True)
    before = len(runs)
    envs = [validator.ensure_test_venv(_project(tmp_path / name, "httpx==0.27.0"), tmp_path / "cache")[0]
            for name in ("tree", "repo")]
    built = len(runs) - before
    assert envs[0] is not None and envs[0] == envs[1] and built == 1  # one build, for both directory names
    other = validator.ensure_test_venv(_project(tmp_path / "other", "httpx==0.28.0"), tmp_path / "cache")[0]
    assert other is not None and other != envs[0] and len(runs) == before + built + 1  # other deps: another env
