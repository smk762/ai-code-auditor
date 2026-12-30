"""Tests for opt-in governance crew systemd units and installer flag (#2328)."""
from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNITS_DIR = ROOT / "contrib" / "systemd" / "user"
INSTALLER = ROOT / "scripts" / "install_overnight_timers.sh"
README = UNITS_DIR / "README.md"

GOVERNANCE_UNITS: dict[str, tuple[str, str]] = {
    "ai-audit-eval-bot": ("ai-audit eval-bot --json", "*-*-* 09:00:00"),
    "ai-audit-chancellor": ("ai-audit chancellor digest --limit 25 --json", "*-*-* 09:30:00"),
    "ai-audit-dependency-sweeper": (
        "python -m auditor.governance_surfaces dependency-sweep --json",
        "*-*-* *:10:00",
    ),
}


@pytest.mark.parametrize(("unit", "spec"), sorted(GOVERNANCE_UNITS.items()))
def test_governance_systemd_unit_conventions_and_zero_cost_exec(unit: str, spec: tuple[str, str]) -> None:
    expected_cmd, expected_cal = spec
    service_path = UNITS_DIR / f"{unit}.service"
    timer_path = UNITS_DIR / f"{unit}.timer"
    assert service_path.is_file(), service_path
    assert timer_path.is_file(), timer_path

    svc = service_path.read_text(encoding="utf-8")
    assert "Type=oneshot" in svc
    assert "Nice=10" in svc
    assert "WorkingDirectory=%h/ai-code-auditor" in svc
    assert "EnvironmentFile=-%h/ai-code-auditor/.env" in svc
    assert "TimeoutStartSec=" in svc
    exec_lines = [line for line in svc.splitlines() if line.startswith("ExecStart=")]
    assert len(exec_lines) == 1
    assert "%h/ai-code-auditor/.venv/bin/" in exec_lines[0]
    assert expected_cmd in exec_lines[0]
    # Scheduled governance timers stay strictly deterministic ($0): never pass paid LLM flags.
    assert "--llm" not in exec_lines[0]
    assert "--use-llm" not in exec_lines[0]

    tmr = timer_path.read_text(encoding="utf-8")
    assert f"OnCalendar={expected_cal}" in tmr
    assert "WantedBy=timers.target" in tmr
    assert "--governance-crew" in tmr


def test_governance_crew_units_documented_in_systemd_readme() -> None:
    text = README.read_text(encoding="utf-8")
    assert "--governance-crew" in text
    for unit in GOVERNANCE_UNITS:
        assert f"{unit}.timer" in text


def test_install_overnight_timers_governance_crew_no_enable_and_exclusivity(tmp_path: Path) -> None:
    # Stub systemctl + loginctl so installer runs purely inside tmp_path with zero host side effects.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    systemctl_log = tmp_path / "systemctl.log"
    stub = fake_bin / "systemctl"
    stub.write_text(
        f'#!/usr/bin/env bash\necho "$*" >> "{systemctl_log}"\n',
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    xdg = tmp_path / "xdg"
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(xdg),
    }

    res = subprocess.run(
        ["bash", str(INSTALLER), "--governance-crew", "--no-enable"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "Installed the governance crew's timers, not enabled:" in res.stdout

    unit_dir = xdg / "systemd" / "user"
    for unit in GOVERNANCE_UNITS:
        svc = unit_dir / f"{unit}.service"
        tmr = unit_dir / f"{unit}.timer"
        assert svc.is_file(), svc
        assert tmr.is_file(), tmr
        # %h/ai-code-auditor was rewritten to point at this checkout
        text = svc.read_text(encoding="utf-8")
        home = Path(os.environ["HOME"])
        expected_dest = f"%h/{ROOT.relative_to(home)}" if ROOT.is_relative_to(home) else str(ROOT)
        assert expected_dest in text
        if expected_dest != "%h/ai-code-auditor":
            assert "%h/ai-code-auditor" not in text

    log_lines = systemctl_log.read_text(encoding="utf-8").splitlines()
    assert "--user daemon-reload" in log_lines
    assert not any("enable" in line for line in log_lines)

    # Mutual exclusivity with --profile, --day-pack-loop, --cleanup-crew and rejection of --at
    for bad_args in (
        ["--governance-crew", "--cleanup-crew"],
        ["--governance-crew", "--day-pack-loop"],
        ["--governance-crew", "--profile", "acme"],
        ["--governance-crew", "--at", "07:00"],
    ):
        bad = subprocess.run(
            ["bash", str(INSTALLER), *bad_args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode == 2, (bad_args, bad.stdout, bad.stderr)


def test_merge_bot_timer_runs_every_20_minutes_and_matches_agents_config() -> None:
    from auditor import agents_config, standing_agents

    tmr = (UNITS_DIR / "ai-audit-merge-bot.timer").read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* *:10,30,50:00" in tmr
    assert "every 20 minutes" in tmr
    assert "every 20m, opt-in" in README.read_text(encoding="utf-8")

    cfg = agents_config.load_agents_config()
    mb = cfg.agents["merge-bot"]
    assert mb.every_hours == pytest.approx(1 / 3, abs=1e-3)
    assert "every 20 minutes" in mb.when
    assert mb.runtime is not None and mb.runtime.retry_minutes == 15

    standing = standing_agents.get("merge-bot")
    assert standing.every_hours == pytest.approx(1 / 3, abs=1e-3)
    assert standing.grace_hours == 2.0


def test_install_overnight_timers_runs_without_USER_exported(tmp_path: Path) -> None:
    # cron and some service shells don't export USER; under set -u the installer must not abort before its work
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name in ("systemctl", "loginctl"):
        stub = fake_bin / name
        stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    env = {k: v for k, v in os.environ.items() if k != "USER"}
    env |= {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    res = subprocess.run(["bash", str(INSTALLER)], env=env, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert "unbound variable" not in res.stderr
