#!/usr/bin/env python3
"""The static checks CI runs, on this machine before a push: a ``pre-push`` git hook.

From 2026-12-16 to 2026-12-29, 155 of the 350 pushes to a PR that went red failed on static checks alone, and the next
push came a median 11 minutes later. Those that take seconds run here: every ruff selection of
``.github/workflows/lint.yml`` (read from it, so the two can't drift), ShellCheck on the tracked ``*.sh`` files when
that workflow runs it, and the test files in :data:`STATIC_TESTS`. The suite rules stay out: they take a minute of
semgrep. CI still runs everything, and still decides.

    python scripts/pre_push.py --install   # once per clone: writes .git/hooks/pre-push, which every worktree shares
    python scripts/pre_push.py --check     # check HEAD now

Each pushed commit is checked in a clean temporary clone, as CI checks it: ignored files, other worktrees under this one
and uncommitted edits change nothing. A check that fails stops the push. One that can't run (no virtualenv, a tool
missing, out of time) says so and lets it go.

The hook file is written into ``.git/hooks``, not read from a tracked folder (``core.hooksPath``), so checking out
somebody's branch runs nothing. Pushing from it does: the hook starts that branch's own copy of this script, and its
tests. Read a stranger's branch before pushing it, as before running its tests.

The pack loop's outside models push with hooks off (``fix_loop._git``), and a boxed session has its own clone: neither
runs this.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = "scripts/pre_push.py"
MARK = f"# Written by {SCRIPT} --install"  # how our own hook file is recognised: a hook that only calls us isn't ours
TIMEOUT_S = 120
ZERO = re.compile(r"^0+$")
# Tests that read the tree and run nothing of it. Slow ones and those that need a service stay in CI.
STATIC_TESTS = tuple(f"tests/test_{name}.py" for name in (
    "batch_paths", "blind_except_guard", "own_structure", "private_access_guard", "provider_client_guard", "readme",
    "secret_exposure_guard", "silent_failure_guard", "typecheck", "undecodable_input_guard", "waiver_ratchet"))
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def ruff_commands(root: Path) -> list[list[str]]:
    """The arguments of every ``ruff check`` the lint workflow runs."""
    text = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    return [shlex.split(m) for m in re.findall(r"^\s*(?:-\s+)?run: ruff (check .+)$", text, re.MULTILINE)]


def lint_runs_shellcheck(root: Path) -> bool:
    """Whether the lint workflow runs ShellCheck."""
    text = (root / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    return bool(re.search(r"^\s*(?:-\s+)?run: .*shellcheck\b", text, re.MULTILINE))


def tracked_shell_scripts(root: Path) -> list[str]:
    """The ``*.sh`` files git tracks, as the lint workflow's ShellCheck step reads them."""
    got = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "*.sh"], env=clean_env(),
                         capture_output=True, encoding="utf-8", errors="surrogateescape", timeout=60, check=True)
    return [p for p in got.stdout.split("\0") if p]


def clean_env() -> dict[str, str]:
    """This environment without git's own variables. Git sets ``GIT_DIR`` for a hook, and a test that makes a
    repository in a temporary folder would then act on this one."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def commands(root: Path) -> list[tuple[str, list[str]]]:
    tests = [t for t in STATIC_TESTS if (root / t).is_file()]  # an older branch may not have them all
    out = [(shlex.join(["ruff", *args]), [sys.executable, "-m", "ruff", *args]) for args in ruff_commands(root)]
    if lint_runs_shellcheck(root):
        scripts = tracked_shell_scripts(root)
        if scripts:
            out.append(("shellcheck", ["shellcheck", "--", *scripts]))
    if tests:
        out.append(("static tests", [sys.executable, "-m", "pytest", "-q", "-n", "4", *tests]))
    return out


def check(root: Path, *, run: Runner = subprocess.run) -> list[tuple[str, str]]:
    """``(check, output)`` for each check that failed. One that couldn't run is reported on stderr and isn't in it."""
    def one(item: tuple[str, list[str]]) -> tuple[str, str] | None:
        name, cmd = item
        try:
            got = run(cmd, cwd=root, env=clean_env(), capture_output=True, encoding="utf-8", errors="replace",
                      timeout=TIMEOUT_S, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"pre-push: {name} couldn't run ({type(exc).__name__}); CI will", file=sys.stderr)
            return None
        # 1 is "found something" for both tools. Anything else (no such module, a usage error) checked nothing.
        if got.returncode not in (0, 1) or "No module named" in got.stderr:
            print(f"pre-push: {name} couldn't run (exit {got.returncode}); CI will", file=sys.stderr)
            return None
        return (name, (got.stdout + got.stderr).strip()) if got.returncode else None

    with ThreadPoolExecutor(max_workers=4) as pool:
        return [r for r in pool.map(one, commands(root)) if r]


def pushed(lines: list[str]) -> list[str]:
    """The commits in git's ``<ref> <sha> <remote ref> <remote sha>`` lines, each once. A deleted branch has none, and a
    tag is of a commit that was pushed before it."""
    rows = [parts for line in lines if len(parts := line.split()) == 4]
    return list(dict.fromkeys(sha for _, sha, ref, _ in rows if not ZERO.match(sha) and ref.startswith("refs/heads/")))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], env=clean_env(), capture_output=True, encoding="utf-8",
                          errors="surrogateescape", timeout=60, check=True).stdout.strip()


def check_commit(root: Path, sha: str) -> list[tuple[str, str]]:
    """:func:`check` on *sha* as a fresh checkout has it. The clone borrows this one's objects, so it takes a second."""
    with tempfile.TemporaryDirectory(prefix="pre-push-", ignore_cleanup_errors=True) as tmp:
        tree = Path(tmp) / "tree"
        _git(root, "clone", "-q", "--shared", "--no-checkout", str(root), str(tree))
        _git(tree, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", sha)
        return check(tree)


def hook_text(python: str) -> str:
    missing = shlex.quote(f"pre-push: no {python}; not checked")  # the path is text here: a $( or ` in it never runs
    return f"""#!/bin/sh
{MARK}: the static checks CI runs, before a push. `git push --no-verify` skips them.
root=$(git rev-parse --show-toplevel) || exit 0
[ -f "$root/{SCRIPT}" ] || exit 0
[ -x {shlex.quote(python)} ] || {{ echo {missing} >&2; exit 0; }}
exec {shlex.quote(python)} "$root/{SCRIPT}"
"""


def install(root: Path, *, python: str = sys.executable) -> str:
    """Write the hook for *root*'s clone and every worktree of it. Another tool's ``pre-push`` is never replaced."""
    if subprocess.run([python, "-c", "import pytest, ruff, xdist"], capture_output=True, timeout=60, check=False).returncode:
        raise SystemExit(f"{python} lacks pytest, pytest-xdist or ruff: run this with the virtualenv that has .[dev]")
    hook = Path(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks" / "pre-push"
    if Path(_git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks")) != hook.parent:
        raise SystemExit("core.hooksPath is set, so git doesn't read .git/hooks: unset it, or call "
                         f"{SCRIPT} from your own pre-push hook")
    if hook.exists() and MARK not in hook.read_text(encoding="utf-8", errors="replace"):
        raise SystemExit(f"{hook} exists and isn't ours: add a call to {SCRIPT} to it by hand")
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(hook_text(python), encoding="utf-8")
    hook.chmod(0o755)
    return str(hook)


def _unchecked(exc: Exception) -> int:
    """Say that the checks couldn't be set up. That alone never stops a push."""
    print(f"pre-push: couldn't set the checks up ({type(exc).__name__}: {exc}); CI will run them", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The static checks CI runs, before a push.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--install", action="store_true", help="write .git/hooks/pre-push for this clone")
    mode.add_argument("--check", action="store_true", help="check HEAD now")
    args = ap.parse_args(argv)
    if args.install:
        print(f"wrote {install(ROOT)}")
        return 0
    failed: list[tuple[str, str]] = []
    try:
        shas = [_git(ROOT, "rev-parse", "HEAD")] if args.check else pushed(sys.stdin.read().splitlines())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return _unchecked(exc)
    for sha in shas:
        try:
            failed += check_commit(ROOT, sha)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:  # the other commits' failures still count
            _unchecked(exc)
    for name, output in failed:
        print(f"\npre-push: {name} failed\n{output[-4000:]}", file=sys.stderr)
    if failed:
        print("\npre-push: not pushed. CI would fail on the same. Fix it and push again.", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
