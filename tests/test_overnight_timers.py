"""Every timer shipped in contrib/systemd/user is installed and enabled by install_overnight_timers.sh."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNITS = ROOT / "contrib" / "systemd" / "user"
SCRIPT = (ROOT / "scripts" / "install_overnight_timers.sh").read_text(encoding="utf-8")


def _shipped_timers() -> list[str]:
    # ai-audit-profile@ is a template, installed per profile with --profile.
    return sorted(t.name for t in UNITS.glob("*.timer") if not t.name.startswith("ai-audit-profile@"))


def test_every_shipped_timer_is_copied_rewritten_and_enabled() -> None:
    timers = _shipped_timers()
    assert "ai-audit-replay.timer" in timers
    enable = re.search(r"systemctl --user enable --now \\\n((?:\s+\S+ \\\n)*\s+\S+\n)", SCRIPT)
    assert enable, "no enable block in the install script"
    enabled = set(re.findall(r"(ai-audit-[\w-]+\.timer)", enable.group(1)))
    for timer in timers:
        service = timer.replace(".timer", ".service")
        assert (UNITS / service).is_file(), service
        assert f'contrib/systemd/user/{timer}"' in SCRIPT, f"{timer} is never copied"
        assert f'contrib/systemd/user/{service}"' in SCRIPT, f"{service} is never copied"
        assert timer in enabled, f"{timer} is never enabled"
        rewrite = re.search(r"^rewrite_home (.+?)\n(?!\s)", SCRIPT, re.M | re.S)
        assert rewrite and service in rewrite.group(1), f"{service}'s home path is never rewritten"
