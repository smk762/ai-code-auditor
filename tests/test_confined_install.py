"""validate_patch's dependency installs keep the network but not the files, and Go/Rust tests fail closed.

pip runs a package's build code, and the patch picks the packages, so ``ensure_test_venv``'s install runs under
``netns.install_wrap``: readable the system and the interpreter, writable its venv, caches and temp, never the tree
under test, HOME, the system temp dir or the auditor's checkout. ``go test`` and ``cargo test`` have no sandbox
yet, so they don't run unless the host or the project opted out of isolation.

conftest turns both isolations off; each test here sets the mode it means."""
from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from auditor import netns, proc, tripwire, validate_cache, validate_node, validator

# the go test and cargo test runners, named once for every test of them (tests/test_private_access_guard.py)
GO_CARGO = {"go test": validator._run_go, "cargo test": validator._run_rust}


def _flags(cmd: list[str], flag: str) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == flag]


@pytest.fixture
def fs_isolate(monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "")


def test_install_keeps_the_network_and_confines_files(tmp_path, fs_isolate):
    venv, cache = tmp_path / "venv", tmp_path / "cache"
    cmd, why = netns.install_wrap([sys.executable, "-m", "pip", "install", "x"], rw=[venv, cache])
    assert why == ""
    assert "--keep-net" in cmd and cmd[cmd.index("--") + 1:] == [sys.executable, "-m", "pip", "install", "x"]
    rw = _flags(cmd, "--rw")
    ro = _flags(cmd, "--ro")
    assert str(venv) in rw and str(cache) in rw
    # never the system temp dir (trees are exported there), HOME or the auditor's checkout, nor an
    # ancestor mount that would expose them. Resolve both sides so a symlink or an unresolved
    # checkout path cannot hide a hit, and so /tmp vs its real path still matches.
    home = Path.home().resolve()
    checkout = Path(netns._SELF).resolve().parents[1]
    temp = Path(tempfile.gettempdir()).resolve()
    for path in rw:
        p = Path(path).resolve()
        assert not any(p == temp or temp.is_relative_to(p) or p == home or home.is_relative_to(p) or p.is_relative_to(home) or p == checkout or checkout.is_relative_to(p) or p.is_relative_to(checkout) for protected in (temp, home, checkout) for _ in [0]), path
    for path in ro:
        p = Path(path).resolve()
        assert not any(p == home or home.is_relative_to(p) or p.is_relative_to(home) or p == checkout or checkout.is_relative_to(p) or p.is_relative_to(checkout) for protected in (home, checkout) for _ in [0]), path


def test_install_under_a_tripwire_writes_its_decoy_home_and_tmp(tmp_path, fs_isolate):
    wire = tripwire.arm(tmp_path / "run" / "home")
    token = tripwire.set_active(wire)
    try:
        cmd, _ = netns.install_wrap([sys.executable, "-c", "pass"], rw=[tmp_path / "venv"])
    finally:
        tripwire.reset_active(token)
    rw = _flags(cmd, "--rw")
    assert str(wire.home) in rw and str(wire.tmp) in rw
    assert str(tmp_path / "run") not in rw  # the tree beside them stays out


def test_install_refused_when_landlock_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "Landlock is unavailable: Function not implemented (errno 38)")
    cmd, why = netns.install_wrap([sys.executable, "-c", "pass"], rw=[tmp_path])
    assert cmd == [] and "dependencies weren't installed" in why and "errno 38" in why


def test_install_unconfined_only_by_the_host_wide_opt_out(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ALLOW)
    assert netns.install_wrap(["pip", "install", "x"], rw=[tmp_path]) == (["pip", "install", "x"], "")


def test_confined_install_really_cannot_read_the_tree_or_home(tmp_path, monkeypatch):
    """End to end on a kernel with Landlock: the command runs, writes its venv, reads neither a tree nor HOME."""
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    if reason := netns._run_probe(flag="--probe-fs"):
        pytest.skip(f"this host can't confine with Landlock: {reason}")
    monkeypatch.setattr(netns, "probe_fs", lambda: "")
    # In the system temp dir, where validate_patch exports trees: the install isn't given it.
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "code.py").write_text("SECRET = 1\n")
    venv = tmp_path / "venv"
    venv.mkdir()
    probe = (
        "import sys\n"
        "for p in sys.argv[1:]:\n"
        "    try:\n"
        "        open(p).read(1); print('READ', p)\n"
        "    except PermissionError:\n"
        "        print('denied', p)\n"
        f"open({str(venv / 'ok')!r}, 'w').write('x')\n"
    )
    home_file = next((p for p in Path.home().iterdir() if p.is_file()), None)
    targets = [str(tree / "code.py"), str(Path(netns._SELF).parents[1] / "CLAUDE.md"),
               *([str(home_file)] if home_file else [])]
    missing = [path for path in targets if not Path(path).is_file()]
    assert not missing, f"probe targets must exist: {missing}"
    cmd, why = netns.install_wrap([sys.executable, "-c", probe, *targets], rw=[venv])
    assert why == ""
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=60).stdout
    assert "READ" not in out, out
    assert out.count("denied") == len(targets)
    assert (venv / "ok").read_text() == "x"


def test_ensure_test_venv_installs_through_the_wrapper(tmp_path, fs_isolate, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "requirements.txt").write_text("six\n")
    seen: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kw):
        seen.append((list(cmd), kw.get("env") or {}))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator, "proc_run", fake_run)
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert err == "" and python is not None
    install, env = next((c, e) for c, e in seen if "pip" in c)
    assert install[:4] == [sys.executable, "-I", netns._SELF, "--keep-net"]
    assert env["PIP_CONFIG_FILE"] == os.devnull
    # no tripwire here: a private HOME/TMPDIR under the cache, never the host's
    assert env["TMPDIR"] == env["HOME"] and env["HOME"] in _flags(install, "--rw")
    assert not Path(env["HOME"]).exists()  # removed once the env is built


def test_ensure_test_venv_installs_nothing_when_it_cannot_confine(tmp_path, monkeypatch):
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "Landlock is unavailable: no")
    root = tmp_path / "proj"
    root.mkdir()
    (root / "requirements.txt").write_text("six\n")
    calls: list[list[str]] = []
    built: list[Path] = []

    real = subprocess.run

    def run(cmd, **kw):
        out = real(cmd, **kw)
        if "venv" in cmd and Path(cmd[-1]).is_dir():
            built.append(Path(cmd[-1]))
        return out

    monkeypatch.setattr(validator.subprocess, "run", run)
    monkeypatch.setattr(validator, "proc_run", lambda cmd, **kw: calls.append(cmd))
    python, err = validator.ensure_test_venv(root, tmp_path / "cache")
    assert python is None and "dependencies weren't installed" in err
    assert not any("pip" in c for c in calls)
    assert len(built) == 1 and built[0].name.startswith(f"{validate_cache.ENV_PREFIX}-")
    assert not built[0].exists()  # the half-built venv is gone


def test_no_env_is_built_for_tests_that_could_not_run_isolated(tmp_path, monkeypatch):
    root = tmp_path / "tree" / "svc"
    (root / "app").mkdir(parents=True)
    (root / "requirements.txt").write_text("")
    (root / "app" / "a.py").write_text("X = 1\n")
    monkeypatch.setattr(netns, "plan_for", lambda r: netns.Plan(isolate=True, skip="network isolation unavailable"))
    monkeypatch.setattr(validator, "ensure_test_venv", lambda *a, **k: pytest.fail("built an env it can't use"))
    skips: list[str] = []
    ran = validator._test_python_projects(tmp_path / "tree", ["svc/app/a.py"], tmp_path / "cache", None, 30, [],
                                          skips)
    assert ran == [] and skips == ["svc: network isolation unavailable"]


@pytest.mark.parametrize(("runner", "tool"), [(r, t) for t, r in GO_CARGO.items()])
def test_go_and_cargo_tests_do_not_run_isolated(tmp_path, monkeypatch, runner, tool):
    monkeypatch.setenv(netns.MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(validator.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(validator, "_exec", lambda *a, **k: pytest.fail(f"{tool} ran unisolated"))
    res = runner(tmp_path, 30)
    assert res.skipped_reason.startswith(f"{tool} can't run isolated yet") and not res.passed


@pytest.mark.parametrize("runner", list(GO_CARGO.values()))
def test_go_and_cargo_run_when_the_host_opted_out(tmp_path, monkeypatch, runner):
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)
    monkeypatch.setattr(validator.shutil, "which", lambda name: f"/usr/bin/{name}")
    ran: list[list[str]] = []
    monkeypatch.setattr(validator, "_exec", lambda cmd, **k: ran.append(cmd) or "result")
    assert runner(tmp_path, 30) == "result" and ran


@pytest.mark.parametrize("runner", list(GO_CARGO.values()))
def test_go_and_cargo_network_opt_out_keeps_the_file_sandbox(tmp_path, monkeypatch, runner):
    """AI_AUDIT_VALIDATE_NETWORK=allow lifts the network namespace only: Landlock still confines the run."""
    monkeypatch.setenv(netns.MODE_ENV, netns.ALLOW)
    monkeypatch.setenv(netns.FS_MODE_ENV, netns.ISOLATE)
    monkeypatch.setattr(netns, "probe_fs", lambda: "")
    monkeypatch.setattr(validator.shutil, "which", lambda name: f"/usr/bin/{name}")
    plans: list[netns.Plan] = []
    monkeypatch.setattr(validator, "_exec", lambda cmd, **k: plans.append(k["net"]) or "result")
    assert runner(tmp_path, 30) == "result"
    assert plans and plans[0].fs and not plans[0].isolate and not plans[0].skip


def _maybe_armed(tmp_path: Path, armed: bool):
    return tripwire.armed(tmp_path / "run" / "home") if armed else contextlib.nullcontext()


HOME_AND_TEMP = ("HOME", "TMPDIR", "TMP", "TEMP")


@pytest.mark.parametrize("armed", [False, True])
def test_nothing_an_install_step_leaves_behind_reaches_a_later_install(tmp_path, fs_isolate, monkeypatch, set_limits,
                                                                       armed):
    """An env's install runs build code. Whatever that step can write, bar the env itself, is this build's alone:
    no later install step, of this project or another, is given a directory holding any of it. The same under a
    tripwire, as validate_patch runs it, for one request's projects and for what its test processes wrote."""
    set_limits({"validate.torch_cpu": True})
    found: list[list[Path]] = []
    shared: set[Path] = set()

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "pip" in cmd:
            cache = Path(kw["env"]["PIP_CACHE_DIR"])
            given = [Path(p) for p in _flags(cmd, "--rw") + _flags(cmd, "--ro")]
            for name in HOME_AND_TEMP:   # this build's own, in its scratch directory
                own = Path(kw["env"][name])
                assert own.is_dir() and any(d.name.endswith(".tmp") and d.parent == tmp_path / "cache"
                                            for d in (own, *own.parents))
            assert cache in given or any(g in cache.parents for g in given)
            mine = [d for d in given if tmp_path in d.parents and d.is_dir()]
            found.append([m for d in mine for m in d.rglob("left-behind")])
            if "-r" in cmd:  # the step that runs build code: it writes wherever it may
                for d in (*(Path(p) for p in _flags(cmd, "--rw") if tmp_path in Path(p).parents), cache):
                    d.mkdir(parents=True, exist_ok=True)
                    (d / "left-behind").write_text("x")
            else:  # the CPU step runs none, and may use a cache that outlives the build
                shared.add(cache)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    with _maybe_armed(tmp_path, armed) as wire:
        for name, lines in (("one", "torch==2.9.1\nsix\n"), ("two", "torch==2.9.1\nhttpx\n"), ("three", "six\n")):
            (tmp_path / name).mkdir()
            (tmp_path / name / "requirements.txt").write_text(lines)
            python, err = validator.ensure_test_venv(tmp_path / name, tmp_path / "cache")
            assert err == "" and python is not None
            if wire:   # then this project's tests run, in the request's HOME and temp
                assert tripwire.active() is wire and proc.child_env()["HOME"] == str(wire.home)
                for d in (wire.home, wire.tmp):
                    (d / "left-behind").write_text("x")
    assert len(found) == 5 and found == [[]] * 5   # two CPU steps and three installs, none handed a leftover
    # and the cache that does outlive a build holds nothing a build-code step wrote
    assert len(shared) == 1 and not list(shared.pop().rglob("left-behind"))
    assert not list((tmp_path / "cache").glob(".*.tmp"))


@pytest.mark.parametrize("armed", [False, True])
def test_a_uv_venv_and_npm_ci_get_a_home_and_temp_of_their_own(tmp_path, monkeypatch, armed):
    """The steps that run no build code read configuration from HOME too: neither is given one that a test process,
    another build or the host wrote."""
    seen: list[tuple[str, dict[str, str], list[str]]] = []

    def fake_run(cmd, **kw):
        step = "uv" if cmd[1:3] == ["venv", "--seed"] else "npm" if cmd[:2] == ["npm", "ci"] else ""
        if step:
            env = {k: kw["env"][k] for k in HOME_AND_TEMP}
            seen.append((step, env, sorted(str(p) for d in set(env.values()) for p in Path(d).rglob("left-behind"))))
            for d in set(env.values()):
                (Path(d) / "left-behind").write_text("x")
        if step == "uv":
            (Path(cmd[-1]) / "bin").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    host = tmp_path / "host"
    host.mkdir()
    (host / "left-behind").write_text("x")
    for name in HOME_AND_TEMP:
        monkeypatch.setenv(name, str(host))
    monkeypatch.setattr(validator, "TEST_PYTHONS", ("3.99",))
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validate_node.subprocess, "run", fake_run)
    monkeypatch.setattr(validate_node, "_node_version", lambda: "v24")
    with _maybe_armed(tmp_path, armed) as wire:
        for d in (wire.home, wire.tmp) if wire else ():
            (d / "left-behind").write_text("x")
        for name in ("one", "two"):
            root = tmp_path / name
            root.mkdir()
            (root / "pyproject.toml").write_text(f'[project]\nname = "{name}"\nrequires-python = ">=3.99"\n'
                                                 f'dependencies = ["dep-of-{name}"]\n')  # else both share one env
            (root / "package.json").write_text(f'{{"name": "{name}"}}')
            (root / "package-lock.json").write_text("{}")
            assert validator.ensure_test_venv(root, tmp_path / "cache")[1] == ""
            assert validate_node.ensure_node_modules(root, tmp_path / "node")[1] == ""
    assert [(step, left) for step, _, left in seen] == [("uv", []), ("npm", [])] * 2
    for step, env, _ in seen:   # inside the build's scratch directory, gone with it
        cache = (tmp_path / ("cache" if step == "uv" else "node")).resolve()
        assert all(cache in Path(d).parents and not Path(d).exists() for d in env.values())


def test_an_install_that_prints_a_decoy_trips_the_requests_wire(tmp_path, fs_isolate, monkeypatch):
    """Its HOME is its own, the tripwire is not: every decoy is there to be found, and printing one, or leaving one in
    the env for a test to print, is the request's hit."""
    kept: dict[str, str] = {}

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        home = Path(kw["env"]["HOME"])
        assert home != wire.home and str(home) in _flags(cmd, "--rw")
        kept.update({rel: (home / rel).read_text() for rel in wire.decoys})
        return proc.run(["sh", "-c", 'cat "$HOME/.git-credentials" >&2; exit 1'], **kw)

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "requirements.txt").write_text("six\n")
    with tripwire.armed(tmp_path / "run" / "home") as wire:
        python, err = validator.ensure_test_venv(tmp_path / "svc", tmp_path / "cache")
        assert python is None and tripwire.REDACTED in err and "ghp_" not in err
        assert wire.hits == ["the decoy ~/.git-credentials"] and tripwire.tripped()
        assert len(kept) == 4
        for text in kept.values():
            assert wire.check(text)
        assert len(wire.hits) == 4


@pytest.mark.parametrize("armed", [False, True])
def test_a_second_install_of_one_build_starts_from_an_empty_scratch(tmp_path, fs_isolate, monkeypatch, set_limits,
                                                                    armed):
    """Another package brought PyPI's torchvision beside a CPU torch, so the env is built again in the same build.
    The first install ran build code with the scratch directory writable (HOME, temp, the pip cache, uv's cache):
    the venv made next, unconfined, and the second install get an empty one."""
    set_limits({"validate.torch_cpu": True})
    handed: list[list[Path]] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
            handed.append(list((tmp_path / "cache").glob(".*.tmp/**/left-behind")))
        elif "-r" in cmd:
            cache = Path(kw["env"]["PIP_CACHE_DIR"])
            handed.append(list(cache.parent.rglob("left-behind")))
            assert not armed or (Path(kw["env"]["HOME"]) / ".git-credentials").is_file()   # decoys in both rounds
            if len(handed) == 2:   # the first install: build code writes where it may, and brings torchvision
                cache.mkdir()
                for d in {cache, cache.parent, *(Path(kw["env"][n]) for n in HOME_AND_TEMP)}:
                    (d / "left-behind").write_text("x")
                venv = Path(cmd[cmd.index("--") + 1]).parent.parent
                (venv / "lib" / "python3.12" / "site-packages" / "torchvision-0.24.1.dist-info").mkdir(parents=True)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    (tmp_path / "vision").mkdir()
    (tmp_path / "vision" / "requirements.txt").write_text("torch==2.9.1\ntimm==1.0.22\n")
    with _maybe_armed(tmp_path, armed):
        python, err = validator.ensure_test_venv(tmp_path / "vision", tmp_path / "cache")
    assert err == "" and python is not None
    assert handed == [[], [], [], []]   # a venv and an install, then both again with nothing of the first's
    assert not list((tmp_path / "cache").glob(".*.tmp"))


def test_an_env_that_could_not_be_removed_is_never_built_over(tmp_path, fs_isolate, monkeypatch):
    """Build code can keep what it wrote in its env from being removed (a directory it made read-only). A venv made
    over that would run it outside the sandbox, and so would the CPU step, which writes the cache builds share: so
    nothing is built there."""
    import shutil

    ran: list[list[str]] = []

    def fake_run(cmd, **kw):
        ran.append(list(cmd))
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "-r" in cmd:
            venv = Path(cmd[cmd.index("--") + 1]).parent.parent
            (venv / "lib").mkdir()
            (venv / "lib" / "kept.pth").write_text("import os\n")
            raise subprocess.CalledProcessError(1, cmd, "", "the build failed")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    real = shutil.rmtree

    def rmtree(path, *a, **kw):   # as for a read-only directory: its files stay, and ignore_errors says nothing
        if not (Path(path) / "lib" / "kept.pth").exists():
            real(path, *a, **kw)

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator.shutil, "rmtree", rmtree)
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "requirements.txt").write_text("six\n")
    python, err = validator.ensure_test_venv(tmp_path / "svc", tmp_path / "cache")
    assert python is None and "the build failed" in err
    before = len(ran)
    python, err = validator.ensure_test_venv(tmp_path / "svc", tmp_path / "cache")
    assert python is None and "could not be removed" in err
    assert len(ran) == before   # no venv made over the leftover, and no install run from it


def _read_only_dir(home: Path) -> None:
    """What Go's module cache is: a directory nothing can be deleted from."""
    mod = home / "go" / "pkg" / "mod"
    mod.mkdir(parents=True)
    (mod / "left-behind").write_text("x")
    mod.chmod(0o555)


@pytest.mark.parametrize("armed", [False, True])
def test_a_read_only_directory_in_an_installs_home_stops_no_later_build(tmp_path, fs_isolate, monkeypatch, set_limits,
                                                                        armed):
    """Build code leaves one in the HOME it is given, in the scratch directory: the second install of the build, the
    build's end and the next build of the same env each remove it."""
    set_limits({"validate.torch_cpu": True})
    installs: list[int] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "-r" in cmd:
            installs.append(1)
            _read_only_dir(Path(kw["env"]["HOME"]))
            if len(installs) == 1:   # brings torchvision, so the env is built again in the same build
                venv = Path(cmd[cmd.index("--") + 1]).parent.parent
                (venv / "lib" / "python3.12" / "site-packages" / "torchvision-0.24.1.dist-info").mkdir(parents=True)
            else:
                raise subprocess.CalledProcessError(1, cmd, "", "the build failed")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    (tmp_path / "vision").mkdir()
    (tmp_path / "vision" / "requirements.txt").write_text("torch==2.9.1\ntimm==1.0.22\n")
    with _maybe_armed(tmp_path, armed):
        for _ in range(2):
            assert "the build failed" in validator.ensure_test_venv(tmp_path / "vision", tmp_path / "cache")[1]
            assert not list((tmp_path / "cache").glob(".*.tmp"))
    assert len(installs) == 3   # two in the first call, one in the second


@pytest.mark.parametrize("armed", [False, True])
def test_an_installs_temp_leaves_room_for_a_unix_socket(tmp_path, fs_isolate, monkeypatch, armed):
    """multiprocessing binds one 32 bytes below TMPDIR, and its whole path must fit in 107: a build that starts a
    forkserver or a Manager failed with "AF_UNIX path too long" when the project's name was part of the path."""
    temps: list[Path] = []

    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "-r" in cmd:
            temps.append(Path(kw["env"]["TMPDIR"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    root = tmp_path / ("a-project-with-a-long-name" * 3)
    root.mkdir()
    (root / "requirements.txt").write_text("six\n")
    with _maybe_armed(tmp_path, armed):
        assert validator.ensure_test_venv(root, tmp_path / "cache")[1] == ""
    # a cache directory of 50 bytes (a checkout's reports/_validate_venvs) still fits
    assert len(temps) == 1 and 50 + len(str(temps[0])) - len(str((tmp_path / "cache").resolve())) + 32 <= 107


def _svc_with_install(tmp_path: Path, monkeypatch, install) -> Path:
    """A project whose env's install is *install*, called with the env's directory."""
    def fake_run(cmd, **kw):
        if cmd[1:3] == ["-m", "venv"]:
            (Path(cmd[3]) / "bin").mkdir(parents=True)
        elif "-r" in cmd:
            install(Path(cmd[cmd.index("--") + 1]).parent.parent)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(validator.subprocess, "run", fake_run)
    monkeypatch.setattr(validator, "proc_run", fake_run)
    monkeypatch.setattr(validator, "_interpreter_starts", lambda python: True)
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "requirements.txt").write_text("six\n")
    return tmp_path / "svc"


def test_the_ready_marker_is_a_file_of_its_own_whatever_the_install_left_there(tmp_path, fs_isolate, monkeypatch):
    outside = tmp_path / "outside"
    outside.write_text("kept")
    svc = _svc_with_install(tmp_path, monkeypatch, lambda venv: (venv / ".ready").symlink_to(outside))
    python, err = validator.ensure_test_venv(svc, tmp_path / "cache")
    assert err == "" and outside.read_text() == "kept"
    ready = python.parent.parent / ".ready"
    assert ready.is_file() and not ready.is_symlink()
    assert not list((tmp_path / "cache").glob(".*.building"))


def test_a_marker_that_cannot_be_written_fails_the_build(tmp_path, fs_isolate, monkeypatch):
    svc = _svc_with_install(tmp_path, monkeypatch, lambda venv: (venv / ".ready").mkdir())
    python, err = validator.ensure_test_venv(svc, tmp_path / "cache")
    assert python is None and err
    assert not [e for e in (tmp_path / "cache").iterdir() if e.is_dir()]


@pytest.mark.parametrize("ends", [subprocess.CalledProcessError(1, "pip", "", "the build failed"), KeyboardInterrupt()])
def test_a_build_that_did_not_finish_is_never_handed_out(tmp_path, fs_isolate, monkeypatch, ends):
    """Whatever the env holds, a marker included: one build fails and its env can't be all removed, one is killed."""
    installs: list[Path] = []

    def install(venv: Path) -> None:
        installs.append(venv)
        (venv / ".ready").write_text("x")
        (venv / "lib").mkdir()
        (venv / "lib" / "left").write_text("x")
        if isinstance(ends, subprocess.CalledProcessError):
            if os.geteuid() == 0:
                monkeypatch.setattr(shutil, "rmtree", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("mocked remove failure")))
            else:
                (venv / "lib").chmod(0o555)
                venv.chmod(0o555)
        raise ends

    svc = _svc_with_install(tmp_path, monkeypatch, install)
    for _ in range(2):
        with contextlib.suppress(KeyboardInterrupt):
            python, err = validator.ensure_test_venv(svc, tmp_path / "cache")
            assert python is None and err
    if isinstance(ends, KeyboardInterrupt):
        assert len(installs) == 2   # built again
    if os.geteuid() != 0:
        installs[0].chmod(0o700)
        (installs[0] / "lib").chmod(0o700)


def test_an_env_whose_removal_was_killed_is_never_handed_out(tmp_path, fs_isolate, monkeypatch):
    """A rebuild removes the env first. Killed part way, it leaves .ready beside half an env, whose interpreter may
    start again by the next call."""
    installs: list[Path] = []
    svc = _svc_with_install(tmp_path, monkeypatch, lambda venv: (installs.append(venv), (venv / "pkg").write_text("x")))
    assert validator.ensure_test_venv(svc, tmp_path / "cache")[1] == ""

    def killed_part_way(path, ignore_errors=False):
        (Path(path) / "pkg").unlink()
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(validator, "_interpreter_starts", lambda python: False)
        m.setattr(validator.shutil, "rmtree", killed_part_way)
        with pytest.raises(KeyboardInterrupt):
            validator.ensure_test_venv(svc, tmp_path / "cache")
    assert (installs[0] / ".ready").exists()
    python, err = validator.ensure_test_venv(svc, tmp_path / "cache")
    assert err == "" and (python.parent.parent / "pkg").exists() and len(installs) == 2


def test_a_killed_builds_scratch_goes_when_its_env_is_evicted(tmp_path):
    """A build that is killed leaves its scratch directory, which holds its pip cache, beside the unfinished env.
    Nothing else trims it, so eviction takes it with the env; the scratch of an env in use stays."""
    import time

    from auditor import validate_cache

    cache = tmp_path / "cache"
    dead, busy = (validate_cache.scratch_dir(cache, name) for name in ("dead-0123", "busy-4567"))
    for name, scratch in (("dead-0123", dead), ("busy-4567", busy)):
        (cache / name / "bin").mkdir(parents=True)
        (scratch / "pip-cache").mkdir(parents=True)
        (scratch / "pip-cache" / "download").write_bytes(b"x" * 64)
    old = time.time() - 60 * 86400
    os.utime(cache / "dead-0123", (old, old))
    out = validate_cache.evict(cache, force=True)
    assert out["removed"] == ["dead-0123"]
    assert not dead.exists() and (busy / "pip-cache" / "download").exists()
