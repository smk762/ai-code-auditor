"""The structure scan parses on its own, newer interpreter (AI_AUDIT_SCAN_PYTHON, auditor/structure.py)."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import structure
from auditor.validator import TEST_PYTHONS

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {"app/a.py": "from app import b\n", "app/b.py": "from app import a\n"}


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    for path, text in SOURCES.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    for args in (["init", "-q", "-b", "dev"], ["add", "."], ["commit", "-qm", "x"],
                 ["update-ref", "refs/remotes/origin/dev", "HEAD"]):
        subprocess.run([*git, *args], check=True)
    return repo


def test_every_scan_runs_on_the_named_interpreter(tmp_path: Path, monkeypatch) -> None:
    repo, log = _repo(tmp_path), tmp_path / "log"
    wrapper = tmp_path / "scan-python"
    wrapper.write_text(f'#!/bin/sh\necho used >> "{log}"\nexec "{sys.executable}" "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("AI_AUDIT_SCAN_PYTHON", str(wrapper))
    mirror, tree = structure.scan_mirror(repo), structure.scan_tree_isolated(repo)
    assert log.read_text().splitlines() == ["used", "used"]
    assert mirror["complete"] and tree["complete"] and mirror["cycles"] == tree["cycles"] != []


@pytest.mark.parametrize("python", ["/nonexistent/python", "/bin/false"])
def test_an_unusable_interpreter_is_an_error_never_a_fallback(tmp_path: Path, monkeypatch, python: str) -> None:
    monkeypatch.setenv("AI_AUDIT_SCAN_PYTHON", python)
    for scan in (structure.scan_mirror(_repo(tmp_path)), structure.scan_tree_isolated(tmp_path)):
        assert scan["error"] and scan["complete"] is False and "cycles" not in scan


def test_the_child_needs_no_installed_packages() -> None:
    p = subprocess.run([sys.executable, "-S", "-m", "auditor.structure", "-"], cwd=ROOT, input=json.dumps(SOURCES),
                       capture_output=True, text=True, timeout=60, env={"PATH": "/usr/bin"}, check=False)
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout) == json.loads(json.dumps(structure.scan_sources(SOURCES)))


def test_odd_paths_and_a_large_repo_survive_the_pipe() -> None:
    sources = {**SOURCES, "app/\udcff.py": "x = 1\n", "app/é.py": "y = 'é'\n",
               **{f"app/m{i}.py": "x = 1  # " + "p" * 4000 + "\n" for i in range(100)}}
    assert structure.scan_sources_isolated(sources) == json.loads(json.dumps(structure.scan_sources(sources)))


def test_the_image_parses_every_python_it_can_test() -> None:
    text = (ROOT / "Dockerfile").read_text()
    baked = re.search(r"^ARG SCAN_PYTHON_VERSION=(\S+)", text, re.M)[1]
    assert "ENV AI_AUDIT_SCAN_PYTHON=" in text
    def key(v: str) -> list[int]:
        return [int(x) for x in v.split(".")]
    assert key(baked) >= max(map(key, TEST_PYTHONS))


def _scan_python_step(text: str) -> str:
    """The Dockerfile's scan-python build step, as one instruction (continuations joined, comments dropped)."""
    instructions, buf = [], ""
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        buf += line.rstrip().rstrip("\\").strip() + " "
        if not line.rstrip().endswith("\\"):
            instructions.append(buf)
            buf = ""
    return next((i for i in instructions if i.startswith("RUN ") and "/opt/scan-python" in i), "")


def _pinned_tarball(text: str, step: str) -> bool:
    """True when the step fetches the interpreter, checks that tarball against a recorded sha256, and only then
    unpacks it: the hash may be written out or come from the ARG (the micromamba shape). The three are commands of one
    ``&&`` chain, in that order, so a failed check stops the build before anything is unpacked. Between the check and
    the unpack only ``mkdir -p`` may run: any other command could replace the tarball that was checked. The check
    directly follows the fetch, and apart from the check's own pipe the step has no ``&``, ``|``, backtick or ``$(``
    that could run a command outside the chain."""
    sha = re.search(r"^ARG SCAN_PYTHON_SHA256=([0-9a-f]{64})$", text, re.M)
    if not sha or ";" in step or "||" in step:
        return False
    commands = [c.strip() for c in step.removeprefix("RUN ").split("&&")]
    fetches = [(i, m[1]) for i, c in enumerate(commands)
               if (m := re.match(r"wget .*-O (\S+) .*python-build-standalone", c))]  # the final image has no curl
    if len(fetches) != 1:
        return False
    fetched, tarball = fetches[0]
    checks = [i for i, c in enumerate(commands) if c in {
        f'echo "{digest}  {tarball}" | sha256sum -c -' for digest in (sha[1], "${SCAN_PYTHON_SHA256}")}]
    unpacks = [i for i, c in enumerate(commands) if re.match(rf"tar -xz?f {re.escape(tarball)}( |$)", c)]
    read = [i for i, c in enumerate(commands) if c.startswith("tar ") and tarball in c.split()]  # by any flags
    if not (checks and unpacks and checks[0] == fetched + 1 < min(read)):
        return False
    if any(re.search(r"[&|`]|\$\(", c) for i, c in enumerate(commands) if i not in checks):
        return False
    return all(re.fullmatch(r"mkdir -p [\w./-]+", c) for c in commands[checks[0] + 1:unpacks[0]])


def test_the_scan_python_download_is_pinned_by_sha256() -> None:
    """pack-ai-code-auditor-80164a2881: `uv python install` fetched the interpreter by version name only, so whatever
    the download source served at build time became the image, alone among its downloads (micromamba, the PROJ
    grids are hashed). The interpreter is fetched, checked against the recorded sha256, then unpacked."""
    text = (ROOT / "Dockerfile").read_text()
    step = _scan_python_step(text)
    assert step, text
    assert "uv python install" not in step
    assert _pinned_tarball(text, step), step


def test_a_scan_python_download_without_its_hash_is_caught() -> None:
    """The check is what stands between a swapped interpreter and the image: drop the verification, it fails."""
    text = (ROOT / "Dockerfile").read_text()
    for loose in (
        text.replace(" && echo \"${SCAN_PYTHON_SHA256}  /tmp/scan-python.tar.gz\" | sha256sum -c -", ""),
        re.sub(r"^ARG SCAN_PYTHON_SHA256=.*\n", "", text, flags=re.M),
        re.sub(r"^ARG SCAN_PYTHON_SHA256=[0-9a-f]{64}$", "ARG SCAN_PYTHON_SHA256=", text, flags=re.M),
    ):
        assert not _pinned_tarball(loose, _scan_python_step(loose))


_CHECK = 'echo "${SCAN_PYTHON_SHA256}  /tmp/scan-python.tar.gz" | sha256sum -c -'
_UNPACK = "tar -xzf /tmp/scan-python.tar.gz -C /opt/scan-python --strip-components=1"


@pytest.mark.parametrize(("old", "new"), [
    (f"&& {_CHECK}", f"&& {_UNPACK} && {_CHECK}"),  # unpacked first, checked later
    (f"&& {_CHECK}", f"&& tar -xvzf /tmp/scan-python.tar.gz && {_CHECK}"),  # the same, by other flags
    (f"&& {_UNPACK}", "&& true"),  # nothing unpacks it
    (f"&& {_UNPACK}", "&& tar -tzf /tmp/scan-python.tar.gz"),  # only listed
    (f"&& {_UNPACK}", "&& tar -xzf /tmp/other.tar.gz /tmp/scan-python.tar.gz"),  # another archive is unpacked
    (f"&& {_CHECK}", f"&& {_CHECK} || true"),  # a failed check doesn't stop the step
    (f"&& {_CHECK}", f"; {_CHECK} ;"),
    (f"&& {_CHECK}", f"&& {_CHECK} && curl -o /tmp/scan-python.tar.gz https://example.invalid/x"),  # replaced
    (f"&& {_CHECK}", f"&& {_CHECK} && mkdir -p /opt | cp /etc/hostname /tmp/scan-python.tar.gz"),
    (f"&& {_CHECK}", '&& echo "${SCAN_PYTHON_SHA256}  /tmp/scan-python.tar.gz" && echo sha256sum -c -'),  # only printed
    (f"&& {_CHECK}", f"& {_UNPACK} && {_CHECK}"),  # backgrounded fetch: unpacked before the check
    (f"&& {_CHECK}", f"| {_UNPACK} && {_CHECK}"),  # piped into the unpack, ahead of the check
    ("RUN ", f"RUN true | {_UNPACK} && "),  # unpacked ahead of the fetch
    (f"&& {_CHECK}", f"&& true $({_UNPACK}) && {_CHECK}"),
    (f"&& {_CHECK}", f"&& true && {_CHECK}"),  # something between the fetch and its check
])
def test_a_scan_python_step_that_does_not_check_before_it_unpacks_is_caught(old: str, new: str) -> None:
    text = (ROOT / "Dockerfile").read_text()
    step = _scan_python_step(text)
    assert _pinned_tarball(text, step)
    loose = step.replace(old, new)
    assert loose != step and not _pinned_tarball(text, loose)
