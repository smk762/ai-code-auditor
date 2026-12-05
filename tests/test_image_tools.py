"""Tools baked into the image stay at the versions the rest of the repo expects."""
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_images_semgrep_is_the_rules_extras_pin() -> None:
    # The rules extra's pin matches argus-ci's catalogue; the image's must match it, or suite-rule hits
    # in the container would differ from the host's and from CI's.
    extra = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]["rules"]
    pin = next(s.split("==", 1)[1] for s in extra if s.startswith("semgrep=="))
    image = re.search(r"^ARG SEMGREP_VERSION=(\S+)$", (ROOT / "Dockerfile").read_text(), re.M)
    assert image and image.group(1) == pin


def test_semgrep_runs_with_an_unwritable_home(tmp_path: Path) -> None:
    # The container runs as a uid whose HOME is /; semgrep must not depend on writing there.
    import os
    import subprocess

    fake = tmp_path / "opt" / "semgrep"
    script = (ROOT / "docker" / "semgrep.sh").read_text().replace("/opt/semgrep/bin/semgrep", str(fake))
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
    # semgrep findings silently, until the watchdog's canary (#364) said "not installed" on its first timer run.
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
