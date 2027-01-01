"""Reproducible installs (#527): CI and the image install from ``uv.lock`` (``scripts/install_locked.sh``), so
what runs moves only when a PR moves the lock. These keep the lock in step with ``pyproject.toml`` and every
install path on it, without the network."""
from __future__ import annotations

import copy
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from auditor import yamlio

ROOT = Path(__file__).resolve().parents[1]
LOCK = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


Dep = tuple[str, str, str, str]  # name, extras asked of it, specifier, and the installs it applies to
_PLATFORMS = ("linux", "darwin", "win32")
_PYTHONS = ("3.11", "3.12", "3.13", "3.14")


def _applies(marker: Marker | None, extras: list[str]) -> str:
    """Which installs *marker* lets a dependency into, as text: `extra@platform-python`, the extra empty for a plain
    install. Read by evaluating it, since `uv lock` respells markers (python_version as python_full_version)."""
    if marker is None:
        return "every install"
    return " ".join(f"{e}@{plat}-{py}" for e in ("", *sorted(extras)) for plat in _PLATFORMS for py in _PYTHONS
                    if marker.evaluate({"extra": e, "sys_platform": plat, "python_version": py,
                                        "python_full_version": f"{py}.0"}))


def _declared(pyproject: dict = PYPROJECT) -> set[Dep]:
    """Every dependency *pyproject* declares, those of its extras included."""
    out = set()
    optional = pyproject["project"].get("optional-dependencies", {})
    for extra, deps in [("", pyproject["project"]["dependencies"]), *optional.items()]:
        for raw in deps:
            r = Requirement(raw)
            parts = [f"({r.marker})"] * (r.marker is not None) + [f"extra == '{extra}'"] * bool(extra)
            out.add((canonicalize_name(r.name), ",".join(sorted(r.extras)), str(r.specifier),
                     _applies(Marker(" and ".join(parts)) if parts else None, list(optional))))
    return out


def _locked_for_project(lock: dict = LOCK, pyproject: dict = PYPROJECT) -> set[Dep]:
    meta = next(p for p in lock["package"] if p["name"] == pyproject["project"]["name"])["metadata"]
    extras = list(pyproject["project"].get("optional-dependencies", {}))
    return {(canonicalize_name(d["name"]), ",".join(sorted(d.get("extras", []))),
             str(Requirement(f"x{d.get('specifier', '')}").specifier),
             _applies(Marker(d["marker"]) if d.get("marker") else None, extras)) for d in meta["requires-dist"]}


def test_the_lock_was_made_from_this_pyproject() -> None:
    """A dependency added, dropped, re-ranged or moved to another extra in pyproject.toml without `uv lock` would
    install the old set."""
    declared, locked = _declared(), _locked_for_project()
    assert declared == locked, (f"run `uv lock`: in pyproject only {sorted(declared - locked)}, "
                                f"in uv.lock only {sorted(locked - declared)}")


@pytest.mark.parametrize(("dependencies", "dev"), [
    (["pkg>=1; python_version < '3.12'"], ["tool==2"]),  # as locked
    (["pkg>=1; python_version < '3.12'", "tool==2"], []),  # moved out of its extra
    (["pkg>=1"], ["tool==2"]),  # its marker dropped
    (["pkg>=1; sys_platform == 'win32'"], ["tool==2"]),  # another marker
], ids=["as_locked", "moved_extra", "marker_dropped", "marker_changed"])
def test_where_a_dependency_applies_is_compared_too(dependencies: list[str], dev: list[str], request) -> None:
    """pack-ai-code-auditor-7a293422b3: same name and range, but other installs get it. The lock is as uv writes it."""
    project = {"project": {"name": "p", "dependencies": dependencies, "optional-dependencies": {"dev": dev}}}
    lock = {"package": [{"name": "p", "metadata": {"requires-dist": [
        {"name": "pkg", "marker": "python_full_version < '3.12'", "specifier": ">=1"},
        {"name": "tool", "marker": "extra == 'dev'", "specifier": "==2"}]}}]}
    same = _declared(project) == _locked_for_project(lock, project)
    assert same is (request.node.callspec.id == "as_locked")


def test_every_locked_version_satisfies_pyproject() -> None:
    assert not _outside_pyproject(LOCK["package"], _declared())


def _outside_pyproject(packages: list[dict], declared: set[Dep]) -> list[str]:
    """Each locked version of a declared package outside its specifier: every entry, since a lock forked by
    markers holds one name at more than one version."""
    versions: dict[str, list[Version]] = {}
    for p in packages:
        if "version" in p:
            versions.setdefault(canonicalize_name(p["name"]), []).append(Version(p["version"]))
    return [f"{name} {v} outside {spec}" for name, _extras, spec, _where in sorted(declared)
            for v in versions.get(name, []) if not Requirement(f"x{spec}").specifier.contains(v, prereleases=True)]


def test_every_locked_entry_of_a_name_is_checked_not_only_the_last() -> None:
    """pack-ai-code-auditor-049d70cac8: a second, out-of-range entry of a name is caught whichever comes last."""
    declared = {("requests", "", ">=2.30", "every install")}
    for packages in ([{"name": "requests", "version": "2.10.0"}, {"name": "requests", "version": "2.32.0"}],
                     [{"name": "Requests", "version": "2.32.0"}, {"name": "requests", "version": "2.10.0"}]):
        assert _outside_pyproject(packages, declared) == ["requests 2.10.0 outside >=2.30"]


def test_ruff_is_one_version_everywhere() -> None:
    """The lint workflow, the dev extra and the image's validate_patch lint read the same rules."""
    lint = re.findall(r'"ruff==([\d.]+)"', (ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    extras = PYPROJECT["project"]["optional-dependencies"]
    pins = {k: [str(Requirement(r).specifier) for r in extras[k] if canonicalize_name(Requirement(r).name) == "ruff"]
            for k in ("dev", "image")}
    assert len(set(lint)) == 1, lint
    assert pins == {k: [f"=={lint[0]}"] for k in ("dev", "image")}, (lint, pins)


@pytest.mark.parametrize("extra", ["dev", "image"])
def test_an_extra_without_its_ruff_pin_is_caught(monkeypatch, extra: str) -> None:
    """pack-ai-code-auditor-079f1e419c: the other extra's pin doesn't stand in for the missing one."""
    project = copy.deepcopy(PYPROJECT)
    extras = project["project"]["optional-dependencies"]
    extras[extra] = [r for r in extras[extra] if canonicalize_name(Requirement(r).name) != "ruff"]
    monkeypatch.setitem(globals(), "PYPROJECT", project)
    with pytest.raises(AssertionError):
        test_ruff_is_one_version_everywhere()


# Allowed: the locked install itself, the installer's pinned uv, pip's own upgrade, and semgrep in its own venv at
# the Dockerfile's pin, which now installs a hashed set of its own (docker/semgrep-requirements.txt, test_image_tools).
_UNLOCKED = re.compile(r"pip install\b(?![^\n;&|]*(--require-hashes|--no-deps|uv==|--upgrade pip|semgrep==))")


def test_unlocked_install_exemption_does_not_cross_shell_commands(tmp_path: Path) -> None:
    """An exemption for one chained command must not hide an unlocked install before it."""
    workflow = tmp_path / "workflow.yml"
    workflow.write_text("run: pip install requests && pip install --no-deps foo\n", encoding="utf-8")

    assert _unlocked_installs([workflow], tmp_path) == [
        "workflow.yml:1: run: pip install requests && pip install --no-deps foo"
    ]


def _ci_install_files(root: Path) -> list[Path]:
    """The image and every workflow. Actions runs ``.yaml`` as well as ``.yml``; one glob would miss the other."""
    wf = root / ".github" / "workflows"
    return [root / "Dockerfile", *sorted([*wf.glob("*.yml"), *wf.glob("*.yaml")])]


def _unlocked_installs(files: list[Path], root: Path) -> list[str]:
    return [f"{f.relative_to(root)}:{n}: {line.strip()}" for f in files
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
            if _UNLOCKED.search(line) and not line.lstrip().startswith("#")]


def test_ci_and_the_image_install_only_from_the_lock() -> None:
    """A bare `pip install -e .[dev]` resolves afresh: whatever was released last night runs."""
    bad = _unlocked_installs(_ci_install_files(ROOT), ROOT)
    assert not bad, "install through scripts/install_locked.sh:\n" + "\n".join(bad)
    runs = [i for i in _final_stage((ROOT / "Dockerfile").read_text(encoding="utf-8")) if i.startswith("RUN ")]
    locked = [i for i in runs if "install_locked.sh" in i]
    project = [i for i in runs if re.search(r"pip install.* \.( |$)", i)]
    assert locked == ["RUN scripts/install_locked.sh --deps-only image"]
    assert len(project) == 1 and "--no-deps -e . " in project[0], project
    assert runs.index(locked[0]) < runs.index(project[0])


def _final_stage(dockerfile: str) -> list[str]:
    """The last stage's instructions, each on one line: comments dropped, continuations joined."""
    text = "\n".join(line for line in dockerfile.splitlines() if not line.lstrip().startswith("#"))
    lines = [" ".join(i.split()) for i in re.sub(r"\\\n", " ", text).splitlines() if i.strip()]
    froms = [n for n, i in enumerate(lines) if i.upper().startswith("FROM ")]  # Docker reads keywords in any case
    assert froms, "the Dockerfile has no FROM line"
    return lines[froms[-1] + 1:]


def test_the_last_stage_is_found_whatever_the_case_of_its_from() -> None:
    assert _final_stage("from python:3.13 AS build\nRUN a\nfrom debian:trixie\nRUN b\n") == ["RUN b"]
    assert _final_stage("FROM a\nRUN x\nFrom b AS last\nRUN y\n") == ["RUN y"]


# What the installs read, and the semgrep wrapper their smoke test runs. Anything else copied above them makes its
# own changes reinstall every dependency.
_COPIED_BEFORE_INSTALLS = {"pyproject.toml", "uv.lock", "scripts/install_locked.sh", "docker/semgrep.sh",
                           "docker/semgrep-requirements.txt"}  # semgrep's hashed pin (pack-ai-code-auditor-80164a2881)
_INSTALLS = ("scripts/install_locked.sh --deps-only", "semgrep-requirements.txt", "/opt/scan-python")


def _copied_before_installs(dockerfile: str) -> set[str]:
    """Paths of this repo the final stage copies above its last install step."""
    stage = _final_stage(dockerfile)
    steps = [[n for n, i in enumerate(stage) if i.startswith("RUN ") and step in i] for step in _INSTALLS]
    assert all(len(s) == 1 for s in steps), dict(zip(_INSTALLS, steps, strict=True))
    copies = [i.split()[1:-1] for i in stage[:max(s[0] for s in steps)] if i.startswith(("COPY ", "ADD "))]
    return {src for args in copies if not any(a.startswith("--from=") for a in args)
            for src in args if not src.startswith("--")}


def test_a_code_change_does_not_reinstall_the_images_dependencies() -> None:
    """The code was copied first, so every deploy reinstalled the dependencies, semgrep and scan-python, and kept its
    own copy of them on disk."""
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert _copied_before_installs(text) == _COPIED_BEFORE_INSTALLS
    for step in ("RUN scripts/install_locked.sh", "RUN uv venv", "RUN wget"):
        moved = text.replace(step, f"COPY auditor /app/auditor\n{step}")
        assert _copied_before_installs(moved) == _COPIED_BEFORE_INSTALLS | {"auditor"}, step


def test_the_images_semgrep_is_installed_with_its_bytecode() -> None:
    """uv compiles none by default and the runtime uid can't write it: every semgrep start compiled its modules again."""
    stage = _final_stage((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    [install] = [c for i in stage if i.startswith("RUN ") for c in i.split(" && ")
                 if "uv pip install" in c and "semgrep-requirements" in c]
    assert "uv pip install " in install and "--compile-bytecode" in install.split(), install


def test_ci_installs_the_images_semgrep_pins() -> None:
    """Nothing else in CI reads the set: two bumps semgrep's metadata forbids merged green and broke the image build."""
    job = yamlio.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))["jobs"]["semgrep-pins"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    [install] = [line for line in script.splitlines() if "docker/semgrep-requirements.txt" in line]
    assert "uv pip install --require-hashes " in install, install
    assert "--no-deps" not in install and "--dry-run" not in install, install  # each skips part of what the build checks
    # The image's own uv and Python: either one apart from the build's could resolve what the build refuses.
    pins = _uv_pins(script)
    assert pins and set(pins) == set(_uv_pins((ROOT / "scripts/install_locked.sh").read_text(encoding="utf-8")))
    [python] = [s["with"]["python-version"] for s in job["steps"] if "actions/setup-python@" in s.get("uses", "")]
    image = re.search(r"^ARG PYTHON_VERSION=(\S+)$", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    assert image and python == image[1], (python, image)


@pytest.mark.parametrize(("flag", "installs_project"), [("--deps-only", False), ("--editable", True)])
def test_the_installer_skips_the_project_only_when_asked(tmp_path: Path, flag: str, installs_project: bool) -> None:
    """Both modes install the locked set by hash; the image's dependency step has no code to install yet."""
    log = tmp_path / "log"
    for tool in ("python", "uv"):
        stub = tmp_path / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n', encoding="utf-8")
        stub.chmod(0o755)
    subprocess.run(["sh", str(ROOT / "scripts/install_locked.sh"), flag, "image"], check=True, cwd=tmp_path,
                   env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path)})
    calls = log.read_text(encoding="utf-8").splitlines()
    assert [c for c in calls if c.startswith("uv export --frozen ") and " --extra image " in c], calls
    assert len([c for c in calls if c.startswith("uv pip install") and "--require-hashes -r " in c]) == 1, calls
    assert [c.endswith(" -e .") for c in calls if "--no-deps" in c] == [True] * installs_project, calls


def test_the_installer_checks_uv_itself_by_hash(tmp_path: Path) -> None:
    """uv checks every other hash: fetched by version alone, it was the one thing nothing checked."""
    log = tmp_path / "log"
    for tool, more in (("python", 'for last; do :; done; [ -f "$last" ] && cat "$last" >> "' + str(log) + '"; true'),
                       ("uv", "true")):
        stub = tmp_path / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n{more}\n', encoding="utf-8")
        stub.chmod(0o755)
    subprocess.run(["sh", str(ROOT / "scripts/install_locked.sh"), "--deps-only"], check=True, cwd=tmp_path,
                   env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path)})
    said = log.read_text(encoding="utf-8")
    first = said.splitlines()[0]
    assert first.startswith("python -m pip install ") and "--require-hashes -r " in first, first
    assert re.search(r"^uv==\S+ \\\n(?:\s+--hash=sha256:[0-9a-f]{64}(?: \\)?\n)+", said, re.MULTILINE), said


@pytest.mark.parametrize("flags", [["--editable", "--deps-only"], ["--deps-only", "--editable"]])
def test_the_installer_reads_flags_in_any_order(tmp_path: Path, flags: list[str]) -> None:
    """Flag order must not change behaviour: ``--editable --deps-only`` once left ``--deps-only`` as an extra name."""
    log = tmp_path / "log"
    for tool in ("python", "uv"):
        stub = tmp_path / tool
        stub.write_text(f'#!/bin/sh\necho "{tool} $*" >> "{log}"\n', encoding="utf-8")
        stub.chmod(0o755)
    subprocess.run(["sh", str(ROOT / "scripts/install_locked.sh"), *flags, "image"], check=True, cwd=tmp_path,
                   env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "TMPDIR": str(tmp_path)})
    calls = log.read_text(encoding="utf-8").splitlines()
    exports = [c for c in calls if c.startswith("uv export --frozen ")]
    assert len(exports) == 1 and " --extra image " in exports[0] and "--deps-only" not in exports[0], calls
    assert not [c for c in calls if "--no-deps" in c], calls


def test_the_lock_check_sees_yaml_workflows(tmp_path: Path) -> None:
    """A workflow added as ``.yaml`` is still a workflow: an unlocked install there must not pass unseen."""
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (tmp_path / "Dockerfile").write_text("RUN scripts/install_locked.sh --deps-only image\n", encoding="utf-8")
    (wf / "ok.yml").write_text("run: scripts/install_locked.sh\n", encoding="utf-8")
    (wf / "loose.yaml").write_text("run: pip install -e .[dev]\n", encoding="utf-8")
    (wf / "notes.txt").write_text("pip install -e .[dev]\n", encoding="utf-8")
    bad = _unlocked_installs(_ci_install_files(tmp_path), tmp_path)
    assert any(line.startswith(".github/workflows/loose.yaml:") for line in bad), bad
    assert not any("ok.yml" in line or line.startswith("Dockerfile:") or "notes.txt" in line for line in bad), bad


_UV_PIN = re.compile(r'''uv==([^\s\\\\;,#"']+)''')


def _uv_pins(text: str) -> list[str]:
    return [pin.rstrip(".") for pin in _UV_PIN.findall(text)]


def test_every_install_of_uv_pins_the_same_one() -> None:
    """pack-ai-code-auditor-7f9ee333fa: this compared the script with the Dockerfile, which has had no pin of its own
    since the image installs through the script, so it compared nothing."""
    files = ["scripts/install_locked.sh", "Dockerfile",
             *sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / ".github/workflows").glob("*.y*ml"))]
    pins = {f: found for f in files if (found := _uv_pins((ROOT / f).read_text(encoding="utf-8")))}
    assert {"scripts/install_locked.sh", ".github/workflows/lint.yml"} <= set(pins), pins
    assert len({pin for found in pins.values() for pin in found}) == 1, pins


def test_uv_pin_check_does_not_truncate_pep_440_suffixes() -> None:
    assert _uv_pins("pip install uv==0.4.1rc1") != _uv_pins("pip install uv==0.4.1")
    assert _uv_pins("see uv==0.4.1.") == ["0.4.1"]


def test_ci_runs_the_suite_in_parallel_workers() -> None:
    """Workers split the suite between processes, so a test that leans on another's leftovers, on run order or
    on a shared path fails here instead of hiding behind a lucky order."""
    workflow = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    assert re.search(r"^\s*run: pytest\b.*\s-n auto\b", workflow, re.M), "tests.yml must run `pytest -n auto`"
    dev = PYPROJECT["project"]["optional-dependencies"]["dev"]
    assert any(canonicalize_name(Requirement(r).name) == "pytest-xdist" for r in dev)


def test_the_image_imports_auditor_from_app_whatever_the_cwd() -> None:
    """A copy in site-packages has no config/ beside it: limits read there fall back to the code defaults, so the
    `ai-audit` console script (`docker exec audit-api ai-audit ...`) ran on other limits than the API. The image
    installs editable, and its build imports from / and fails unless limits and cli resolve to /app."""
    stage = _final_stage((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    [at] = [n for n, i in enumerate(stage) if i.startswith("RUN ") and "--no-deps -e . " in i]
    run = stage[at]
    assert "cd / &&" in run and "m.SHARED.is_file()" in run and "'/app/cli.py'" in run
    assert not [i for i in stage[at:] if i.startswith(("COPY ", "ADD "))], "checked before all the code was there"
