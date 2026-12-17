"""Every timer shipped in contrib/systemd/user is installed and enabled by install_overnight_timers.sh."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "contrib" / "systemd" / "user"
SCRIPT = (ROOT / "scripts" / "install_overnight_timers.sh").read_text(encoding="utf-8")


# Timers the default install leaves out, each installed by its own flag: they spend money a host must opt in to.
OPT_IN = {"ai-audit-pack-loop-day.timer": ("--day-pack-loop", "DAY_LOOP"),
          "ai-audit-pr-scanner.timer": ("--pr-scanner", "SCANNER")}


def _shipped_timers() -> list[str]:
    # ai-audit-profile@ is a template, installed per profile with --profile.
    return sorted(t.name for t in UNITS.glob("*.timer")
                  if not t.name.startswith("ai-audit-profile@") and t.name not in OPT_IN)


def test_every_shipped_timer_is_copied_rewritten_and_enabled() -> None:
    timers = _shipped_timers()
    assert "ai-audit-replay.timer" in timers
    enable = re.search(r"systemctl --user enable --now \\\n((?:\s+\S+ \\\n)*\s+\S+\n)", SCRIPT)
    assert enable, "no enable block in the install script"
    enabled = set(re.findall(r"(ai-audit-[\w-]+\.timer)", enable.group(1)))
    # every unit passed to a rewrite_home call (continuation lines joined), as whole arguments
    calls = re.findall(r"^\s*rewrite_home ((?:[^\n]*\\\n)*[^\n]*)$", SCRIPT, re.M)
    rewritten = {a.strip("\"'") for c in calls for a in c.replace("\\\n", " ").split()}
    for timer in timers:
        service = timer.replace(".timer", ".service")
        assert (UNITS / service).is_file(), service
        assert f'contrib/systemd/user/{timer}"' in SCRIPT, f"{timer} is never copied"
        assert f'contrib/systemd/user/{service}"' in SCRIPT, f"{service} is never copied"
        assert timer in enabled, f"{timer} is never enabled"
        assert service in rewritten, f"{service}'s home path is never rewritten"


def test_an_opt_in_timer_is_installed_only_by_its_flag() -> None:
    first = SCRIPT.index('cp -f "$ROOT/contrib/systemd/user/ai-audit-rest.service"')  # the default install's start
    default = SCRIPT[first:]
    for timer, (flag, var) in OPT_IN.items():
        assert (UNITS / timer).is_file(), timer
        service = timer.replace(".timer", ".service")
        assert timer not in default and service not in default, f"the default install takes {timer}"
        assert f"{flag})" in SCRIPT, f"{flag} is not an option"
        start = SCRIPT.index(f'if [[ "${var}" == 1 ]]; then\n  cp')
        branch = SCRIPT[start:SCRIPT.index("exit 0", start)]
        for needle in (f'contrib/systemd/user/{timer}"', f'contrib/systemd/user/{service}"',
                       f"rewrite_home {service}", f"enable --now {timer}"):
            assert needle in branch, needle


def _rewrite_home(tmp_path: Path, root: str) -> str:
    fn = re.search(r"^rewrite_home\(\) \{.*?^\}\n", SCRIPT, re.M | re.S)
    assert fn, "no rewrite_home function"
    units = tmp_path / "units"
    units.mkdir()
    (units / "a.service").write_text("WorkingDirectory=%h/ai-code-auditor\nExecStart=%h/ai-code-auditor/x\n")
    env = {"PATH": os.environ["PATH"], "HOME": "/home/u", "ROOT": root, "UNIT_DIR": str(units)}
    subprocess.run(["bash", "-euc", fn.group(0) + "rewrite_home a.service"], env=env, check=True)
    return (units / "a.service").read_text()


def test_units_point_at_a_clone_under_home(tmp_path: Path) -> None:
    assert _rewrite_home(tmp_path, "/home/u/src/aca") == ("WorkingDirectory=%h/src/aca\n"
                                                          "ExecStart=%h/src/aca/x\n")


def test_units_point_at_a_clone_outside_home(tmp_path: Path) -> None:
    # pack-ai-code-auditor-3b93f796b5: a clone outside $HOME kept %h/ai-code-auditor, which isn't it
    assert _rewrite_home(tmp_path, "/opt/aca") == "WorkingDirectory=/opt/aca\nExecStart=/opt/aca/x\n"
