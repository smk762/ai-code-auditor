"""Tools baked into the image stay at the versions the rest of the repo expects."""
import json
import posixpath
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE_BINARY = "/opt/semgrep/bin/semgrep"


def substitute_binary(script: str, fake: Path) -> str:
    # str.replace does nothing when the target is absent, so the test would run the real binary path or fail unclearly.
    assert IMAGE_BINARY in script, f"docker/semgrep.sh no longer names {IMAGE_BINARY}; update this test with it"
    return script.replace(IMAGE_BINARY, str(fake))


def _is_semgrep_requirement(requirement: str) -> bool:
    return re.match(r"semgrep\b", requirement, re.IGNORECASE) is not None


def test_semgrep_requirement_check_is_case_insensitive() -> None:
    assert _is_semgrep_requirement("Semgrep>=1.0")
    assert _is_semgrep_requirement("SemGrep")
    assert not _is_semgrep_requirement("some-package")


def test_the_scanners_semgrep_is_the_images_pin() -> None:
    # The image's pin matches argus-ci's suite-rules/catalogue.toml; the night scanners must run the same one, or
    # suite-rule hits in the container would differ from the host's and from CI's. semgrep stays out of the
    # project's dependencies: it pins old mcp/wcmatch/opentelemetry releases that would drag the lock down with it.
    image = re.search(r"^ARG SEMGREP_VERSION=(\S+)$", (ROOT / "Dockerfile").read_text(), re.M)
    scanners = re.search(r"semgrep (\d[\w.]*)", (ROOT / "scripts/security/run-scanners.sh").read_text())
    assert image and scanners and image.group(1) == scanners.group(1)
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    every = [*deps["dependencies"], *(r for rs in deps.get("optional-dependencies", {}).values() for r in rs)]
    assert not [r for r in every if _is_semgrep_requirement(r)]


def _copy_destination(workdir: str, src_raw: str, dest_raw: str) -> str:
    """The absolute path a `COPY src dest` writes to, normalised so `.`, `./` and `/dir/` forms all compare equal."""
    dest = dest_raw if dest_raw.startswith("/") else f"{workdir.rstrip('/')}/{dest_raw}"
    # A destination ending in '/' or naming '.' names a directory: the file lands inside it under the source's basename.
    if dest_raw.endswith("/") or posixpath.basename(dest.rstrip("/")) in (".", ".."):
        dest = f"{dest.rstrip('/')}/{posixpath.basename(src_raw)}"
    return posixpath.normpath(dest)


def _semgrep_install_and_pins() -> tuple[str, str]:
    """The image's semgrep install instruction, continuations joined, and the text of the locked file it reads."""
    text = (ROOT / "Dockerfile").read_text()
    joined, buf = [], ""
    workdir = "/app"
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        stripped_line = line.strip()
        if stripped_line.startswith("WORKDIR "):
            workdir = stripped_line.split(maxsplit=1)[1]
        buf += line.rstrip().rstrip("\\").strip() + " "
        if not line.rstrip().endswith("\\"):
            joined.append(buf.strip())
            buf = ""
    [install] = [i for i in joined if "uv pip install" in i and "semgrep" in i]
    req_match = re.search(r"-r (\S+)", install)
    assert req_match, f"No -r requirements path found in install instruction: {install}"
    req_raw = req_match[1]
    if req_raw.startswith("/"):
        req_path = req_raw
    else:
        req_path = f"{workdir.rstrip('/')}/{req_raw}"
    req_path = posixpath.normpath(req_path)

    # Find all COPY lines matching semgrep-requirements.txt
    # copy_matches = [m[1] for m in re.findall(r"^COPY\s+(.+?)\s+(\S+)\s*$", text, re.M) if "semgrep-requirements.txt" in m[0] or "semgrep-requirements.txt" in m[1]]
    # Let's inspect how COPY lines are structured or use re.finditer / findall more precisely
    # Or simply:
    copies = []
    copy_workdir = "/app"
    for line in text.splitlines():
        if line.lstrip().startswith("WORKDIR "):
            copy_workdir = line.strip().split(maxsplit=1)[1]
        elif line.lstrip().startswith("COPY "):
            parts = line.split()[1:]
            if len(parts) >= 2:
                src_part = parts[0]
                dest_part = parts[-1]
                if "semgrep-requirements.txt" in src_part or "semgrep-requirements.txt" in dest_part:
                    copies.append((src_part, dest_part, copy_workdir))

    matching_copies = []
    for src_raw, dest_raw, copy_workdir in copies:
        if _copy_destination(copy_workdir, src_raw, dest_raw) == req_path:
            matching_copies.append(src_raw)

    assert len(matching_copies) == 1, f"Expected exactly one COPY matching semgrep requirements path {req_path}, found {matching_copies} (copies: {copies})"
    src = matching_copies[0]
    return install, (ROOT / src).read_text()


def test_copy_destination_normalization_accepts_dot_and_relative_source_forms() -> None:
    """pack-ai-code-auditor-17c62bb159: `COPY .`, `COPY ./` and `-r ./file` are ordinary Dockerfile spellings; comparing
    them against the install's requirements path must not report a correct image as broken."""
    src = "docker/semgrep-requirements.txt"
    for dest in ("/tmp/semgrep-requirements.txt", "/tmp/", "/tmp/."):
        assert _copy_destination("/app", src, dest) == "/tmp/semgrep-requirements.txt", dest
    # './' and '.' resolve against the WORKDIR in force at that COPY, and keep the source's basename
    for dest in ("./", ".", "/app/"):
        assert _copy_destination("/app", "./" + src, dest) == "/app/semgrep-requirements.txt", dest
    assert _copy_destination("/tmp", src, ".") == "/tmp/semgrep-requirements.txt"
    assert _copy_destination("/app", src, "/tmp/other.txt") == "/tmp/other.txt"
    # the install's `-r ./semgrep-requirements.txt` resolves to the same path as the COPY's destination
    assert posixpath.normpath("/app/./semgrep-requirements.txt") == _copy_destination("/app", src, "/app/")


def test_semgrep_is_installed_by_hash_at_the_images_pin() -> None:
    """pack-ai-code-auditor-80164a2881: `uv pip install semgrep==<version>` pinned the scanner but resolved its whole
    dependency closure afresh at build time, alone among the image's downloads (test_lockfile noted the gap). It now
    installs a hashed set, and that set has to be the release the rest of the repo names."""
    install, pins = _semgrep_install_and_pins()
    assert "--require-hashes" in install, install
    assert not re.search(r"semgrep==", install), "the version belongs in the locked file, not on the command line"
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "COPY docker/semgrep-requirements.txt " in dockerfile, "the pinned file is not in the build context"
    version = re.search(r"^ARG SEMGREP_VERSION=(\S+)$", dockerfile, re.M)[1]
    pinned = re.search(r"^semgrep==(\S+?)(?: \\)?$", pins, re.M)
    assert pinned and pinned[1] == version, (pinned, version)
    assert re.search(r"^\s+--hash=sha256:[0-9a-f]{64}", pins, re.M), "no hashes: --require-hashes would nail nothing"


def test_the_binary_swap_refuses_a_script_that_no_longer_names_the_image_binary(tmp_path: Path) -> None:
    # A refactor of docker/semgrep.sh (a variable, another path) must fail here, not swap nothing and run the real binary.
    script = '#!/bin/sh\nexec "$SEMGREP_BIN" "$@"\n'
    with pytest.raises(AssertionError):
        substitute_binary(script, tmp_path / "opt" / "semgrep")


def test_semgrep_runs_with_an_unwritable_home(tmp_path: Path) -> None:
    # The container runs as a uid whose HOME is /; semgrep must not depend on writing there.
    import os
    import subprocess

    fake = tmp_path / "opt" / "semgrep"
    script = substitute_binary((ROOT / "docker" / "semgrep.sh").read_text(), fake)
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/sh\necho "HOME=$HOME METRICS=$SEMGREP_SEND_METRICS"\n')
    fake.chmod(0o755)
    wrapper = tmp_path / "semgrep"
    wrapper.write_text(script)
    wrapper.chmod(0o755)
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    out = subprocess.run([str(wrapper)], env={"PATH": os.environ["PATH"], "HOME": str(locked), "TMPDIR": str(tmp_path)},
                         capture_output=True, text=True, check=True).stdout
    assert f"HOME={tmp_path}/semgrep-home-{os.getuid()}" in out and "METRICS=off" in out
    out = subprocess.run([str(wrapper)], env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
                         capture_output=True, text=True, check=True).stdout
    assert f"HOME={tmp_path} " in out  # a writable HOME is left alone


def test_semgrep_never_runs_auto_config_with_metrics_off(monkeypatch) -> None:
    # The image's semgrep runs with metrics off (docker/semgrep.sh), and semgrep refuses --config=auto
    # without metrics, so auto failed every scan for a week (2026-11-28 to 2026-12-05) unnoticed.
    from auditor import static_tools

    seen: list[list[str]] = []
    monkeypatch.setattr(static_tools.shutil, "which", lambda _: "/usr/bin/semgrep")
    monkeypatch.setattr(static_tools, "_run_tool", lambda cmd: seen.append(cmd))
    for value in ("", "auto", " auto "):
        monkeypatch.setenv("AI_AUDIT_SEMGREP_CONFIG", value)
        static_tools._run_semgrep("r", ["."])
    monkeypatch.setenv("AI_AUDIT_SEMGREP_CONFIG", "p/python")
    static_tools._run_semgrep("r", ["."])
    assert [c[1] for c in seen] == ["--config=p/default"] * 3 + ["--config=p/python"]
    assert "SEMGREP_SEND_METRICS=off" in (ROOT / "docker" / "semgrep.sh").read_text()


def test_scanners_are_found_beside_the_interpreter_when_the_unit_path_lacks_the_venv(tmp_path: Path, monkeypatch) -> None:
    # systemd user units get a PATH without .venv/bin: the nightly repo-run --batch found no semgrep and returned no
    # semgrep findings silently, before the watchdog's canary (#364) reported "not installed" on its first timer run.
    from auditor import static_tools

    fake = tmp_path / "semgrep"
    fake.write_text("#!/bin/sh\necho '{\"results\": [], \"errors\": []}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(static_tools.sys, "executable", str(tmp_path / "python"))
    assert static_tools.tool_path("semgrep") == str(fake)
    assert static_tools.tool_path("bandit") is None  # not beside it either: still reported missing
    seen: list[list[str]] = []
    monkeypatch.setattr(static_tools, "_run_tool", lambda cmd: seen.append(cmd))
    static_tools._run_semgrep("r", ["."])
    assert seen[0][0] == str(fake)


def test_bandit_is_installed_with_the_package_and_runs_the_curated_rules(monkeypatch) -> None:
    # bandit was called on every scan but never installed (host or image), so it found nothing for months until the
    # watchdog's canary (#364) said so. Bandit's defaults would flood the packs (about 6,400 hits in this repo alone).
    from importlib.metadata import version

    from auditor import static_tools

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert any(d.startswith("bandit") for d in pyproject["project"]["dependencies"])  # the image's pip install .
    assert version("bandit")
    assert static_tools.tool_path("bandit")

    seen: list[list[str]] = []
    payload = {"results": [
        {"test_id": "B608", "filename": "/r/app/db.py", "line_number": 3, "issue_severity": "MEDIUM"},
        {"test_id": "B105", "filename": "/r/tests/test_db.py", "line_number": 1, "issue_severity": "LOW"},
        {"test_id": "B105", "filename": "/r/app/conftest.py", "line_number": 1, "issue_severity": "LOW"},
    ]}

    class Done:
        returncode, stdout, stderr = 1, json.dumps(payload), ""

    monkeypatch.setattr(static_tools, "_run_tool", lambda cmd: seen.append(cmd) or Done())
    monkeypatch.delenv("AI_AUDIT_BANDIT_TESTS", raising=False)
    found = static_tools._run_bandit("r", ["-r", "/r"])
    assert seen[0][seen[0].index("-t") + 1] == static_tools.DEFAULT_BANDIT_TESTS
    assert not {"B603", "B110", "B112", "B608", "B107", "B105"} & set(static_tools.DEFAULT_BANDIT_TESTS.split(","))
    assert [f.file_path for f in found] == ["/r/app/db.py"]  # test files are the test's data
    monkeypatch.setenv("AI_AUDIT_BANDIT_TESTS", " B602, B608 ")
    static_tools._run_bandit("r", ["-r", "/r"])
    assert seen[1][seen[1].index("-t") + 1] == "B602,B608"


def test_the_real_bandit_reports_a_password_argument_and_not_a_name_that_holds_no_secret(
        tmp_path, monkeypatch, local_semgrep_rules) -> None:
    # B105 is left out (#653): 0 of 44 packs was a hard-coded password. Its hits were the names of env vars, headers
    # and files, messages and regexes. B106 still reports the real shape, a literal password passed to a call.
    from auditor import static_tools

    monkeypatch.delenv("AI_AUDIT_BANDIT_TESTS", raising=False)
    src = tmp_path / "app" / "client.py"
    src.parent.mkdir()
    src.write_text(
        'TOKEN_ENV = "EXAMPLE_API_TOKEN"\n'
        'ADMIN_TOKEN_HEADER = "X-Example-Admin-Token"\n'
        'NO_TOKEN = "EXAMPLE_API_TOKEN is not set, so every request is refused"\n'
        "\n\n"
        "def connect(db):\n"
        '    return db.login(user="admin", password="correct horse battery staple")\n', encoding="utf-8")

    def bandit_hits() -> list[tuple[str, int | None]]:
        found = static_tools.run_static_checks_on_files("demo", [str(src)])
        return sorted((f.id.split(":")[1], f.line) for f in found if f.source == "bandit")

    assert bandit_hits() == [("B106", 7)]
    assert "B105" in static_tools.bandit_left_out()
    # the noisy shape is what B105 flags: turned back on, the three names come back
    monkeypatch.setenv("AI_AUDIT_BANDIT_TESTS", "B105,B106")
    assert bandit_hits() == [("B105", 1), ("B105", 2), ("B105", 3), ("B106", 7)]


def test_a_torch_load_that_can_run_code_is_reported_and_a_safe_one_is_not(tmp_path, monkeypatch) -> None:
    # semgrep's rule for this is in config/semgrep_exclude.yaml because it flags the safe call too, so bandit's must run.
    from auditor import static_tools
    from auditor.finding_class import classify

    monkeypatch.delenv("AI_AUDIT_BANDIT_TESTS", raising=False)
    monkeypatch.setattr(static_tools, "_run_semgrep", lambda *a, **k: [])
    src = tmp_path / "weights.py"
    src.write_text("import torch\n\n\ndef load(p):\n    safe = torch.load(p, weights_only=True)\n"
                   "    return safe, torch.load(p)\n", encoding="utf-8")
    [f] = [f for f in static_tools.run_static_checks_on_files("demo", [str(src)]) if f.source == "bandit"]
    assert (f.id.split(":")[1], f.line) == ("B614", 6)
    assert classify(f.title, source="bandit", rule_id="B614").cls == "injection"


def test_the_real_bandit_flags_the_watchdog_canary(local_semgrep_rules) -> None:
    from auditor import watchdog

    [c] = [c for c in watchdog.check_canary() if c.name == "canary:bandit"]
    assert c.status == "ok", c.detail


def test_the_semgrep_lock_holds_its_whole_closure() -> None:
    """A lock of semgrep alone passed every check that reads the Dockerfile and could not be installed: with
    --require-hashes, uv refuses the first dependency that isn't written out. Each package semgrep needs at once is in
    the file, and every package in it has a hash."""
    _, pins = _semgrep_install_and_pins()
    body = "\n".join(line for line in pins.splitlines() if not line.startswith("#"))
    blocks = re.split(r"\n(?=[A-Za-z0-9])", body.strip())
    unhashed = [b.split()[0] for b in blocks if not re.search(r"--hash=sha256:[0-9a-f]{64}\b", b)]
    assert not unhashed, unhashed
    names = {b.split("==")[0].lower().replace("_", "-") for b in blocks}
    assert {"semgrep", "mcp", "click", "requests", "rich", "jsonschema", "opentelemetry-sdk"} <= names, names
