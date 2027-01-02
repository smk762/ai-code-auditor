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
          **{f"ai-audit-{b}.timer": ("--cleanup-crew", "CREW")
             for b in ("conflict-resolution-bot", "red-ci-bot", "review-bot", "merge-bot", "issues-audit-bot",
                       "landing-queue")},
          **{f"ai-audit-{b}.timer": ("--governance-crew", "GOV_CREW")
             for b in ("eval-bot", "chancellor", "dependency-sweeper")}}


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


def _opt_in_branch_end(script: str, start: int) -> int | None:
    """Index of this opt-in ``if``'s closing ``fi``, or of the next top-level ``if [[ "$``.

    The next ``exit 0`` is not a bound: a branch that falls through would run into a later block,
    and that block's ``rewrite_home`` / ``enable --now`` would make the needle checks pass falsely.
    """
    depth = 0
    pos = start
    for i, line in enumerate(script[start:].splitlines(keepends=True)):
        if i and line.startswith('if [[ "$'):
            return pos
        head = line.lstrip()
        leading = len(line) - len(head)
        if re.match(r"if(?:\s|$)", head):
            inline_fi = re.search(r";\s*(fi)(?=\s|#|;|$)", head)
            if not inline_fi:
                depth += 1
            elif depth == 0:  # a nested one-liner closes itself, not the opt-in branch
                return pos + leading + inline_fi.start(1)
        elif re.match(r"fi(?:\s|#|;|$)", head):
            depth -= 1
            if depth == 0:
                return pos
        pos += len(line)
    return None


def test_an_opt_in_timer_is_installed_only_by_its_flag() -> None:
    first = SCRIPT.index('cp -f "$ROOT/contrib/systemd/user/ai-audit-rest.service"')  # the default install's start
    default = SCRIPT[first:]
    for timer, (flag, var) in OPT_IN.items():
        assert (UNITS / timer).is_file(), timer
        service = timer.replace(".timer", ".service")
        assert timer not in default and service not in default, f"the default install takes {timer}"
        assert f"{flag})" in SCRIPT, f"{flag} is not an option"
        start = SCRIPT.index(f'if [[ "${var}" == 1 ]]; then\n  cp')
        end = _opt_in_branch_end(SCRIPT, start)
        assert end is not None and SCRIPT[end:].startswith(("fi", 'if [[ "$')), f"no branch delimiter for {var}"
        branch = SCRIPT[start:end]
        # missing exit 0 must fail here, not widen the slice to a later block's exit 0
        assert "exit 0" in branch, f"{var} opt-in does not exit before the next block"
        for needle in (f'contrib/systemd/user/{timer}"', f'contrib/systemd/user/{service}"',
                       f"rewrite_home {service}", f"enable --now {timer}"):
            assert needle in branch, needle


def test_opt_in_branch_end_handles_single_line_if() -> None:
    script = 'if [[ "$DAY_LOOP" == 1 ]]; then rewrite_home timer.service; fi\n'
    end = _opt_in_branch_end(script, 0)
    assert end == script.index("fi")


def test_opt_in_branch_slice_stops_at_its_fi() -> None:
    # needles and exit 0 live only past this fi: the old exit-0 bound would count them as this branch's
    fallen = (
        'if [[ "$DAY_LOOP" == 1 ]]; then\n'
        '  cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop-day.timer" "$UNIT_DIR/"\n'
        "fi\n"
        'if [[ "$SCANNER" == 1 ]]; then\n'
        '  cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop-day.service" "$UNIT_DIR/"\n'
        "  rewrite_home ai-audit-pack-loop-day.service\n"
        "  systemctl --user enable --now ai-audit-pack-loop-day.timer\n"
        "  exit 0\n"
        "fi\n"
    )
    start = fallen.index('if [[ "$DAY_LOOP" == 1 ]]; then\n  cp')
    end = _opt_in_branch_end(fallen, start)
    assert end is not None and fallen[end:].startswith("fi"), "delimiter not found"
    branch = fallen[start:end]
    assert "exit 0" not in branch
    assert "rewrite_home ai-audit-pack-loop-day.service" not in branch
    assert "enable --now ai-audit-pack-loop-day.timer" not in branch
    widened = fallen[start:fallen.index("exit 0", start)]
    assert "enable --now ai-audit-pack-loop-day.timer" in widened

    # a nested if [[ "$ENABLE" must not end the branch before its own exit 0
    nested = (
        'if [[ "$DAY_LOOP" == 1 ]]; then\n'
        '  cp -f "$ROOT/contrib/systemd/user/ai-audit-pack-loop-day.service" "$UNIT_DIR/"\n'
        '  if [[ "$ENABLE" == 1 ]]; then\n'
        "    systemctl --user enable --now ai-audit-pack-loop-day.timer\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [[ "$SCANNER" == 1 ]]; then\n'
        "  exit 0\n"
        "fi\n"
    )
    start = nested.index('if [[ "$DAY_LOOP" == 1 ]]; then\n  cp')
    end = _opt_in_branch_end(nested, start)
    assert end is not None and nested[end:].startswith("fi\n"), "delimiter not found"
    branch = nested[start:end]
    assert "enable --now ai-audit-pack-loop-day.timer" in branch
    assert "exit 0" in branch
    assert 'if [[ "$SCANNER"' not in branch


def test_opt_in_branch_end_passes_over_a_nested_one_line_if() -> None:
    script = (
        'if [[ "$DAY_LOOP" == 1 ]]; then\n'
        '  if [[ -f x ]]; then rm x; fi\n'
        "  exit 0\n"
        "fi\n"
    )
    end = _opt_in_branch_end(script, 0)
    assert end == script.rindex("fi\n")


def _rewrite_home_run(tmp_path: Path, root: str) -> subprocess.CompletedProcess:
    fn = re.search(r"^rewrite_home\(\) \{.*?^\}\n", SCRIPT, re.M | re.S)
    assert fn, "no rewrite_home function"
    units = tmp_path / "units"
    units.mkdir(exist_ok=True)
    (units / "a.service").write_text("WorkingDirectory=%h/ai-code-auditor\nExecStart=%h/ai-code-auditor/x\n")
    env = {"PATH": os.environ["PATH"], "HOME": "/home/u", "ROOT": root, "UNIT_DIR": str(units)}
    return subprocess.run(["bash", "-euc", fn.group(0) + "rewrite_home a.service"],
                          env=env, capture_output=True, text=True)


def _rewrite_home(tmp_path: Path, root: str) -> str:
    res = _rewrite_home_run(tmp_path, root)
    assert res.returncode == 0, res.stderr
    return (tmp_path / "units" / "a.service").read_text()


def test_units_point_at_a_clone_under_home(tmp_path: Path) -> None:
    assert _rewrite_home(tmp_path, "/home/u/src/aca") == ("WorkingDirectory=%h/src/aca\n"
                                                          "ExecStart=%h/src/aca/x\n")


def test_units_point_at_a_clone_outside_home(tmp_path: Path) -> None:
    # pack-ai-code-auditor-3b93f796b5: a clone outside $HOME kept %h/ai-code-auditor, which isn't it
    assert _rewrite_home(tmp_path, "/opt/aca") == "WorkingDirectory=/opt/aca\nExecStart=/opt/aca/x\n"


def test_a_clone_path_with_a_systemd_specifier_is_refused(tmp_path: Path) -> None:
    # pack-ai-code-auditor-efb9b3cb46: '%' is a systemd specifier, so the unit would not match the clone
    for root in ("/srv/build%42/aca", "/home/u/src/50%off"):
        res = _rewrite_home_run(tmp_path, root)
        assert res.returncode == 2, f"{root} was not refused: {res.stdout}{res.stderr}"
        assert "can't write unit paths" in res.stderr
