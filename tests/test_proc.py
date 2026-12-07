import subprocess
import time
from pathlib import Path

import pytest

from auditor.proc import run


def _alive(pid: int) -> bool:
    status = Path(f"/proc/{pid}/status")
    try:
        return "\nState:\tZ" not in status.read_text()  # a zombie is dead, just not reaped
    except (FileNotFoundError, ProcessLookupError):  # gone between the lookup and the read
        return False


def test_timeout_kills_the_whole_process_group() -> None:
    # The child starts a grandchild (as pytest workers or a test's server would) and waits.
    with pytest.raises(subprocess.TimeoutExpired) as exc:
        run(["sh", "-c", "sleep 30 & echo $!; wait"], timeout=1, capture_output=True, text=True)
    grandchild = int(exc.value.output.strip())
    deadline = time.monotonic() + 5
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)


def test_behaves_like_subprocess_run() -> None:
    r = run(["sh", "-c", "echo out; echo err >&2; exit 3"], capture_output=True, text=True)
    assert (r.returncode, r.stdout, r.stderr) == (3, "out\n", "err\n")
    with pytest.raises(subprocess.CalledProcessError):
        run(["false"], check=True)


def test_a_clean_exit_kills_what_the_child_left_in_its_group() -> None:
    # pack-ai-code-auditor-2df262ba02: the group was killed only on timeout or error, so a background
    # child that let go of the pipes outlived every normal run.
    r = run(["sh", "-c", "sleep 31.4159 >/dev/null 2>&1 & echo $!"], timeout=10, capture_output=True, text=True)
    grandchild = int(r.stdout.strip())

    def still_ours() -> bool:  # the same sleep, not a process that reused its pid on a busy host
        try:
            return _alive(grandchild) and b"31.4159" in Path(f"/proc/{grandchild}/cmdline").read_bytes()
        except OSError:
            return False

    deadline = time.monotonic() + 10
    while still_ours() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not still_ours()


def test_str_input_without_text_mode_reaches_the_child() -> None:
    """pack-ai-code-auditor-26045403c2: a str to a binary stdin pipe raised TypeError after the spawn."""
    r = run(["cat"], input="héllo", capture_output=True)
    assert r.returncode == 0 and r.stdout == "héllo".encode()
