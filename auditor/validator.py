"""Per-repo validation runner: detect language, run test suite, return ValidationResult.

``validate_patch`` never runs on a checkout: the route exports the ``dev`` tip (``validate_base``),
applies the patch, and calls :func:`validate_patch_tree`. That maps each changed ``.py`` file to its
nearest project (:func:`project_root`; TS/JS goes to ``validate_node``), builds the project's test env
from what it declares, runs its tests with no network route out (``netns``), and reruns failures on the
unpatched tree so only what the patch broke counts. A complete unpatched run is kept per commit and test env
(``validate_base_cache``): the next patch on that commit reruns only its own suspect failures there, not the
suite. Whether a pass resolves a pack is ``evidence``'s call.

:func:`validate_repo` runs a whole repo's suite by language, on a repo path or a temporary copy (the
repair loop tests a patch that way before surfacing it to the user).
"""
from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable

from packaging.utils import canonicalize_name

from argus_cortex.fs import PathRefused, safe_join

from auditor.change_kinds import is_test_file
from auditor.config import RepoConfig
from auditor.contracts import ValidationResult
from auditor.public_errors import public_error
from auditor.repo_resolver import resolve_repo_path
from auditor.safe_paths import tree_file
from auditor.install_cause import public_cause, without_passed_retries
from auditor.proc import child_env, run as proc_run
from auditor import netns, tripwire, validate_cache, validate_result_cache
from auditor.validate_base_cache import BaseRuns

logger = logging.getLogger(__name__)

NO_PROJECT = "no recognised project type (no pyproject.toml, package.json, go.mod, or Cargo.toml)"
NOTHING_TO_RUN = "none"  # tool: nothing could judge the patch (#405, #399); evidence counts it as no tests run
_LINTED_SUFFIXES = (".py", ".pyi", ".ipynb")  # what the lint_only fallback (ruff/flake8) reads
_OUTPUT_LIMIT = 8000  # chars — cap raw_output to avoid huge payloads
_SUMMARY_LINE_LIMIT = 20  # max lines returned by extract_failure_summary


def validate_repo(
    repo: RepoConfig,
    path_override: Path | None = None,
    timeout_s: int = 120,
) -> ValidationResult:
    """Run the appropriate test/lint suite for *repo*.

    Args:
        repo: repository config (used when *path_override* is absent).
        path_override: use this path instead of the config path — for testing
            a patched temp copy without modifying the config.
        timeout_s: wall-clock timeout for the validation command.

    Gracefully returns a ``skipped`` result when:
    - The repo path is not writable (e.g. SSHFS read-only mount).
    - No test runner is installed.
    - The language / project type is unrecognised.
    """
    repo_path = path_override if path_override is not None else resolve_repo_path(repo)

    if not repo_path.exists():
        logger.warning("validate: %s: no checkout at %s", repo.name, repo_path)
        return _skipped("the repo's configured path does not exist on this host; check it in config/ecosystem.yaml")

    if not _is_writable(repo_path):
        return _skipped("read-only mount — cannot run test suite in-place")

    lang = _detect_language(repo_path)
    if lang is None:
        return _skipped(NO_PROJECT)

    if lang == "python":
        return _run_python(repo_path, timeout_s)
    if lang == "node":
        return _run_node(repo_path, timeout_s)
    if lang == "go":
        return _run_go(repo_path, timeout_s)
    if lang == "rust":
        return _run_rust(repo_path, timeout_s)

    return _skipped(f"no validator for language {lang!r}")


# ── Language runners ──────────────────────────────────────────────────────────

def _run_python(repo_path: Path, timeout_s: int) -> ValidationResult:
    pytest_bin = _find_python_runner(repo_path)
    if pytest_bin is None:
        # Fall back to flake8/ruff lint only
        return _run_lint_only_python(repo_path, timeout_s)
    cmd = pytest_bin + ["-x", "--tb=short", "-q"]
    return _exec_confined(cmd, cwd=repo_path, tool="pytest", timeout_s=timeout_s)


def _run_node(repo_path: Path, timeout_s: int) -> ValidationResult:
    if shutil.which("npm") is None:
        return _skipped("npm not installed")
    cmd = ["npm", "test", "--"]
    # --passWithNoTests is only honoured by Jest, Vitest, Playwright Test and
    # Bun. Mocha/AVA/node:test will reject the flag and fail the suite, so only
    # forward it when the test script clearly uses a supporting runner.
    if _node_runner_supports_pass_with_no_tests(repo_path):
        cmd.append("--passWithNoTests")
    return _exec_confined(cmd, cwd=repo_path, tool="npm_test", timeout_s=timeout_s)


_PASS_WITH_NO_TESTS_RUNNERS = ("jest", "vitest", "playwright", "bun")


def _node_runner_supports_pass_with_no_tests(repo_path: Path) -> bool:
    try:
        import json
        pkg = json.loads((repo_path / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    test_script = _table(_table(pkg).get("scripts")).get("test")
    if not isinstance(test_script, str):
        return False
    return any(runner in test_script.lower() for runner in _PASS_WITH_NO_TESTS_RUNNERS)


def _table(value: object) -> dict:
    """*value* when it is a mapping, else {}: parsed JSON/TOML from an audited repo is untrusted,
    and a key that should hold a table can hold a string, number or list."""
    return value if isinstance(value, dict) else {}


UNISOLATED_TOOLCHAIN = ("{tool} can't run isolated yet: it fetches modules and builds (build.rs, cgo) as it tests, "
                        "so validate_patch would run the patch's code on the host with network access. Not run; "
                        f"{netns.MODE_ENV}={netns.ALLOW} or the project in config/{netns.CONFIG_FILE} runs it anyway")


def _unisolated_ok(repo_path: Path) -> bool:
    """Go and Rust tests have no sandbox yet: they run only where the host or the project opted out of one."""
    return netns.mode() == netns.ALLOW or bool(netns.allowance(repo_path))


def _run_go(repo_path: Path, timeout_s: int) -> ValidationResult:
    if shutil.which("go") is None:
        return _skipped("go not installed")
    if not _unisolated_ok(repo_path):
        return _skipped(UNISOLATED_TOOLCHAIN.format(tool="go test"))
    cmd = ["go", "test", "./..."]
    return _exec_confined(cmd, cwd=repo_path, tool="go_test", timeout_s=timeout_s)


def _run_rust(repo_path: Path, timeout_s: int) -> ValidationResult:
    if shutil.which("cargo") is None:
        return _skipped("cargo not installed")
    if not _unisolated_ok(repo_path):
        return _skipped(UNISOLATED_TOOLCHAIN.format(tool="cargo test"))
    cmd = ["cargo", "test"]
    return _exec_confined(cmd, cwd=repo_path, tool="cargo_test", timeout_s=timeout_s)


def _run_lint_only_python(repo_path: Path, timeout_s: int) -> ValidationResult:
    """Lightweight fallback: ruff → flake8 → nothing."""
    for linter in ("ruff", "flake8"):
        if shutil.which(linter) is None:
            continue
        cmd = [linter, str(repo_path)] if linter == "flake8" else [linter, "check", str(repo_path)]
        return _exec_confined(cmd, cwd=repo_path, tool="lint_only", timeout_s=timeout_s)
    return _skipped("no Python test runner (pytest/unittest) or linter (ruff/flake8) found")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _exec_confined(cmd: list[str], cwd: Path, tool: str, timeout_s: int) -> ValidationResult:
    """:func:`_exec` for a command that runs the tree's own code or config, which a patch wrote: confined as
    every other patch run is (:mod:`auditor.netns`), and skipped where it can't be."""
    net = netns.plan_for(cwd)
    if net.skip:
        return _skipped(net.skip)
    return _exec(cmd, cwd=cwd, tool=tool, timeout_s=timeout_s, net=net)


def _exec(
    cmd: list[str],
    cwd: Path,
    tool: str,
    timeout_s: int,
    net: netns.Plan | None = None,
) -> ValidationResult:
    t0 = time.monotonic()
    try:
        proc = proc_run(
            net.wrap(cmd) if net else cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # a tool echoing non-UTF-8 bytes must not crash the run
            timeout=timeout_s,
            env=child_env(),
        )
        elapsed = int((time.monotonic() - t0) * 1000)
        if net and (why := netns.setup_failed(proc.returncode, proc.stderr)):
            return _skipped(f"isolation failed, so nothing ran: {why}")
        # Search the whole log, then keep only the tail: a network error early in a long run
        # falls outside the stored raw_output and must still read as NEEDS_NETWORK (#274).
        full = proc.stdout + proc.stderr
        combined = full[-_OUTPUT_LIMIT:]
        passed = proc.returncode == 0
        errors: list[str] = []
        if not passed:
            # The tail of stderr as a concise error; stdout's when stderr is empty, since ruff,
            # pytest and most linters report there.
            tail = proc.stderr.strip()[-1000:] or proc.stdout.strip()[-1000:]
            if tail:
                errors.append(tail)
        # the network it doesn't have here, not the patch (#274)
        cut_off = bool(net and net.isolate and not passed and netns.NETWORK_FAILURE_RE.search(full))
        return ValidationResult(
            passed=passed,
            tool=tool,
            duration_ms=elapsed,
            errors=errors,
            raw_output=f"{net.note}\n{combined}" if net and net.note else combined,
            skipped_reason=netns.NEEDS_NETWORK if cut_off else "",
        )
    except subprocess.TimeoutExpired:
        elapsed = int((time.monotonic() - t0) * 1000)
        return ValidationResult(
            passed=False,
            tool=tool,
            duration_ms=elapsed,
            errors=[f"Validation timed out after {timeout_s}s"],
            raw_output="",
            timed_out=True,
        )
    except OSError as exc:
        return ValidationResult(
            passed=False,
            tool=tool,
            duration_ms=0,
            errors=[f"{tool} could not be run: {public_error(exc)}"],
            raw_output="",
        )


def _detect_language(repo_path: Path) -> str | None:
    if (repo_path / "pyproject.toml").exists() or (repo_path / "setup.py").exists():
        return "python"
    if (repo_path / "package.json").exists():
        return "node"
    if (repo_path / "go.mod").exists():
        return "go"
    if (repo_path / "Cargo.toml").exists():
        return "rust"
    # Fallback: presence of Python files alone
    if any(repo_path.rglob("*.py")):
        return "python"
    return None


def suggest_test_commands(repo_path: Path, file_path: str = "") -> tuple[str, list[str]]:
    """Return ``(tool, commands)`` agents should run to verify a fix.

    Does not execute tests — only suggests commands based on project type. Paths come from
    the audited (untrusted) repo, so every one is shell-quoted.
    """
    rel = file_path or ""
    while rel.startswith("./"):  # a literal "./" prefix only: lstrip("./") ate ".github/" and "../"
        rel = rel[2:]
    from auditor import validate_node

    if rel.endswith(validate_node.CODE_EXTS):
        root = validate_node.node_root(repo_path, rel)
        checks = validate_node.project_checks(root) if root is not None else []
        if root is not None and checks:
            sub = root.relative_to(repo_path.resolve()).as_posix()
            prefix = f"cd {shlex.quote(sub)} && " if sub != "." else ""
            return validate_node.TOOL, [prefix + "npm ci", *(prefix + "npm " + " ".join(a) for _, a in checks)]
    lang = _detect_language(repo_path)
    if lang == "python":
        cmds = ["pytest -x --tb=short -q"]
        if rel.endswith(".py"):
            path = f"./{rel}" if rel.startswith("-") else rel  # else pytest reads it as an option
            cmds.insert(0, f"pytest {shlex.quote(path)} -q --tb=short")
        return "pytest", cmds
    if lang == "node":
        return "npm_test", ["npm test -- --passWithNoTests"]
    if lang == "go":
        cmds = ["go test ./..."]
        if rel.endswith(".go"):
            parent = str(Path(rel).parent).replace("\\", "/")
            if parent and parent != ".":
                cmds.insert(0, f"go test {shlex.quote(f'./{parent}/...')}")
        return "go_test", cmds
    if lang == "rust":
        return "cargo_test", ["cargo test"]
    return "skipped", []


def _find_python_runner(repo_path: Path) -> list[str] | None:
    """The pytest invocation to use, or None if no runner is found. Never one inside *repo_path*: that tree is a
    patch's, and a runner the patch supplies would decide its own result."""
    # System pytest
    if shutil.which("pytest"):
        return ["pytest"]
    # python -m pytest
    python_bin = shutil.which("python3") or shutil.which("python")
    if python_bin:
        try:
            # -P: the patch tree is the cwd of the run, and must not be able to shadow pytest.
            result = subprocess.run(
                [python_bin, "-P", "-m", "pytest", "--version"],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 0:
            return [python_bin, "-P", "-m", "pytest"]
    return None


def _is_writable(path: Path) -> bool:
    """Whether a file can be created in *path*. The probe has a unique name (``O_EXCL``), so
    concurrent checks don't remove each other's probes and an existing file is never touched."""
    try:
        fd, name = tempfile.mkstemp(dir=path, prefix=".ai_audit_write_probe.")
    except OSError:
        return False
    os.close(fd)
    Path(name).unlink(missing_ok=True)
    return True


def _skipped(reason: str) -> ValidationResult:
    """A skipped run is *not* a passed run — callers must treat
    ``skipped_reason`` as a third state distinct from pass/fail.
    Returning ``passed=True`` previously caused the repair loop to accept
    unvalidated patches whenever pytest was missing or the mount was read-only.
    """
    return ValidationResult(
        passed=False,
        tool="skipped",
        duration_ms=0,
        errors=[],
        raw_output="",
        skipped_reason=reason,
    )


# ── Failure summary (LLM-friendly compact output) ────────────────────────────

def extract_failure_summary(raw_output: str, tool: str, errors: list[str] | None = None) -> list[str]:
    """Extract the most actionable failure lines from test runner output.

    Returns at most ``_SUMMARY_LINE_LIMIT`` lines, chosen to be maximally
    informative for a local LLM with a limited context window.  Strips
    boilerplate (progress bars, timing lines, PASSED lines) and keeps only
    failed-test names and short error messages. When the output holds nothing
    else (a timeout or a runner that never started leaves it empty), the end of
    *errors* stands in, so a summary never consists of headers alone (#382).
    """
    lines = (raw_output or "").splitlines()

    result: list[str] = []
    for part in tool.split("+"):  # a composite tool ("pytest+npm_checks") reads each part's own way
        summarize = _SUMMARIZERS.get(part)
        if summarize is not None:
            result += summarize(lines)
    result = list(dict.fromkeys(result))

    # Universal fallback: last N non-empty, non-boilerplate lines
    if not result:
        result = [l for l in lines if l.strip() and not _is_boilerplate(l)][-10:]
    if not result:
        err_lines = [l for e in errors or [] for l in str(e).splitlines()]
        result = [l for l in err_lines if not _is_boilerplate(l)][-10:]

    return result[:_SUMMARY_LINE_LIMIT]


def _is_boilerplate(line: str) -> bool:
    """True for lines that carry no signal for the LLM."""
    stripped = line.strip()
    if not stripped:
        return True
    # pytest progress dots / timing / separator lines
    if re.match(r"^[.FEs ]+\s*\[?\s*\d+%\]?", stripped):
        return True
    # only a bare rule: "==== FAILURES ====" or "==== 2 failed, 3 passed in 1s ====" carry the verdict
    if re.fullmatch(r"[=\-]{5,}", stripped):
        return True
    # no letter or digit at all: rules, progress dots, the root project's "== ." header (#382)
    if not re.search(r"[^\W_]", stripped):
        return True
    # validate_patch_tree's project header ("== web") says where, not what failed
    if re.fullmatch(r"== \S+", stripped):
        return True
    # a fully clean count line; one that also reports errors, warnings or xpasses is kept
    if re.fullmatch(r"=*\s*\d+ passed(?:, \d+ (?:skipped|deselected|xfailed))*(?: in [\d.]+s(?: \([^)]*\))?)?\s*=*",
                    stripped):
        return True
    return False


def _pytest_summary(lines: list[str]) -> list[str]:
    out: list[str] = []

    # FAILED / ERROR test lines (e.g. "FAILED tests/test_foo.py::test_bar - AssertionError")
    for l in lines:
        if l.startswith(("FAILED ", "ERROR ")):
            out.append(l)

    # E-prefixed assertion/exception lines from tracebacks (e.g. "E   AssertionError: …")
    for l in lines:
        if re.match(r"^E\s+\S", l):
            out.append(l)

    # ruff / flake8 lint output — lines with a file:line:col pattern
    if not out:
        for l in lines:
            if re.match(r"^\S.*:\d+:\d+:\s+[A-Z]\d+", l):
                out.append(l)

    return out


def _go_summary(lines: list[str]) -> list[str]:
    out: list[str] = []
    for l in lines:
        if l.startswith(("--- FAIL:", "FAIL\t", "panic:", "got ")):
            out.append(l)
        elif re.search(r"\bError\b|\bfailed\b", l, re.IGNORECASE):
            out.append(l)
    return out


def _cargo_summary(lines: list[str]) -> list[str]:
    out: list[str] = []
    for l in lines:
        if re.search(r"^FAILED|^error\[|panicked at|thread '.*' panicked", l):
            out.append(l)
    return out


def _node_checks_summary(lines: list[str]) -> list[str]:
    """tsc diagnostics, eslint errors, vitest failures and the ``-- <project> npm run <script>`` headers."""
    out: list[str] = []
    for l in lines:
        if re.search(r"(^-- \S+ npm run |^new \S+ errors from this patch|\): error TS\d+|^\s+\d+:\d+\s+error\s|"
                     r"^\s*FAIL\s|AssertionError|SyntaxError)", l):
            out.append(l.rstrip())
    return out


def _npm_summary(lines: list[str]) -> list[str]:
    out: list[str] = []
    for l in lines:
        if re.search(r"(✕|●\s+\S|FAIL\s|\bExpected:|\bReceived:|Error:)", l):
            out.append(l)
    return out


_SUMMARIZERS: dict[str, Callable[[list[str]], list[str]]] = {
    "pytest": _pytest_summary, "lint_only": _pytest_summary, "go_test": _go_summary,
    "cargo_test": _cargo_summary, "npm_test": _npm_summary,
    "npm_checks": _node_checks_summary, "node_check": _node_checks_summary,
}


# ── Patch validation (per project, clean tree) ───────────────────────────────
#
# validate_patch applies a patch to a clean tree of the repo and validates the projects it touches.
# A repo can hold several Python projects (agent-composer: rag-chat/, rag-ingest/, … each with
# its own requirements and tests), so each changed .py file maps to its nearest project root and
# that project's tests run in a venv built from its declared dependencies, cached by their hash.
# The package itself is never installed: tests import the patched tree via PYTHONPATH.

_PROJECT_MARKERS = ("pyproject.toml", "setup.py", "requirements.txt")
_REQUIREMENT_FILES = ("requirements.txt", "requirements-dev.txt", "requirements_dev.txt", "requirements-test.txt")
_PYPROJECT_EXTRAS = ("dev", "test", "tests")
# argus-ci's python-ci.yml installs `.[<test-extras>]` before pytest; a repo's CI names the extras
# its tests need (argus-forge: "dev,server,cli"), so the venv installs the same ones.
_CI_TEST_EXTRAS_RE = re.compile(r"^\s*test-extras:\s*[\"']?([A-Za-z0-9_,\s-]+?)[\"']?\s*(?:#.*)?$", re.MULTILINE)
# Standalone workflows install extras themselves: `uv sync --all-extras` (argus-mint, atlas, survey)
# or `pip install -e ".[server,dev]"` / `uv pip install ".[dev,cli]"` (realms, quarry).
_CI_INSTALL_EXTRAS_RE = re.compile(r"\binstall\b[^\n]*?[\"']?\.\[([A-Za-z0-9_,\s-]+)\]")
_CI_ALL_EXTRAS_RE = re.compile(r"--all-extras\b")
# One extra per option: `uv sync --locked --extra server --extra dev` (realms). Not `--extra-index-url`.
_CI_EXTRA_OPT_RE = re.compile(r"(?<!\S)--extra(?:=|[ \t]+)[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)")
ALL_EXTRAS = "*"  # in ci_test_extras(): CI installs every extra the project declares
# Fatal-only lint (syntax errors, undefined names, bad comparisons): what flake8 calls the "E9,F63,F7,F82"
# set. Style rules are left out on purpose, and --isolated ignores repo config that would add them.
_RUFF_SELECT = "E9,F63,F7,F82"
VENV_BUILD_TIMEOUT_S = 900
_ENV_GAP_RE = re.compile(r"\b(ModuleNotFoundError|ImportError)\b")
_RESULT_COUNTS_RE = re.compile(r"\b\d+ (passed|failed)\b")
# A failing subtest's line puts its message and params before the id (``SUBFAILED[msg] (i=1) t.py::T::a``);
# pytest 9 lists a unittest test whose subtests failed only there, the test itself shows as passed.
# A test id may hold spaces inside its [param id] (evidence.TEST_ID): cut at the first space, it named no test.
_TEST_ID = r"[^\s\[]+(?:\[[^\]\n]*\])?"
_FAILED_ID_RE = re.compile(rf"^(?:(?:FAILED|ERROR) ({_TEST_ID})|SUBFAIL(?:ED)?\b.*?\s([^\s\[]+?\.py::{_TEST_ID}))", re.M)
_ERRORED_ID_RE = re.compile(rf"^ERROR ({_TEST_ID})", re.MULTILINE)


def project_root(tree: Path, rel_path: str) -> Path:
    """Nearest ancestor of *rel_path* inside *tree* that looks like a Python project, else *tree*."""
    p = (tree / rel_path).parent
    tree = tree.resolve()
    while True:
        try:
            p.resolve().relative_to(tree)
        except ValueError:
            return tree
        if _has_project(p):
            return p.resolve()  # resolved, like *tree*: callers take relative_to(tree.resolve())
        if p.resolve() == tree:
            return tree
        p = p.parent


def ci_test_extras(root: Path) -> list[str]:
    """Extras the repo's CI installs for its tests, from the nearest ``.github/workflows`` at or
    above *root*: argus-ci's ``test-extras`` input, extras a step installs (``.[a,b]``,
    ``--extra a``), and :data:`ALL_EXTRAS` for ``--all-extras``. [] when none is set.

    Only jobs that run tests count. argus-proof's ``score-imports`` job installs ``.[score]`` (torch,
    transformers) only to check that it imports; its tests run without it, and with it its scorers
    think they can run and download models, failing 24 tests that pass in CI."""
    found: list[str] = []
    for text in _workflow_texts(root):
        for job in _workflow_jobs(text):
            if not _CI_RUNS_TESTS_RE.search(job):
                continue
            for m in [*_CI_TEST_EXTRAS_RE.finditer(job), *_CI_INSTALL_EXTRAS_RE.finditer(job)]:
                found += [e.strip() for e in m.group(1).split(",") if e.strip()]
            found += _CI_EXTRA_OPT_RE.findall(job)
            if _CI_ALL_EXTRAS_RE.search(job):
                found.append(ALL_EXTRAS)
    return list(dict.fromkeys(found))


# A job that runs tests: pytest itself, a make/tox/nox target, or argus-ci's python-ci.yml (its test-extras input).
_CI_RUNS_TESTS_RE = re.compile(r"\bpytest\b|\bmake\s+test\b|\b(?:tox|nox)\b|^\s*test-extras:", re.MULTILINE)
_JOBS_LINE_RE = re.compile(r"^jobs:\s*(?:#.*)?$")


def _workflow_jobs(text: str) -> list[str]:
    """The text of each job under a workflow's top-level ``jobs:``, by indentation; the whole text
    when it has no ``jobs:`` block."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if _JOBS_LINE_RE.match(ln)), None)
    if start is None:
        return [text]
    jobs: list[list[str]] = []
    indent = None
    for ln in lines[start + 1:]:
        bare = ln.lstrip(" ")
        if not bare or bare.startswith("#"):
            if jobs:
                jobs[-1].append(ln)
            continue
        depth = len(ln) - len(bare)
        if depth == 0:
            break  # the next top-level key
        if indent is None:
            indent = depth
        if depth == indent:
            jobs.append([])
        if jobs:
            jobs[-1].append(ln)
    return ["\n".join(j) for j in jobs]


# Loose tests (#102): a repo with no project marker (argus-ci) keeps test_*.py next to the code it
# tests. Its CI installs what they need inline: `uv run --with pyyaml ...`, `pip install pyyaml`.
_LOOSE_TEST_RE = re.compile(r"^(test_[^/]*|[^/]*_test)\.py$")
_CI_WITH_RE = re.compile(r"--with[ =]([^\s'\"]+)")
_CI_PIP_INSTALL_RE = re.compile(r"\bpip3? install\b([^\n#;&|]*)")  # one command: stop at ; && ||
# pip install options whose value is a separate token (`--target vendor`): the value isn't a package
_PIP_VALUE_OPTS = frozenset({
    "-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i", "--index-url", "--extra-index-url",
    "-f", "--find-links", "-t", "--target", "--prefix", "--root", "--platform", "--python-version",
    "--implementation", "--abi", "--only-binary", "--no-binary", "--src", "--upgrade-strategy", "--progress-bar",
    "--trusted-host", "--proxy", "--cert", "--client-cert", "--cache-dir", "--log", "--timeout", "--retries",
    "--resume-retries", "--exists-action", "--report", "--python", "-C", "--config-settings", "--global-option",
    "--build-option", "--keyring-provider", "--root-user-action", "--use-feature", "--use-deprecated", "--group",
    "--override",
})
_PLAIN_REQ_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9_,-]+\])?(?:[<>=!~]=?[A-Za-z0-9.*+!-]+)?$")
# Third-party modules loose tests commonly import whose distribution name differs or is obvious.
# A fixed list, never the import name itself: a patch's imports must not pick what pip installs.
_IMPORT_DISTS = {"yaml": "pyyaml", "toml": "toml", "tomli": "tomli", "requests": "requests",
                 "jsonschema": "jsonschema", "httpx": "httpx", "PIL": "pillow", "numpy": "numpy"}
# Dotted names too (`import auditor.x`, `from auditor.x import run`): the top-level token alone
# never names the module file under that package.
_IMPORT_RE = re.compile(
    r"^\s*(?:import|from)\s+([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)", re.MULTILINE)


def _workflow_home(root: Path) -> Path | None:
    """The nearest directory at or above *root*, within its repo, that holds ``.github/workflows``."""
    for d in (root, *root.parents[:4]):  # a project dir is at most a few levels into its repo
        if (d / ".github" / "workflows").is_dir():
            return d
        if (d / ".git").exists():
            break
    return None


def _workflow_files(root: Path) -> list[Path]:
    """Workflow YAML files in the nearest ``.github/workflows`` at or above *root*, within its repo."""
    home = _workflow_home(root)
    if home is None:
        return []
    wf = home / ".github" / "workflows"
    return sorted([*wf.glob("*.yml"), *wf.glob("*.yaml")])


def _workflow_texts(root: Path) -> list[str]:
    """Texts of the workflows in the nearest ``.github/workflows`` at or above *root*, within its repo."""
    out = []
    for f in _workflow_files(root):
        try:
            out.append(f.read_text(encoding="utf-8", errors="replace"))  # a stray non-UTF-8 byte
        except OSError:
            continue
    return out


_NOT_A_COMMAND_RE = re.compile(r"^\s*(?:#|(?:-\s+)?name:)")


def _install_lines(root: Path) -> list[str]:
    """:func:`_workflow_texts` without comment lines and step names, for reading what CI installs: argus-ci's
    comment "`uv pip install --system` is permission denied" read as three packages, and pip refused the env
    (#839). A step named "pip install deps and run tests" would be read the same way."""
    return ["\n".join(ln for ln in text.splitlines() if not _NOT_A_COMMAND_RE.match(ln))
            for text in _workflow_texts(root)]


# pip's short options that take a value (-c, -e, -b, -t, -d, -i, -f, -C): in a group, the rest of the token is that value
_PIP_SHORT_VALUE_CHARS = frozenset("cebtdifC")
# pip install long options (optparse resolves any unambiguous prefix: ``--requirem`` -> ``--requirement``, while
# ``--r``..``--require`` collide with ``--require-hashes`` / ``--require-virtualenv`` / ``--retries`` / ``--report``)
_PIP_INSTALL_LONG_OPTS = (
    *_PIP_VALUE_OPTS,
    "--break-system-packages", "--check-build-dependencies", "--compile", "--disable-pip-version-check", "--dry-run",
    "--force-reinstall", "--help", "--ignore-installed", "--ignore-requires-python", "--isolated",
    "--no-build-isolation", "--no-cache-dir", "--no-clean", "--no-color", "--no-compile", "--no-deps", "--no-index",
    "--no-input", "--no-python-version-warning", "--no-use-pep517", "--no-user", "--no-warn-conflicts",
    "--no-warn-script-location", "--pre", "--prefer-binary", "--quiet", "--require-hashes", "--require-virtualenv",
    "--system", "--upgrade", "--use-pep517", "--user", "--verbose", "--version",
)
_PIP_LONG_OPTS = tuple(dict.fromkeys(o for o in _PIP_INSTALL_LONG_OPTS if o.startswith("--")))


def _resolve_pip_long_opt(opt: str) -> str | None:
    """The pip long option *opt* names by exact match or unambiguous optparse prefix, or ``None``."""
    if opt in _PIP_LONG_OPTS:
        return opt
    hits = [o for o in _PIP_LONG_OPTS if o.startswith(opt)]
    return hits[0] if len(hits) == 1 else None


def _is_pip_value_opt(tok: str) -> bool:
    """Whether *tok* is a pip option whose value is the next token (not bundled in *tok*)."""
    if tok in _PIP_VALUE_OPTS:
        return True
    if tok.startswith("--") and "=" not in tok:
        return _resolve_pip_long_opt(tok) in _PIP_VALUE_OPTS
    if tok.startswith("-") and not tok.startswith("--"):
        for j in range(1, len(tok)):
            if tok[j] in _PIP_SHORT_VALUE_CHARS or tok[j] == "r":
                return j + 1 == len(tok)
    return False


def _pip_requirement_args(toks: list[str]) -> list[str]:
    """The files a pip install's tokens name with ``-r`` or ``--requirement`` (including grouped short flags
    and unambiguous optparse long-option prefixes like ``--requirem f`` or ``--requiremen=f``)."""
    out: list[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "--":
            break
        if t == "-r":
            out += toks[i + 1:i + 2]
            i += 2
            continue
        if t.startswith("--"):
            opt, eq, val = t.partition("=")
            resolved = _resolve_pip_long_opt(opt)
            if resolved == "--requirement":
                if eq:
                    out.append(val)
                    i += 1
                else:
                    out += toks[i + 1:i + 2]
                    i += 2
                continue
            if not eq and resolved in _PIP_VALUE_OPTS:
                i += 2
                continue
        elif t.startswith("-") and len(t) > 1:
            # optparse groups short flags (``-qr f``, ``-Ur f``, ``-qrf``): ``r`` may sit anywhere in the group,
            # and the first option that takes a value ends it (``-cr`` names constraint file "r")
            step = 1
            for j in range(1, len(t)):
                if t[j] in _PIP_SHORT_VALUE_CHARS:
                    if j + 1 == len(t):
                        step = 2
                    break
                if t[j] == "r":
                    if j + 1 < len(t):
                        out.append(t[j + 1:])  # ``-r=f`` is the file ``=f``, as optparse reads it
                    else:
                        out += toks[i + 1:i + 2]
                        step = 2
                    break
            i += step
            continue
        i += 1
    return [f for f in out if f]


def ci_requirement_files(root: Path) -> list[Path]:
    """Requirement files the repo's CI installs (``pip install -r scripts/requirements.txt``), read from the
    repo root that holds the workflows. A path that is absolute, leads out of that root or holds an
    expression (``$X``) is skipped: the audited repo must not make us read host files. A step's
    ``working-directory:`` or ``cd`` isn't followed: every path is read from the repo root."""
    home = _workflow_home(root)
    if home is None:
        return []
    found: list[Path] = []
    for text in _install_lines(root):
        for m in _CI_PIP_INSTALL_RE.finditer(text):
            if "$" in m.group(1):
                continue
            for rel in _pip_requirement_args([t.strip("'\"") for t in m.group(1).split()]):
                if (path := tree_file(home, rel)) is not None:
                    found.append(path)
    return list(dict.fromkeys(found))


def ci_tool_deps(root: Path) -> list[str]:
    """Packages the repo's CI installs by name (``--with a,b``, ``pip install a b``), for a repo
    with no declared dependencies. Paths, editable installs, options and expressions are skipped."""
    found: list[str] = []
    for text in _install_lines(root):
        for m in _CI_WITH_RE.finditer(text):
            found += m.group(1).split(",")
        for m in _CI_PIP_INSTALL_RE.finditer(text):
            if "$" in m.group(1):  # an expression (${{ inputs.x }}, $EXTRAS): what it installs is unknown
                continue
            toks = [t.strip("'\"") for t in m.group(1).split()]
            skip = False
            for t in toks:
                if t == "--":
                    continue
                if skip:
                    skip = False
                    continue
                if _is_pip_value_opt(t):  # its value is the next token, never a package
                    skip = True
                    continue
                found.append(t)
    return list(dict.fromkeys(t.strip() for t in found if _PLAIN_REQ_RE.match(t.strip())))


def loose_tests(root: Path, files: list[str]) -> dict[str, list[str]]:
    """Test files to run for *files* (paths relative to *root*) in a root with no project marker:
    every ``test_*.py`` / ``*_test.py`` in each changed file's directory, grouped by that directory."""
    groups: dict[str, list[str]] = {}
    for d in sorted({str(Path(f).parent) for f in files}):
        try:
            dir_ = root if d in {".", ""} else safe_join(root, d, label="test dir")
        except PathRefused:
            continue
        tests = sorted(str((dir_ / n.name).relative_to(root)) for n in dir_.glob("*.py")
                       if _LOOSE_TEST_RE.match(n.name) and n.is_file()) if dir_.is_dir() else []
        if tests:
            groups[d] = tests
    return groups


def _local_import_files(root: Path, importer: Path, mod: str) -> list[Path]:
    """Files *mod* names under *root*, or ``[]`` when it is not a local import.

    Beside *importer* first (a loose test puts its directory on ``sys.path``): ``mod.py``, then the
    package ``mod/__init__.py``. Then the same two at the repository root, which pytest and an
    explicit ``sys.path`` insert make importable, including a package path like ``auditor.x``.
    Parent ``__init__.py`` files are included because importing the child runs them. A hit wins
    over the third-party map.
    """
    parts = mod.split(".")
    bases: list[Path] = []
    parent = importer.parent
    if parent.parts not in ((), (".",)):  # a test at the root has no distinct sibling directory
        bases.append(parent)
    bases.append(Path())
    for base in bases:
        acc = base
        parents: list[Path] = []
        for part in parts[:-1]:
            init = acc / part / "__init__.py"
            if tree_file(root, init):
                parents.append(init)
            acc = acc / part
        leaf_py = acc / f"{parts[-1]}.py"
        leaf_init = acc / parts[-1] / "__init__.py"
        if tree_file(root, leaf_py):
            return [*parents, leaf_py]
        if tree_file(root, leaf_init):
            return [*parents, leaf_init]
    return []


def loose_test_deps(root: Path, tests: list[str]) -> list[str]:
    """What a markerless root's tests need: the packages its CI installs by name, plus the
    distributions of known third-party modules the test files import (:data:`_IMPORT_DISTS`)."""
    deps = ci_tool_deps(root)
    have = {_dist_name(d) for d in deps}
    # The tests, and the modules they import. Beside them: argus-cull's test_make_fixture imports
    # make_fixture, which imports PIL, so reading the test file alone missed Pillow (6 tests skipped).
    # A package (``mod/__init__.py``) and a root-level module (sys.path, or ``auditor.x``) are local
    # too; only a name that names neither falls back to the third-party map.
    files = [Path(t) for t in tests]
    seen: set[Path] = set()
    while files:
        rel = files.pop()
        if rel in seen:
            continue
        seen.add(rel)
        path = tree_file(root, rel)
        try:
            text = path.read_text(encoding="utf-8", errors="replace") if path else ""
        except OSError:
            continue
        for mod in _IMPORT_RE.findall(text):
            if local := _local_import_files(root, rel, mod):
                files.extend(local)
                continue
            dist = _IMPORT_DISTS.get(mod.split(".", 1)[0])
            if dist and dist not in have:  # a CI pin of the same package wins
                have.add(dist)
                deps.append(dist)
    return deps


def _dist_name(spec: str) -> str:
    m = _REQ_NAME.match(spec)
    return canonicalize_name(m.group(1)) if m else spec


def _declared_deps(root: Path) -> tuple[list[Path], list[str]]:
    """Requirement files and pyproject dependency specs of *root*: the project's dependencies
    plus its dev/test extras and the extras its CI installs for tests (:func:`ci_test_extras`).

    A project that declares none of its own gets what its repo's CI installs instead: the requirement
    files it names (:func:`ci_requirement_files`) and the packages it names (:func:`ci_tool_deps`).
    argus-ci and argus-halo are projects only through a root ``tests/`` dir; their CI installs
    hypothesis and pyyaml by ``--with`` and by ``-r scripts/requirements.txt``, so their tests didn't
    collect and every patch validated on lint alone (#839). Only such a root: a project with a marker
    that declares nothing (a Poetry pyproject, setup.py alone) keeps the env it had, since every workflow
    job's installs, release and docs jobs included, could conflict there. A markerless root gets CI's
    packages through :func:`loose_test_deps`."""
    req_files, specs = _own_declared_deps(root)
    if req_files or specs or not tests_only_project(root):
        return req_files, specs
    return ci_requirement_files(root), ci_tool_deps(root)


def _own_declared_deps(root: Path) -> tuple[list[Path], list[str]]:
    """:func:`_declared_deps` from *root*'s own requirement files and pyproject only."""
    req_files = [root / n for n in _REQUIREMENT_FILES if (root / n).is_file()]
    specs: list[str] = []
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        import tomllib

        try:
            project = _table(tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project"))
        except (OSError, ValueError):
            project = {}
        # what isn't a list of requirements is ignored, as a malformed [project] is: one bad file, not a crash
        extras = {name: [str(s) for s in deps] for name, deps in _table(project.get("optional-dependencies")).items()
                  if isinstance(deps, list)}
        deps = project.get("dependencies")
        own = canonicalize_name(str(project.get("name") or ""))
        specs += _expand_self_refs([str(s) for s in deps] if isinstance(deps, list) else [], own, extras)
        names = [*_PYPROJECT_EXTRAS, *ci_test_extras(root)]
        if ALL_EXTRAS in names:
            names = [*_PYPROJECT_EXTRAS, *extras]
        for name in dict.fromkeys(n for n in names if n != ALL_EXTRAS):
            specs += _expand_self_refs(extras.get(name, []), own, extras, frozenset({name}))
    return req_files, list(dict.fromkeys(specs))


_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?")


def _expand_self_refs(specs: list[str], own: str, extras: dict, seen: frozenset[str] = frozenset()) -> list[str]:
    """Replace ``<this project>[a,b]`` with extras a and b's own specs, recursively.

    A ``dev = ["pkg[server,cli]", ...]`` extra names the project itself. Passed to pip as is, it
    installs the *published* release from PyPI, whose pins conflict with the patched tree's
    (argus-mask 0.2.0 pinned argus-cortex<0.6 while dev asked for >=0.9: no venv, lint only)."""
    out: list[str] = []
    for spec in specs:
        m = _REQ_NAME.match(spec)
        if not own or not m or canonicalize_name(m.group(1)) != own:
            out.append(spec)
            continue
        for extra in (e.strip() for e in (m.group(2) or "").split(",") if e.strip()):
            if extra not in seen:
                out += _expand_self_refs([str(s) for s in extras.get(extra) or []], own, extras, seen | {extra})
    return out


def _repo_boundary(path: Path) -> Path:
    """The repository holding *path*: the nearest ancestor with a ``.git``, else the file's dir."""
    start = path.resolve().parent
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return start


def _requirement_lines(path: Path, depth: int = 0, root: Path | None = None,
                       _seen: set[Path] | None = None) -> list[str]:
    """Lines of a requirements file with ``-r`` includes inlined (relative to the file).

    Lines that install the project itself (``.``, ``-e .``) and constraint files are dropped.
    An include that is absolute or resolves outside the repository (*root*, by default the
    repo holding *path*) is skipped: the audited repo must not make us read host files.
    Each file is read once: a self-include or a cycle would otherwise cost N^depth reads."""
    root = (root or _repo_boundary(path)).resolve()
    seen = set() if _seen is None else _seen
    seen.add(path.resolve())
    out: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for ln in _logical_lines(text):
        s = _HASH_OPT_RE.sub("", ln.split(" #", 1)[0]).strip()
        if not s or s.startswith("#") or _SELF_INSTALL_RE.match(s) or _CONSTRAINT_RE.match(s):
            continue
        m = re.match(r"^(?:-r|--requirement)[ =]?\s*(\S+)$", s)
        if m:
            inc = m.group(1)
            target = (path.parent / inc).resolve()
            if Path(inc).is_absolute() or not target.is_relative_to(root):
                logger.warning("skipping requirements include outside the repo: %s (in %s)", inc, path.name)
                continue
            if depth < 5 and target not in seen:
                out += _requirement_lines(target, depth + 1, root, seen)
            continue
        out.append(s)
    return out


_HASH_OPT_RE = re.compile(r"(?:^|\s)--hash[= ]\S+")
# The project itself in any spelling pip accepts: ``.``, ``./``, ``.[dev]``, ``-e .``, ``--editable=./``.
_SELF_INSTALL_RE = re.compile(r"^(?:(?:-e|--editable)(?:\s*=\s*|\s*))?\./?(?:\[[^\]]*\])?$")
# A constraint option with or without a space or ``=`` (``-c x``, ``-cx``, ``--constraint=x``).
_CONSTRAINT_RE = re.compile(r"^(?:-c|--constraint\b)")


def _logical_lines(text: str) -> list[str]:
    """Lines of a requirements file with backslash continuations joined, as pip reads them
    (pip-compile --generate-hashes writes ``pkg==1.0 \\`` then indented ``--hash=...`` lines)."""
    out: list[str] = []
    buf = ""
    for ln in text.splitlines():
        if ln.rstrip().endswith("\\") and not ln.lstrip().startswith("#"):
            buf += ln.rstrip()[:-1] + " "
            continue
        out.append(buf + ln)
        buf = ""
    if buf:
        out.append(buf)
    return out


# Minor versions a project's requires-python may pick when the image's interpreter doesn't satisfy it.
TEST_PYTHONS = ("3.9", "3.10", "3.11", "3.12", "3.13", "3.14")


def requires_python(root: Path) -> str:
    """``[project] requires-python`` of *root*, or ""."""
    import tomllib

    try:
        project = _table(tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project"))
    except (OSError, ValueError):
        return ""
    return str(project.get("requires-python") or "").strip()


def test_python(root: Path, here: str = "") -> tuple[str, str]:
    """``(minor, "")`` for the interpreter *root*'s tests should run on, or ``("", error)``.

    With ``validate.use_ci_python`` on (off by default: ai-code-auditor's suite on 3.12 passed the 600 s
    per-run limit), the one Python version every ``python-version`` in the project's own CI workflows names
    (:func:`ci_python`), when it satisfies ``requires-python``: a check that passes in CI must not fail
    here for the interpreter alone (ai-code-auditor's CI ran 3.12 while the image ran 3.11, and its
    review-key test reads 3.12+'s f-string tokens; the image has run CI's pin since #557). Else the
    image's own interpreter when it satisfies the project's ``requires-python`` (or the project declares
    none): nothing to download, and envs keep their cache keys. Otherwise the oldest minor version that satisfies it, which is what a project's
    CI most often tests first (#141). After :func:`set_requested_python`, that request's version wherever
    ``requires-python`` allows it."""
    import sys

    here = here or f"{sys.version_info[0]}.{sys.version_info[1]}"
    spec_text = requires_python(root)
    asked = _REQUESTED_PYTHON.get()
    if asked and asked in TEST_PYTHONS and _fits(spec_text, asked):
        return asked, ""  # the request's (#1484); a sub-project its requires-python rules out keeps its own pick
    minor, why = _own_python(root, here, spec_text)
    _note_other_python(minor)  # said on the response and the evidence: this run is never recorded as the request's
    return minor, why


def _own_python(root: Path, here: str, spec_text: str) -> tuple[str, str]:
    """:func:`test_python`'s pick when no request chose the version, or its ``requires-python`` rules that one out."""
    use_ci = _use_ci_python()
    if not spec_text:
        ci = ci_python(root) if use_ci else ""
        return (ci if ci in TEST_PYTHONS else here), ""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    try:
        SpecifierSet(spec_text)
    except InvalidSpecifier:
        return here, ""  # an unreadable spec: keep the old behaviour rather than refuse

    def fits(minor: str) -> bool:
        return _fits(spec_text, minor)

    ci = ci_python(root) if use_ci else ""
    if ci and ci != here and ci in TEST_PYTHONS and fits(ci):
        return ci, ""  # what the project's CI tests on: the image's interpreter can fail what CI passes
    if fits(here):
        return here, ""
    for minor in TEST_PYTHONS:
        if fits(minor):
            return minor, ""
    return "", f"no supported Python satisfies requires-python {spec_text!r} (tried {', '.join(TEST_PYTHONS)})"


_CI_PYTHON_RE = re.compile(r"^\s*-?\s*python-version\s*:\s*(.+?)\s*(?:#.*)?$", re.M)


def _use_ci_python() -> bool:
    """``validate.use_ci_python`` in config/limits.yaml: off unless set (see that file for why)."""
    from auditor import limits

    return limits.flag("validate.use_ci_python")


def ci_python(root: Path) -> str:
    """The minor version (``3.12``) every ``python-version:`` in *root*'s CI workflows names, or "" when they
    name none, disagree, or use anything but a plain version (a matrix, an expression, a list)."""
    found: set[str] = set()
    for text in _workflow_texts(root):
        for raw in _CI_PYTHON_RE.findall(text):
            m = re.fullmatch(r"""["']?(\d+)\.(\d+)(?:\.\d+)?["']?""", raw.strip())
            if not m:
                return ""
            found.add(f"{m.group(1)}.{m.group(2)}")
    return found.pop() if len(found) == 1 else ""


# ``python-version:`` / ``python-versions:`` with its inline value (``"3.12"``, ``["3.12", "3.13"]``,
# ``'["3.12", "3.13"]'``, argus-ci's input) or none, then any block-list items under it (``- "3.12"``).
# The dash takes its own spaces (``(?:-[ \t]*)?``, not ``-?[ \t]*``): two runs of spaces side by side made one long
# blank line cost its length squared, in the API's own process. The items may start in the key's own column, except
# under a key that follows a dash: there a dash in that column is the next entry of the outer list.
_CI_PYTHONS_RE = re.compile(
    r"^([ \t]*)(-[ \t]*)?python-versions?[ \t]*:[ \t]*([^\n#]*)"
    r"((?:\n\1(?(2)[ \t]+|[ \t]*)-[ \t]*[^\n]*)*)", re.M)
_CI_COMMENT_RE = re.compile(r"(?:^|[ \t])#.*")
_CI_FLOW_LINES = 50  # the most lines a bracketed list is followed over: one never closed must not cost the whole file


def _flow_rest(text: str, end: int) -> str:
    """The rest of a bracketed list left open on its first line, which ends at *end*, up to its ``]``, on one line and
    without comments. "" when none closes it within :data:`_CI_FLOW_LINES`."""
    out: list[str] = []
    start = text.find("\n", end) + 1
    while start and len(out) < _CI_FLOW_LINES:
        stop = text.find("\n", start)
        line = _CI_COMMENT_RE.sub("", text[start:] if stop < 0 else text[start:stop])
        out.append(line.partition("]")[0])
        if "]" in line:
            return " ".join(out)
        start = stop + 1
    return ""


# A CPython version standing alone: not part of another name (``pypy3.9``, ``pypy-3.9``, ``3.13t``) or a longer number.
_CI_VERSION_RE = re.compile(r"(?<![\w.\-])(\d+)\.(\d+)(?:\.\d+)?(?![\w.])")
_CI_RANGE_RE = re.compile(r"[<>=!~^*]")  # ``>=3.9 <3.13`` names its bounds, not the versions CI runs


def ci_pythons(root: Path) -> list[str]:
    """Every minor version (``3.12``) a ``python-version`` or ``python-versions`` in *root*'s CI workflows
    names, matrices and argus-ci's list input included, oldest first. A value that is an expression
    (``${{ matrix.python-version }}``, whatever default it holds) names none, and neither does a range, another
    implementation's version or a comment beside a list item (``- "3.13"  # 3.9 dropped``): a request may pick
    only what this returns, so a number CI doesn't run must not be read as one it does."""
    found: set[str] = set()
    for text in _workflow_texts(root):
        for hit in _CI_PYTHONS_RE.finditer(text):
            inline, block = hit.group(3), hit.group(4)
            if inline.startswith("[") and "]" not in inline:
                inline += " " + _flow_rest(text, hit.end(3))
            for value in (inline, *block.splitlines()):
                # an expression left open takes the rest of the value: each character is read once
                value = re.sub(r"\$\{\{.*?(?:\}\}|$)", " ", _CI_COMMENT_RE.sub("", value))
                if _CI_RANGE_RE.search(value):
                    continue
                for m in _CI_VERSION_RE.finditer(value):
                    found.add(f"{m.group(1)}.{m.group(2)}")
    return sorted(found, key=lambda v: tuple(int(p) for p in v.split(".")))


# The Python one validate_patch request asked for (#1484): every test env that request builds uses it, the
# suite's and the repro's, so the two never run on different interpreters. "" (the default): test_python's own pick.
_REQUESTED_PYTHON: ContextVar[str] = ContextVar("requested_python", default="")
# The other versions that request's envs ran on: a project whose requires-python (as patched) rules the request's
# version out keeps its own pick. None outside a request that chose one.
_OTHER_PYTHONS: ContextVar[set[str] | None] = ContextVar("requested_python_others", default=None)


def set_requested_python(minor: str) -> Token[str]:
    """Run this context's test envs on *minor* (checked first by :func:`python_choice_error`) until
    :func:`reset_requested_python` with the token; "" changes nothing."""
    _OTHER_PYTHONS.set(set())
    return _REQUESTED_PYTHON.set(minor)


def reset_requested_python(token: Token[str]) -> None:
    _REQUESTED_PYTHON.reset(token)
    _OTHER_PYTHONS.set(None)


def other_pythons() -> list[str]:
    """The versions this context's test envs ran on in place of the requested one, oldest first: what ran there
    is not evidence about the request's version."""
    return sorted(_OTHER_PYTHONS.get() or (), key=lambda v: tuple(int(p) for p in v.split(".")))


def _note_other_python(minor: str) -> None:
    """A test run of this context was on *minor*: kept for :func:`other_pythons` when a request chose another."""
    asked = _REQUESTED_PYTHON.get()
    if asked and minor and minor != asked and (others := _OTHER_PYTHONS.get()) is not None:
        others.add(minor)


def python_choice_error(root: Path, minor: str) -> str:
    """Why *root*'s tests may not run on *minor*, or "" when they may: it must be a version the repo's own CI
    tests and its ``requires-python`` allows. Any other would prove what CI never checks."""
    if minor not in TEST_PYTHONS:
        return f"python {minor!r} is not one validate_patch can provide ({', '.join(TEST_PYTHONS)})"
    # Only *root*'s own workflows. The export has no .git to stop _workflow_home's climb, so a tree without
    # .github/workflows would be judged by whatever the temp directory above it holds.
    ci = ci_pythons(root) if _workflow_home(root) == root else []
    if minor not in ci:
        named = ", ".join(ci) or "none"
        return f"the repo's CI doesn't test Python {minor} (its workflows name: {named})"
    if not _fits(requires_python(root), minor):
        return f"Python {minor} is outside the repo's requires-python {requires_python(root)!r}"
    return ""


def _fits(spec_text: str, minor: str) -> bool:
    """Whether some ``minor.patch`` satisfies *spec_text* (none, or an unreadable one, allows every version)."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet

    if not spec_text:
        return True
    try:
        spec = SpecifierSet(spec_text)
    except InvalidSpecifier:
        return True
    # A contiguous range is met by a version just inside each of its own bounds, as well as by small patches
    # (which is what an open bound like ``>=3.12`` leaves room for). Reading the patches out of the bounds
    # themselves keeps a range above patch 99 (``>=3.12.150,<3.12.200``) from probing nothing that fits.
    patches = set(range(100))
    for bound in {s.version for s in spec if "*" not in s.version}:
        if m := re.fullmatch(rf"{re.escape(minor)}\.(\d+)", bound):
            patch = int(m.group(1))
            patches |= {patch - 1, patch, patch + 1}
    return any(spec.contains(f"{minor}.{p}") for p in patches if p >= 0)


# PyTorch's own index of CPU-only builds. PyPI's Linux torch wheel brings the CUDA libraries with it (about 5 GB
# installed, which no test here uses); this index has the same versions without them. A constant: nothing a repo or
# a patch writes can change it.
TORCH_CPU_INDEX = "https://download.pytorch.org/whl/cpu"
_TORCH_CPU_NAMES = frozenset({"torch", "torchaudio", "torchvision", "torchcodec"})
_PLAIN_VERSION_RE = re.compile(r"\d+(?:\.\d+){1,3}")
# A requirements line that names where packages come from: such a project keeps its own choice. In every spelling
# pip reads: a short option with its value attached (``-ihttps://…``), and any start of ``--index-url``,
# ``--extra-index-url``, ``--find-links`` or ``--no-index`` that no other requirements-file option shares
# (``--extra-index``). No other option pip reads there starts with one of these.
_INDEX_OPT_RE = re.compile(r"^(?:-i|-f|--i|--ex|--f|--no-i)")


def torch_cpu_pins(lines: list[str], minor: str) -> list[str]:
    """``name==version`` for each of torch, torchaudio, torchvision and torchcodec that *lines* pin to one exact
    public version (``torch==2.9.1``), to install from :data:`TORCH_CPU_INDEX` before everything else. [] when
    ``validate.torch_cpu`` is off, or when a line names an index of its own.

    Only an exact pin: the version installed is then the one the project asked for, in its CPU build, and the
    install that follows keeps it. A range, a URL, a local version (``+cu124``), a marker that is false for
    Python *minor*, or two different pins of one name leave that name to the usual install, and torch with it:
    torch takes its CPU build only when every torch package the project names does. Extras are not part of that
    identity. ``torchaudio[opt]==2.9.1`` installs the same wheel as ``torchaudio==2.9.1``, so torchaudio is
    returned in both; it is not returned when the torchaudio line itself is not one exact pin (a range, or two
    versions of that name). The extra's dependencies are what the install that follows adds. What is returned
    is built from the parsed name and version, never the line itself, so the brackets never reach the CPU step."""
    from packaging.requirements import InvalidRequirement, Requirement

    from auditor import limits

    if not limits.flag("validate.torch_cpu") or any(_INDEX_OPT_RE.match(ln.strip()) for ln in lines):
        return []
    pins: dict[str, set[str]] = {}
    for ln in lines:
        try:
            req = Requirement(ln)
        except InvalidRequirement:
            continue
        name = canonicalize_name(req.name)
        if name not in _TORCH_CPU_NAMES:
            continue
        try:
            applies = req.marker is None or req.marker.evaluate(
                {"python_version": minor, "python_full_version": f"{minor}.0", "extra": ""})
        except ValueError:  # a marker packaging can't evaluate: leave the name to pip
            # Not a false marker: pip may still install it. Record it as not exactly pinned so torch is
            # dropped from the CPU set whenever any torch package the project names is left to pip.
            pins.setdefault(name, set()).add("")
            continue
        if not applies:
            continue
        specs = list(req.specifier)
        # an extra names dependencies, not another wheel: torchaudio[opt]==2.9.1 is torchaudio==2.9.1
        exact = (not req.url and len(specs) == 1 and specs[0].operator == "=="
                 and _PLAIN_VERSION_RE.fullmatch(specs[0].version))
        pins.setdefault(name, set()).add(specs[0].version if exact else "")
    pinned = {name: next(iter(vs)) for name, vs in pins.items() if len(vs) == 1 and "" not in vs}
    if len(pinned) < len(pins):
        # A torch package the project names is left to the usual install, which takes PyPI's build of it. PyPI's
        # torchaudio and torchvision load libtorch_cuda.so, which a CPU torch doesn't have, so torch keeps its
        # usual build beside them. (A CPU torchaudio beside PyPI's torch loads: it needs only libtorch_cpu.so.)
        pinned.pop("torch", None)
    return sorted(f"{name}=={version}" for name, version in pinned.items())


def usual_torch_companions(venv: Path, cpu_pins: list[str]) -> list[str]:
    """torchaudio and torchvision installed in *venv* from the usual index although torch has its CPU build
    (*cpu_pins* names torch but not them): another package's dependency, which :func:`torch_cpu_pins` can't see in
    the project's own lines. PyPI's Linux builds of both load ``libtorch_cuda.so``, so beside a CPU torch they
    don't import (torchvision 0.24.1 beside torch 2.9.1+cpu, 2026-12-22). Only directory names are read."""
    took_cpu = {pin.split("==", 1)[0] for pin in cpu_pins}
    if "torch" not in took_cpu:
        return []
    return sorted(name for name in ("torchaudio", "torchvision") if name not in took_cpu
                  and any((venv / "lib").glob(f"python*/site-packages/{name}-*.dist-info")))


def _uv() -> str:
    import sys

    return shutil.which("uv") or str(Path(sys.executable).with_name("uv"))


def venv_python_version(python: Path) -> str:
    """The ``major.minor.patch`` a venv's interpreter is, from its ``pyvenv.cfg``, or ""."""
    try:
        text = validate_cache.read_venv_config(python.parent.parent)
    except (OSError, UnicodeDecodeError):
        return ""
    m = re.search(r"^version(?:_info)?\s*=\s*(\d+\.\d+(?:\.\d+)?)", text, re.M)
    return m.group(1) if m else ""


# exec failed because of the path itself; any other errno is the host's trouble
_NOT_RUNNABLE = (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.ENOEXEC, errno.ELOOP)
# what the wrapper, the loader or the interpreter prints when the host, not the env, is short of something
_HOST_BUSY = (errno.ENOMEM, errno.EAGAIN, errno.ETXTBSY, errno.EMFILE, errno.ENFILE, errno.EIO)
_CRASHES = (signal.SIGILL, signal.SIGABRT, signal.SIGBUS, signal.SIGSEGV)
_START_CHECK_PAUSES_S = (1.0, 3.0)  # before each further try of a check that said nothing about the env


def _interpreter_starts(python: Path) -> bool | None:
    """Whether a cached env's interpreter runs here. ``False`` only when it can't: its link leads nowhere, it isn't
    executable here, it crashes or it exits with an error. ``None`` when the check says nothing about the env (a
    timeout, a kill, the host short of memory or processes, the file being written, the sandbox itself failing),
    after a few tries: the env is then neither used nor removed, since another run may be using it.

    ``-I -S``: no ``site``, so no ``.pth`` file of an installed package runs outside the sandbox. And the file
    itself is whatever the env's install left at that path (the install may write its whole env), so it runs as an
    install does: confined, with nothing writable but temp. Where that can't be done here it isn't run at all."""
    cmd, why = netns.install_wrap([str(python), "-I", "-S", "-c", ""], rw=[])
    if not cmd:
        logger.warning("the interpreter of %s was not checked: %s", python.parent.parent.name, why)
        return None
    wrapped = cmd[0] != str(python)  # through the sandbox wrapper, unless the host opted out
    for pause in (*_START_CHECK_PAUSES_S, None):
        try:
            done = subprocess.run(cmd, capture_output=True, timeout=60, check=False, env=child_env())
        except subprocess.TimeoutExpired:
            return None  # long enough already
        except OSError as exc:  # wrapped, it is the wrapper that could not be started
            starts = False if not wrapped and exc.errno in _NOT_RUNNABLE else None
        else:
            starts = _start_result(done, python, wrapped)
        if starts is not None or pause is None:
            break
        time.sleep(pause)
    return starts


def _start_result(done: subprocess.CompletedProcess, python: Path, wrapped: bool) -> bool | None:
    """What one run of :func:`_interpreter_starts`' check says, by its exit and what it printed."""
    code, said = done.returncode, (done.stderr or b"").decode("utf-8", "replace")
    if code == 0:
        return True
    if code < 0:
        return False if -code in _CRASHES else None
    if wrapped and (code == netns.EXIT_SETUP_FAILED or netns._SELF in said):  # its own error, or its traceback
        return None
    if "MemoryError" in said or any(os.strerror(n) in said for n in _HOST_BUSY):
        return None
    if wrapped and code == 127:
        # The wrapper's "<path>: <why>" when exec failed. The loader exits 127 too, in words of its own.
        why = said.strip().removeprefix(f"{python}: ")
        if why in {os.strerror(n) for n in errno.errorcode if n not in _NOT_RUNNABLE}:
            return None
    return False


_EPHEMERAL_CACHES: set[Path] = set()


def _dep_lines_and_sources(root: Path, extra: list[str] | None = None) -> tuple[list[str], set[Path]]:
    """Dependency lines installed for *root* and the resolved files that contributed to them."""
    req_files, specs = _declared_deps(root)
    lines: list[str] = []
    sources: set[Path] = set()
    for f in req_files:
        seen: set[Path] = set()
        lines += _requirement_lines(f, _seen=seen)
        sources.update(seen)
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        sources.add(pyproject.resolve())
        sources.update(wf.resolve() for wf in _workflow_files(root))
    if tests_only_project(root) or not _has_project(root):
        sources.update(wf.resolve() for wf in _workflow_files(root))
    return list(dict.fromkeys(lines + specs + list(extra or []))), sources


def _dep_lines(root: Path, extra: list[str] | None = None) -> list[str]:
    return _dep_lines_and_sources(root, extra)[0]


def has_untrusted_deps(
    root: Path, tree: Path, changed: list[str] | None,
    base_tree: "Callable[[], Path | None] | None", extra: list[str] | None = None,
    loose_files: list[str] | None = None,
) -> bool:
    """True when the patch may have added or changed packages installed into *root*'s test venv."""
    tree_r = tree.resolve()
    root_r = root.resolve()
    try:
        rel_root = root_r.relative_to(tree_r)
    except ValueError:
        return True
    patched_lines, sources = _dep_lines_and_sources(root_r, extra)
    if changed is not None:
        # extra still forces the base comparison: an empty changed list is not "no new deps"
        if not changed and not extra:
            return False
        dep_touched = False
        for f in changed:
            try:
                resolved = safe_join(tree_r, f, label="changed path")
            except PathRefused:
                return True
            if not resolved.exists():
                if not f.endswith(".py"):
                    dep_touched = True
                    break
                continue
            rel = resolved.relative_to(tree_r)
            if (resolved in sources
                    or (rel.parts[:2] == (".github", "workflows") and rel.suffix in {".yml", ".yaml"})
                    or (rel.is_relative_to(rel_root)
                        and (rel.name in {"pyproject.toml", "setup.py", "setup.cfg", *_REQUIREMENT_FILES}
                             or "requirements" in rel.name.lower()
                             or "requirements" in rel.parts))):
                dep_touched = True
                break
        if not dep_touched and not extra:
            return False
    if base_tree is None:
        return True
    base = base_tree()
    if base is None:
        return True
    base_root = (base / rel_root).resolve() if rel_root != Path(".") else base.resolve()
    if not base_root.is_dir():
        return True
    base_extra = (
        loose_test_deps(base_root, [t for t in loose_files if tree_file(base_root, t) is not None])
        if loose_files is not None else None
    )
    return sorted(patched_lines) != sorted(_dep_lines(base_root, base_extra))


@contextlib.contextmanager
def ephemeral_venv_cache() -> Iterator[Path]:
    """A one-shot venv cache directory removed on exit, skipped by background eviction and result caching."""
    tmp = Path(tempfile.mkdtemp(prefix="ai-audit-untrusted-venv-")).resolve()
    _EPHEMERAL_CACHES.add(tmp)
    try:
        yield tmp
    finally:
        _EPHEMERAL_CACHES.discard(tmp)
        validate_cache.remove_scratch(tmp)  # whatever modes build code left: nothing evicts it later


@contextlib.contextmanager
def _removed_on_failure(venv: Path) -> Iterator[None]:
    """Remove *venv* when its build fails, before whatever lock the caller holds on it is let go."""
    try:
        yield
    except (subprocess.SubprocessError, OSError):
        shutil.rmtree(venv, ignore_errors=True)
        raise


def ensure_test_venv(root: Path, cache_dir: Path, extra: list[str] | None = None) -> tuple[Path | None, str]:
    """Python of a venv holding *root*'s declared deps plus pytest; built once per deps hash.

    Returns ``(python, "")`` or ``(None, error)``. Requirement lines that install the project
    itself (``-e .``, ``.``) are skipped: the venv outlives this tree, and tests import the
    patched code through PYTHONPATH instead. *extra* adds specs (a markerless root's
    :func:`loose_test_deps`). The interpreter is :func:`test_python`'s: the image's own, or one uv
    provides when the project's ``requires-python`` rules the image's out.

    The host and the API container share *cache_dir* under different paths, and uv links an env to its interpreter
    by absolute path. So a uv env's key and uv's interpreter directory are *cache_dir*'s own, and an env whose
    interpreter doesn't start here is built again, never handed out (#1294). One whose check couldn't tell is
    left as it is and not handed out either: the call returns an error, and a later one checks again.

    Where the project pins torch packages exactly and ``validate.torch_cpu`` is on, their CPU builds go in first
    (:func:`torch_cpu_pins`, #1295); the env's key then says so, and every other env's key is as it was. When a
    companion from the usual index would not import beside that CPU torch, the env is built again without the CPU
    step and stored under the key of that build, not the CPU one."""
    import fcntl
    import hashlib
    import sys

    lines = _dep_lines(root, extra)
    minor, why = test_python(root)
    if not minor:
        return None, why
    here = f"{sys.version_info[0]}.{sys.version_info[1]}"
    cache_dir = cache_dir.resolve()  # tests run from the project dir, so a relative path would break
    ephemeral = cache_dir in _EPHEMERAL_CACHES
    # the image's interpreter keys on its full version, as before; a uv one on the minor it asked for and the path
    # the cache has here, which its links hold
    interp = sys.version if minor == here else f"uv-python-{minor} {cache_dir}"
    uv_pythons = cache_dir / f".uv-python-{hashlib.sha256(str(cache_dir).encode()).hexdigest()[:8]}"
    cpu_pins = torch_cpu_pins(lines, minor)
    # an env with CPU builds is another env than the one the same lines built before; any other key is unchanged
    built_from = [interp, *sorted(lines), *([f"torch-cpu {TORCH_CPU_INDEX}"] if cpu_pins else [])]
    key = hashlib.sha256("\n".join(built_from).encode()).hexdigest()[:16]
    cache_dir.mkdir(parents=True, exist_ok=True)
    venv = cache_dir / f"{validate_cache.ENV_PREFIX}-{key}"
    python = venv / "bin" / "python"
    with open(cache_dir / f".{venv.name}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # one build per env; others wait, then reuse it
        if validate_cache.is_ready(venv):
            starts = _interpreter_starts(python)
            if starts:
                validate_cache.touch(venv)  # last use, for eviction
                if ephemeral:
                    validate_result_cache.note_ephemeral_env()
                else:
                    validate_result_cache.note_env(python)
                return python, ""
            if starts is None:
                return None, (f"the cached test env {venv.name} could not be checked on this host just now, so it was "
                              "neither used nor removed; try again")
            logger.warning("cached test env %s has an interpreter that doesn't start here; building it again", venv.name)
        validate_cache.begin_build(venv)  # before the removal: one killed part way can leave .ready beside half an env
        shutil.rmtree(venv, ignore_errors=True)
        if os.path.lexists(venv):
            # What is left is what an earlier install's build code kept from being removed (a directory it made
            # read-only). An env made over it would run those files: unconfined while the venv is made, and in
            # the CPU step, which writes the cache the builds share.
            return None, (f"the test env {venv.name} left by an earlier build could not be removed, so no env was "
                          "built over it; remove it by hand")
        reqs = cache_dir / f".{venv.name}.txt"
        scratch = validate_cache.scratch_dir(cache_dir, venv.name)
        if not validate_cache.remove_scratch(scratch):
            return None, (f"the scratch directory of an earlier build of the test env {venv.name} could not be removed, "
                          "so no env was built; remove it by hand")
        scratch.mkdir(mode=0o700)
        reqs.write_text("\n".join(["pytest", *lines]) + "\n", encoding="utf-8")
        # Every install step below has this build's own HOME and temp, in scratch: never the system temp dir, where the
        # trees under test are exported, nor, under a tripwire, the HOME and temp that the request's test processes and
        # its other builds use. The tripwire's decoys are in this HOME too, and what a step prints counts for the request.
        wire = tripwire.active()
        build_wire = wire.at(scratch / "h") if wire else None   # child_env points at it while it is active
        own = {} if build_wire else {"HOME": str(scratch), "TMPDIR": str(scratch), "TMP": str(scratch),
                                     "TEMP": str(scratch)}

        def new_venv() -> None:
            if minor == here:
                subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, capture_output=True,
                               encoding="utf-8", errors="replace", timeout=120)
            else:
                # uv fetches a managed interpreter once into the cache dir (HOME is / in the image, not
                # writable); --seed puts pip in the venv so the install below is the same either way.
                proc_run([_uv(), "venv", "--seed", "--python", minor, str(venv)], check=True,
                         capture_output=True, text=True, timeout=VENV_BUILD_TIMEOUT_S,
                         env=child_env(UV_PYTHON_INSTALL_DIR=str(uv_pythons),
                                       # this build's own, removed with it: uv's cache can't be trimmed file by
                                       # file as pip's is, and all it saves here is fetching pip for --seed
                                       UV_CACHE_DIR=str(scratch / "uv-cache"),
                                       UV_PYTHON_DOWNLOADS="automatic", UV_NO_CONFIG="1", **own))

        locked = venv  # the env this lock is for: the fallback below names another, and removes that one itself
        wire_token = tripwire.set_active(build_wire)
        try:
            new_venv()
            # pip runs a package's build code (an sdist's setup.py) and the patch picks the packages: confined
            # to the venv and temp, it can't read the tree or the host to send them anywhere.
            # Its config is off: a pip.conf under the (unreadable) HOME would fail the run, and one there
            # mustn't redirect the index either.
            # Its pip cache is this build's own, in scratch and removed with it: nothing an install that ran
            # build code wrote is there for another build to install from. Only the CPU step below, which runs
            # no build code and reads one fixed index, uses the cache the builds share.
            pip_cache = scratch / "pip-cache"
            shared_cache = cache_dir / validate_cache.PIP_CACHE
            pip = [str(python), "-m", "pip", "install", "-q", "--disable-pip-version-check"]
            install, why = netns.install_wrap([*pip, "-r", str(reqs)], rw=[venv, scratch], ro=[reqs, uv_pythons])
            if not install:
                shutil.rmtree(venv, ignore_errors=True)
                return None, why
            # pip's default cache is under HOME, which is / (unwritable) for the container's uid.
            pip_env = child_env(PIP_CACHE_DIR=str(pip_cache), PIP_CONFIG_FILE=os.devnull, **own)
            if cpu_pins:
                # First, and only these wheels: the CPU index also carries copies of other projects (numpy,
                # requests, setuptools), so it is never an extra index for the install below. That install finds
                # the pinned version already there and adds its dependencies from the usual index.
                first, _ = netns.install_wrap(
                    [*pip, "--no-deps", "--only-binary", ":all:", "--index-url", TORCH_CPU_INDEX, *cpu_pins],
                    rw=[venv, shared_cache, scratch], ro=[uv_pythons])
                shared_cache.mkdir(exist_ok=True)
                only_cpu = {k: v for k, v in pip_env.items() if k not in ("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL")}
                only_cpu["PIP_CACHE_DIR"] = str(shared_cache)
                try:
                    proc_run(first, check=True, capture_output=True, text=True, timeout=VENV_BUILD_TIMEOUT_S,
                             env=only_cpu)
                except subprocess.CalledProcessError as exc:
                    # no CPU build of that version for this interpreter: the usual build, as before
                    logger.warning("no CPU build of %s for %s; installing the default builds: %s",
                                   ", ".join(cpu_pins), venv.name, (exc.stderr or "").strip()[-300:])
            proc_run(install, check=True, capture_output=True, text=True, timeout=VENV_BUILD_TIMEOUT_S, env=pip_env)
            if cuda_built := usual_torch_companions(venv, cpu_pins):
                # Another package brought a torch package the project doesn't name, in PyPI's build, which doesn't
                # import beside a CPU torch. The env is built again as it was before the CPU step existed.
                logger.warning("%s: %s came from the usual index beside a CPU torch; building with the default "
                               "builds instead", venv.name, ", ".join(cuda_built))
                shutil.rmtree(venv)
                # That rebuild has no CPU step, so it is the env the same lines build with no torch-cpu line.
                # Marking the CPU-keyed directory ready would hand a CUDA torch to every later caller of that key.
                validate_cache._building(venv).unlink(missing_ok=True)
                key = hashlib.sha256("\n".join([interp, *sorted(lines)]).encode()).hexdigest()[:16]
                venv = cache_dir / f"{validate_cache.ENV_PREFIX}-{key}"
                python = venv / "bin" / "python"
                # cpu_pins is non-empty on this path, so this lock is not the one already held.
                with open(cache_dir / f".{venv.name}.lock", "w") as plain_lock, _removed_on_failure(venv):
                    fcntl.flock(plain_lock, fcntl.LOCK_EX)
                    starts = _interpreter_starts(python) if validate_cache.is_ready(venv) else False
                    if starts:
                        pass  # already the env these lines build without the CPU step
                    elif starts is None:
                        return None, (
                            f"the cached test env {venv.name} could not be checked on this host just now, so it was "
                            "neither used nor removed; try again")
                    else:
                        # The install above ran build code with scratch writable (its HOME, temp, pip cache and uv's
                        # cache). The second install, and the unconfined step that makes its venv, start from an
                        # empty one.
                        if not validate_cache.remove_scratch(scratch):
                            raise OSError(f"the scratch directory of the test env {venv.name} could not be emptied")
                        scratch.mkdir(mode=0o700)
                        if build_wire:
                            build_wire.plant()
                        validate_cache.begin_build(venv)
                        shutil.rmtree(venv, ignore_errors=True)
                        if os.path.lexists(venv):
                            return None, (
                                f"the test env {venv.name} left by an earlier build could not be removed, so no env "
                                "was built over it; remove it by hand")
                        new_venv()
                        pip = [str(python), "-m", "pip", "install", "-q", "--disable-pip-version-check"]
                        install, why = netns.install_wrap(
                            [*pip, "-r", str(reqs)], rw=[venv, scratch], ro=[reqs, uv_pythons])
                        if not install:
                            shutil.rmtree(venv, ignore_errors=True)
                            return None, why
                        proc_run(install, check=True, capture_output=True, text=True,
                                 timeout=VENV_BUILD_TIMEOUT_S, env=pip_env)
                        validate_cache.mark_ready(venv, key)
            else:
                validate_cache.mark_ready(venv, key)
        except subprocess.CalledProcessError as exc:
            shutil.rmtree(locked, ignore_errors=True)
            return None, (without_passed_retries(exc.stderr or exc.stdout or "").strip()[-800:] or str(exc))
        except (subprocess.TimeoutExpired, OSError) as exc:
            shutil.rmtree(locked, ignore_errors=True)
            return None, str(exc)
        finally:
            tripwire.reset_active(wire_token)
            validate_cache.remove_scratch(scratch)
        logger.info("built test venv %s for %s", venv.name, root)
        if ephemeral:
            validate_result_cache.note_ephemeral_env()
        else:
            validate_cache.evict_in_background(cache_dir)
            validate_result_cache.note_env(python)
        return python, ""


# `pytest ... -n auto`, `-n4`, `--numprocesses=8`: a repo whose CI runs its suite split across pytest-xdist workers.
_CI_PARALLEL_RE = re.compile(r"\bpytest\b[^\n#]*\s(?:-n[ =]?|--numprocesses[ =])(?:auto|logical|[1-9]\d*)\b")


# The repo validate_patch_tree is testing, by its name in our config: whether its suite may be split goes by that.
VALIDATED_REPO: ContextVar[str] = ContextVar("validated_repo", default="")


def parallel_args(root: Path, python: Path) -> list[str]:
    """The pytest options that split *root*'s suite across ``validate.test_workers`` workers, or none.

    Only a repo named in ``validate.split_repos`` is split, which says what a split costs in verdicts. Its own CI must
    run pytest with ``-n`` too, since nothing else says its tests can share a machine (one that leans on another test's
    leftovers would fail here and pass there), and its test env must hold pytest-xdist. The count is ours, not CI's
    ``auto``: several validations share this host. A failure of a split run is judged by runs in one process
    (:func:`_against_base`)."""
    workers = validate_result_cache.split_workers(VALIDATED_REPO.get())
    if not workers or not any(_CI_PARALLEL_RE.search(text) for text in _install_lines(root)):
        return []
    if not any((python.parent.parent / "lib").glob("python*/site-packages/xdist/__init__.py")):
        return []
    return ["-n", str(workers)]


# What a run of a split suite's tests in one process is given instead (_run_project_tests). It never stops early
# (``-x`` in the repo's own options): a test it didn't reach would read as one that passed.
_IN_ONE_PROCESS = ["-n", "0", "--continue-on-collection-errors", "--maxfail=0"]

# pytest-xdist's workers collected different tests (an id made from a set's order, a time or a random value): it
# reports a worker as the failed test and runs none.
_WORKERS_DISAGREE_RE = re.compile(r"^ERROR gw\d+ - Different tests", re.M)


def _lint_files(tree: Path, files: list[str], timeout_s: int) -> ValidationResult:
    """Fatal-only lint of the changed files: ruff when installed, else a compile check.

    A file name from the patch must never be read as an option (``--fix``, ``--config=...``) or as
    py_compile's ``-`` (stdin), so one that starts with ``-`` is passed as ``./<name>``."""
    if not files:  # ruff with no paths lints the whole tree; py_compile with none can read stdin
        return ValidationResult(passed=True, tool="lint_only", duration_ms=0, errors=[],
                                raw_output="no files to lint")
    files = [f"./{f}" if f.startswith("-") else f for f in files]
    if shutil.which("ruff"):
        return _exec(["ruff", "check", "--isolated", "--no-cache", "--select", _RUFF_SELECT, *files],
                     cwd=tree, tool="lint_only", timeout_s=timeout_s)
    import sys

    return _exec([sys.executable, "-m", "py_compile", *files], cwd=tree, tool="lint_only", timeout_s=timeout_s)


def _run_project_tests(root: Path, python: Path, timeout_s: int,
                       only: list[str] | None = None, *, serial: bool = False) -> tuple[str, ValidationResult]:
    """Run *root*'s tests. Returns ``(outcome, result)``: ``ran``, ``no_tests``, ``env_gap`` or ``no_network``.

    ``env_gap``: collection failed on a missing module, so the env, not the patch, is the
    problem (a dependency the project doesn't declare, such as torch from a base image).
    ``no_network``: the tests didn't run, because they couldn't be cut off from the network
    (:mod:`auditor.netns`); ``skipped_reason`` says why. Never a pass or a failure.
    *only* limits the run to those test ids (a rerun of suspected flakes), and such a run is never split across
    workers; *serial* keeps a whole run in one process too. A split run whose workers collected different tests ran
    none of them, so the suite is run again in one process, unless a module is missing too: that is an ``env_gap``."""
    net = netns.plan_for(root)
    if net.skip:
        return "no_network", ValidationResult(passed=False, tool="pytest", duration_ms=0, errors=[],
                                              raw_output=net.skip, skipped_reason=net.skip)

    paths = [str(root / "src")] if (root / "src").is_dir() else []
    env = child_env(PYTHONPATH=os.pathsep.join([*paths, str(root)]), PYTHONDONTWRITEBYTECODE="1")
    if not validate_cache.touch_venv(python):  # in use again: eviction must not take it mid-run
        # An env problem, not the patch's: never a test result in either direction (#291).
        return "env_gap", ValidationResult(passed=False, tool="pytest", duration_ms=0,
                                           errors=[validate_cache.ENV_GONE],
                                           raw_output=f"ImportError: cannot run tests: {validate_cache.ENV_GONE}")
    t0 = time.monotonic()
    # a rerun of suspects stays serial: it tells a flake from a failure. ``-n 0`` says so over a ``-n`` in the repo's
    # own pytest options (addopts), and only a suite we split is known to take the option. A test file that can't be
    # loaded stops none of the others in a split run, so it mustn't here: a run that stopped there clears no test.
    split = parallel_args(root, python)
    in_one = _IN_ONE_PROCESS if split else []
    if only or serial:
        split = []

    def suite(args: list[str], limit_s: float) -> subprocess.CompletedProcess:
        return proc_run(net.wrap([str(python), "-m", "pytest", "-q", "--tb=short", "-rsfE", "-p", "no:cacheprovider",
                                  *args]),
                        cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=limit_s)

    try:
        proc = suite([*in_one, "--", *only] if only else split or in_one, timeout_s)
        if (split and _WORKERS_DISAGREE_RE.search(proc.stdout)  # both within the one run's limit
                and not _ENV_GAP_RE.search(_SKIP_RE.sub("", proc.stdout) + proc.stderr)):
            proc = suite(in_one, max(1.0, timeout_s - (time.monotonic() - t0)))
    except subprocess.TimeoutExpired:
        return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=int((time.monotonic() - t0) * 1000),
                                       errors=[f"tests timed out after {timeout_s}s"], raw_output="", timed_out=True)
    except OSError as exc:  # the env's interpreter is gone or broken: an env problem, not the patch's
        return "env_gap", ValidationResult(passed=False, tool="pytest", duration_ms=0, errors=[public_error(exc)],
                                           raw_output=f"ImportError: cannot run tests: {public_error(exc)}")
    if why := netns.setup_failed(proc.returncode, proc.stderr):
        reason = f"network isolation failed, so the tests didn't run: {why}"
        return "no_network", ValidationResult(passed=False, tool="pytest", duration_ms=0, errors=[],
                                              raw_output=reason, skipped_reason=reason)
    counts = pytest_counts(proc.stdout)
    # Counted, then dropped: a skip reason ("No module named …") must not read as an env gap or crowd out a failure.
    stdout = _SKIP_RE.sub("", proc.stdout)
    full = stdout + proc.stderr
    out = full[-_OUTPUT_LIMIT:]
    # pytest reports failures (tracebacks, the -rfE summary) on stdout; stderr is often just noise
    error = stdout.strip()[-1000:] or proc.stderr.strip()[-1000:]
    res = ValidationResult(passed=proc.returncode == 0, tool="pytest",
                           duration_ms=int((time.monotonic() - t0) * 1000),
                           errors=[] if proc.returncode == 0 else [error],
                           raw_output=out, tests=counts)
    if net.isolate and proc.returncode not in (0, 5) and netns.NETWORK_FAILURE_RE.search(full):
        res.skipped_reason = netns.NEEDS_NETWORK  # a failure still, unless the base fails the same way
    if proc.returncode == 5:  # pytest: no tests collected
        return "no_tests", res
    # only collection errors, at least one from a missing module, and no test ran at all. Judged on
    # the whole output: the first ModuleNotFoundError can fall outside the stored tail.
    if proc.returncode != 0 and _ENV_GAP_RE.search(full) and not _RESULT_COUNTS_RE.search(full):
        # from the whole output too, for the reason a person reads (_env_gap_cause)
        res.tests = {**counts, "missing_modules": list(dict.fromkeys(_MISSING_MODULE_RE.findall(full)))}
        return "env_gap", res
    return "ran", res


_VERSION_STUB = (
    "# Stub written by ai-code-auditor validate_patch: the real file is generated at build time.\n"
    "__version__ = version = \"0.0.0+validate\"\n"
    "__version_tuple__ = version_tuple = (0, 0, 0, \"validate\")\n"
)


def stub_version_files(root: Path) -> list[str]:
    """Write a stub for each build-generated version module *root*'s pyproject declares but lacks.

    hatch-vcs (``[tool.hatch.build.hooks.vcs] version-file``) and setuptools-scm (``version_file`` /
    ``write_to``) write that module at build time and it is gitignored, so a clean tree lacks it
    and any ``from pkg._version import ...`` fails, pushing validation to lint-only. Paths outside
    *root* are ignored. The project's own ``.dist-info`` is stubbed too (:func:`_stub_dist_info`).
    Returns the paths written, relative to *root*."""
    import tomllib

    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    tool = _table(data.get("tool"))
    hooks = _table(_table(_table(tool.get("hatch")).get("build")).get("hooks"))
    scm = _table(tool.get("setuptools_scm"))
    wanted = [_table(hooks.get("vcs")).get("version-file"), scm.get("version_file"), scm.get("write_to")]
    written: list[str] = []
    for rel in dict.fromkeys(w for w in wanted if isinstance(w, str) and w.endswith(".py")):
        try:
            target = safe_join(root, rel, label="version stub")
        except PathRefused:
            continue
        if target.exists():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_VERSION_STUB, encoding="utf-8")
        except OSError:
            continue
        written.append(rel)
    if (info := _stub_dist_info(root, data)) is not None:
        written.append(info)
    return written


_STUB_INSTALLER = "ai-code-auditor-validate\n"


def _validator_stub(path: Path) -> bool:
    """A ``*.dist-info`` this validator wrote. A tree that ships its own (pip's RECORD, or any other
    INSTALLER) is left alone. A stub from a run before the tag existed is only METADATA and entry points."""
    if not path.is_dir():
        return False
    installer_path = path / "INSTALLER"
    # Existence, not decoded text: an empty or unreadable INSTALLER is still someone else's tree.
    # The METADATA-only fallback is only for a stub from before the tag, which has no INSTALLER at all.
    if installer_path.exists():
        try:
            return installer_path.read_text(encoding="utf-8") == _STUB_INSTALLER
        except (OSError, UnicodeDecodeError):
            return False
    if (path / "RECORD").exists() or (path / "WHEEL").exists():
        return False
    return (path / "METADATA").is_file()


def _stub_dist_info(root: Path, data: dict) -> str | None:
    """Metadata for *root*'s project, so ``importlib.metadata`` finds it as CI's install would.

    The venv never installs the project (tests import the tree through PYTHONPATH), so a test that
    reads its own installed version or entry points failed only here: argus-cortex's health body
    reported ``0.0.0+unknown``. *root* is on PYTHONPATH, where importlib looks for ``*.dist-info``.
    A stub this validator wrote is rewritten when the project's name, version or entry points change;
    one the tree ships is left in place."""
    project = _table(data.get("project"))
    name = project.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return None
    version = project.get("version")
    # the repo's own text names a directory: a "/" or ".." in it would put the stub outside *root*
    if not isinstance(version, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+!_-]*", version) or ".." in version:
        version = "0.0.0+validate"
    info = root / f"{canonicalize_name(name).replace('-', '_')}-{version}.dist-info"
    found = list(root.glob("*.dist-info"))
    if any(not _validator_stub(p) for p in found):
        return None
    groups = {"console_scripts": _table(project.get("scripts")), "gui_scripts": _table(project.get("gui-scripts")),
              **{g: _table(eps) for g, eps in _table(project.get("entry-points")).items()}}
    entry_points = "".join(f"[{g}]\n" + "".join(f"{k} = {v}\n" for k, v in eps.items()) + "\n"
                           for g, eps in groups.items() if eps)
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    try:
        current_ep = (info / "entry_points.txt").read_text(encoding="utf-8") if info.is_dir() else None
        current_md = (info / "METADATA").read_text(encoding="utf-8") if info.is_dir() else None
    except (OSError, UnicodeDecodeError):
        current_ep = current_md = None
    same = (found == [info] and current_md == metadata
            and (current_ep or "") == entry_points
            and (info / "INSTALLER").is_file())
    if same:
        return None
    try:
        for old in found:
            shutil.rmtree(old)
        info.mkdir()
        (info / "METADATA").write_text(metadata, encoding="utf-8")
        (info / "INSTALLER").write_text(_STUB_INSTALLER, encoding="utf-8")
        if entry_points:
            (info / "entry_points.txt").write_text(entry_points, encoding="utf-8")
    except OSError:
        return None
    return info.name


_COUNT_RE = re.compile(r"\b(\d+) (passed|failed|skipped|xfailed|xpassed|errors?)\b")
_SKIP_RE = re.compile(r"^SKIPPED \[(\d+)\] (\S+?)(?::\d+)?: (.*)\n?", re.M)
_TOP_SKIPS = 10


def _summary_line(output: str) -> str:
    """pytest's final summary line (``3 failed, 1 passed in 2.01s``) in *output*, or "". A line without a count is not
    it: what a run prints after the summary, its stderr included, can say ``in 0.2s`` too."""
    return next((ln for ln in reversed(output.splitlines())
                 if re.search(r"\bin [\d.]+s\b", ln) and _COUNT_RE.search(ln)), "")


def pytest_counts(output: str) -> dict[str, Any]:
    """What pytest's final summary line counts, and what the run skipped, by reason and by test file
    (``-rs``). {} when the output has no summary line: unknown, never zero."""
    last = _summary_line(output)
    if not last:
        return {}
    out: dict[str, Any] = {k: 0 for k in ("passed", "failed", "skipped", "xfailed", "xpassed", "errors")}
    for n, what in _COUNT_RE.findall(last):
        out["errors" if what.startswith("error") else what] += int(n)
    reasons: Counter[str] = Counter()
    files: Counter[str] = Counter()
    for n, path, reason in _SKIP_RE.findall(output):
        reasons[reason.strip()[:120]] += int(n)
        files[path] += int(n)
    out["skip_reasons"] = dict(reasons.most_common(_TOP_SKIPS))
    out["skipped_files"] = dict(files.most_common(_TOP_SKIPS))
    return out


def merge_counts(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """One record for several runs. A run whose counts are unknown makes the whole record ``partial``."""
    known = [p for p in parts if p]
    # No runs at all is a true empty result. Runs that all lack a summary are unknown, not zero:
    # returning {} here hid that, and a caller can read a missing record as zero passed/failed/skipped.
    if not parts:
        return {}
    out: dict[str, Any] = {k: sum(p[k] for p in known)
                           for k in ("passed", "failed", "skipped", "xfailed", "xpassed", "errors")}
    for k in ("skip_reasons", "skipped_files"):
        total: Counter[str] = Counter()
        for p in known:
            total.update(p[k])
        out[k] = dict(total.most_common(_TOP_SKIPS))
    if len(known) < len(parts) or any(p.get("partial") for p in known):
        out["partial"] = True
    return out


def _failure_lines(output: str) -> list[str]:
    """The test id of each failure or error line in pytest's short summary, one entry per line."""
    return [a or b for a, b in _FAILED_ID_RE.findall(output)]


def _failed_ids(output: str) -> set[str]:
    return set(_failure_lines(output))


_SUMMARY_COUNT_RE = re.compile(r"\b(\d+) (failed|errors?)\b")


def _reported_failures(output: str) -> int:
    """Failed plus errored tests on pytest's final summary line (``3 failed, 1 error in 2s``), 0 if none."""
    return sum(int(n) for n, _ in _SUMMARY_COUNT_RE.findall(_summary_line(output)))


def _has_project(root: Path) -> bool:
    """A project marker, or a ``tests/`` dir that holds Python. argus-halo's root ``tests/`` has only shell and
    Terraform tests: read as a marker, it made the whole repo one project with no dependencies, so the loose
    ``scripts/test_*.py`` ran there without the packages their imports name, and couldn't import yaml."""
    if any((root / m).exists() for m in _PROJECT_MARKERS):
        return True
    tests = root / "tests"
    return tests.is_dir() and next(tests.rglob("*.py"), None) is not None


# Files that say how a root's tests run together: a project marker, or pytest's own config.
_TESTS_TOGETHER = (*_PROJECT_MARKERS, "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "conftest.py")


def tests_only_project(root: Path) -> bool:
    """A project only through its ``tests/`` dir: no project marker and no pytest config (argus-ci,
    argus-halo). Nothing says how its tests run together, and argus-ci's can't: each tool's directory has its
    own ``check.py`` that its tests import by that name, so in one interpreter the first one imported wins. Its
    CI runs each directory on its own, and so does validate_patch (:func:`project_test_groups`, #839)."""
    return _has_project(root) and not any((root / m).exists() for m in _TESTS_TOGETHER)


# Directories whose files are never a project's tests: test data, installed packages, caches. The test-env
# report skips the same ones.
TEST_DATA_DIRS = frozenset({"fixtures", "testdata", "node_modules", ".git", ".venv", "venv", "__pycache__",
                            "site-packages", ".tox"})


def project_test_groups(root: Path) -> dict[str, list[str]]:
    """Every test file of a :func:`tests_only_project`, grouped by directory as :func:`loose_tests` groups them.
    Files under test data (argus-ci's ``suite-rules/fixtures/*/tests/test_cli.py`` imports a package only its
    sample project has) and files of a nested project (argus-halo's ``scripts/``) are left out. Neither kind of
    directory is walked into."""
    root = root.resolve()
    groups: dict[str, list[str]] = {}
    for d, dirs, files in os.walk(root):
        here = Path(d)
        dirs[:] = sorted(n for n in dirs if n not in TEST_DATA_DIRS and not _has_project(here / n))
        tests = sorted(n for n in files if _LOOSE_TEST_RE.match(n) and (here / n).is_file())
        if tests:
            rel = here.relative_to(root)
            groups[str(rel)] = [str(rel / n) for n in tests]
    return dict(sorted(groups.items()))


def _docs_or_config_only(changed: list[str]) -> bool:
    from auditor.change_kinds import classify_changes

    ch = classify_changes(changed)
    return bool(changed) and not ch["code"] and not ch["tests"]


def validate_patch_tree(
    repo: RepoConfig, tree: Path, changed: list[str], *, timeout_s: int = 120, cache_dir: Path | None = None,
    base_tree: "Callable[[], Path | None] | None" = None, node_cache_dir: Path | None = None,
    base_runs: BaseRuns | None = None,
) -> ValidationResult:
    """Validate a patched clean *tree*: Python projects and npm projects the patch touches.

    Python: lint the changed .py files, then test each touched project. Passes when lint passes
    and every project whose tests ran passed; when no tests could run (none exist, the env failed
    to build, or a module was missing), the lint result stands (``lint_only``) with a note saying why.
    When one touched project's tests ran and another's didn't, the tool is ``pytest+lint_only``: the
    evidence bar (``evidence.tests_ran``) doesn't take the one run as covering the other project.

    TypeScript/JavaScript (:mod:`auditor.validate_node`): each touched npm project runs its
    typecheck, lint, ``*:check`` and test scripts. A changed TS/JS file that got no check at all
    (npm missing, install failed, no package.json) makes the result *skipped*, never passed, so a
    pack isn't resolved on the strength of checks that never looked at it.

    ``tool`` names what ran, joined with ``+`` for a mixed patch (``pytest+npm_checks``).
    Patches with neither go to :func:`validate_repo` for the repo's own language, and a failure there is
    judged against the base tree too (:func:`_whole_against_base`).

    *base_tree* returns the same tree without the patch (built on demand). When a test or check
    fails, it runs there too, and only failures the patch introduced count. *base_runs* keeps a Python
    project's complete base run per commit and test env (:mod:`auditor.validate_base_cache`), so a later patch
    on the same commit reruns only its own suspect failures there instead of the whole suite."""
    from auditor import validate_node

    py = sorted({f for f in changed if f.endswith(".py") and tree_file(tree, f)})
    # A .py file the patch deletes or renames away still picks its project's tests: a removed
    # module breaks whatever imports it. Only files that exist are linted.
    py_projects = sorted({f for f in changed if f.endswith(".py")})
    js = validate_node.node_files(tree, changed)
    if not py_projects and not js and _detect_language(tree) == "node" and (tree / "package.json").is_file():
        # A config, workflow or docs patch in a Node repo: validate_repo's `npm test` installs nothing, so it failed
        # on "vitest: not found" whatever the patch changed. Check the root project the way a JS patch is.
        js = ["package.json"]
    if not py_projects and not js:  # a patch that only deletes .py files still tests their projects
        whole = validate_repo(repo, path_override=tree, timeout_s=timeout_s)
        if whole.tool == "pytest":
            # the repo's own pytest: no test env is built, so it ran on this image's interpreter whatever Python
            # the request chose (#1484), and the request is told
            import sys

            _note_other_python(f"{sys.version_info[0]}.{sys.version_info[1]}")
        if whole.skipped_reason == NO_PROJECT and _docs_or_config_only(changed):
            # The repo's projects live in subdirectories (argus-handbook's web/), so its root has nothing to run,
            # and the patch touches only docs or config there. A skip would stop the evidence bar before its
            # docs/config rule (non_code); with code or tests in the patch, the skip stands.
            return ValidationResult(passed=True, tool=NOTHING_TO_RUN, duration_ms=0, errors=[],
                                    raw_output="no project at the repo root and the patch changes only docs or "
                                               "config: nothing to run")
        if whole.tool == "lint_only" and not any(f.endswith(_LINTED_SUFFIXES) for f in changed):
            # No test runner, so validate_repo linted the whole tree. The linter reads only Python files and the
            # patch changes none, so every finding is in code it leaves alone and would fail it whatever it
            # changed (#399: docs/config; #484: a UI caption). Nothing ran on the patch, so the evidence bar
            # still wants a test or a waiver for any code in it (tests_ran is false for NOTHING_TO_RUN).
            return ValidationResult(passed=True, tool=NOTHING_TO_RUN, duration_ms=0, errors=[],
                                    raw_output="no tests to run and the patch changes no Python file: a lint "
                                               "of the repo's untouched code says nothing about it")
        if not whole.passed and base_tree is not None:
            return _whole_against_base(tree, base_tree, timeout_s, whole)
        return whole
    if cache_dir is None:
        configured = os.getenv("AI_AUDIT_OUTPUT_DIR")
        output_dir = Path(configured) if configured and Path(configured).is_absolute() else Path.home() / ".cache" / "ai-code-auditor"
        cache = output_dir / "_validate_venvs"
    else:
        cache = cache_dir
    notes: list[str] = []
    ran: list[tuple[str, ValidationResult]] = []
    tools: list[str] = []
    duration = 0
    skip_reasons: list[str] = []
    lint_only: list[str] = []
    if py_projects:
        if py:
            lint = _lint_files(tree, py, timeout_s)
            if not lint.passed:
                return lint
            duration += lint.duration_ms
        py_skips: list[str] = []
        named = VALIDATED_REPO.set(repo.name)
        try:
            py_ran = _test_python_projects(tree, py_projects, cache, base_tree, timeout_s, notes, py_skips,
                                           lint_only=lint_only, base_runs=base_runs, changed=changed)
        finally:
            VALIDATED_REPO.reset(named)
        ran += py_ran
        if py_skips:
            skip_reasons.append("Python tests not run: " + "; ".join(py_skips))
        if py_ran:
            tools.append("pytest")
            if lint_only:  # another touched project got lint alone: its tests passing isn't shown by these
                tools.append("lint_only")
        elif py_skips:  # lint alone never stands in for tests that couldn't be isolated
            pass
        elif py:
            tools.append("lint_only")
        else:  # every changed .py was deleted: nothing to lint, and no tests ran either
            skip_reasons.append("Python not validated: the patch only deletes or renames .py files "
                                f"({', '.join(py_projects[:5])}) and no tests could run")
    unvalidated: list[str] = []
    if js:
        node = validate_node.validate_node_projects(
            tree, js, timeout_s=timeout_s, cache_dir=node_cache_dir or cache.parent / "_validate_node",
            base_tree=base_tree)
        ran += node.ran
        notes += node.notes
        unvalidated = node.unvalidated
        if not node.ran and not unvalidated:  # e.g. a deleted .js outside any npm project: nothing looked at it
            unvalidated = [f"no check ran on {', '.join(js[:5])}"]
        if node.ran:
            tools.append(validate_node.SYNTAX_TOOL if node.syntax_only else validate_node.TOOL)
    tool = "+".join(dict.fromkeys(tools)) or "skipped"
    duration += sum(r.duration_ms for _, r in ran)
    note = "\n".join(notes)
    tests = merge_counts([r.tests for _, r in ran if r.tool == "pytest"])
    base_failures = {lbl: lists for _, r in ran for lbl, lists in r.base_failures.items()}
    failed = [(lbl, r) for lbl, r in ran if not r.passed]
    if failed and all(r.skipped_reason == netns.NEEDS_NETWORK for _, r in failed):
        # every failure the patch is charged with reads as a test reaching for the network it doesn't have
        # here: not judged either way (#274)
        reason = "; ".join(f"{lbl}: {r.skipped_reason}" for lbl, r in failed)
        return ValidationResult(
            passed=False, tool="skipped", duration_ms=duration, errors=[e for _, r in failed for e in r.errors],
            raw_output="\n".join([reason, *(f"== {lbl}\n{r.raw_output}" for lbl, r in failed)])[-_OUTPUT_LIMIT:],
            skipped_reason=reason[:1000], tests=tests, base_failures=base_failures,
        )
    if failed:
        labels = [f"== {lbl}\n" for lbl, _ in failed]
        shares = _shares([len(r.raw_output) for _, r in failed],
                         max(_OUTPUT_LIMIT - sum(map(len, labels)) - len(failed), 0))
        return ValidationResult(
            passed=False, tool=tool, duration_ms=duration,
            errors=[e for _, r in failed for e in r.errors],
            raw_output="\n".join(f"{lbl}{_fit(r.raw_output, n) if n else ''}"
                                 for lbl, (_, r), n in zip(labels, failed, shares, strict=True))[-_OUTPUT_LIMIT:],
            tests=tests,
            base_failures=base_failures, stopped_first=any(r.stopped_first for _, r in failed),
            timed_out=any(r.timed_out for _, r in failed),
        )
    parts = []
    if py_labels := [lbl for lbl, r in ran if r.tool == "pytest"]:
        parts.append("tests passed: " + ", ".join(py_labels))
        if tests.get("skipped"):
            notes.append(f"{tests['skipped']} test(s) skipped, {tests['passed']} passed; skipped code is not covered: "
                         + "; ".join(f"{r} ({n})" for r, n in list(tests["skip_reasons"].items())[:3]))
            note = "\n".join(notes)
    if js_ran := [f"{lbl} ({r.raw_output})" if r.tool == validate_node.TOOL else lbl
                  for lbl, r in ran if r.tool != "pytest"]:
        parts.append("npm checks passed: " + ", ".join(js_ran))
    head = "; ".join(parts) or ("lint passed; no tests ran" if py else "no checks ran")
    if notes and ran:
        head += " (see notes)"
    if unvalidated:
        skip_reasons.append("TypeScript/JavaScript not validated: " + "; ".join(unvalidated))
    if skip_reasons:
        reason = "; ".join(skip_reasons)
        return ValidationResult(passed=False, tool="skipped", duration_ms=duration, errors=[],
                                raw_output="\n".join(x for x in (reason, head, note) if x)[-_OUTPUT_LIMIT:],
                                skipped_reason=reason[:1000], tests=tests, base_failures=base_failures)
    return ValidationResult(
        passed=True, tool=tool, duration_ms=duration, errors=[], tests=tests, base_failures=base_failures,
        lint_only_why=lint_only,
        raw_output="\n".join(x for x in (head, note) if x)[-_OUTPUT_LIMIT:],
    )


def _test_python_projects(
    tree: Path, py: list[str], cache: Path, base_tree: "Callable[[], Path | None] | None", timeout_s: int,
    notes: list[str], skips: list[str], *, lint_only: list[str] | None = None, base_runs: BaseRuns | None = None,
    changed: list[str] | None = None,
) -> list[tuple[str, ValidationResult]]:
    """Run the tests of each Python project *py* touches; returns (label, result) for those that ran.
    A project whose tests couldn't be cut off from the network goes on *skips*, never on *notes*: lint
    alone must not pass a patch whose tests were never run (#274). One that falls back to lint (no tests,
    its env didn't build, a module missing) is noted and goes on *lint_only* with its cause: the result then
    names ``lint_only`` beside ``pytest``, and the evidence bar doesn't read the other projects' run as
    covering it."""
    lint_only = [] if lint_only is None else lint_only
    ran: list[tuple[str, ValidationResult]] = []
    all_changed = changed if changed is not None else py
    for root in sorted({project_root(tree, f) for f in py}):
        label = str(root.relative_to(tree.resolve())) if root != tree.resolve() else "."
        if not _has_project(root):
            mine = [str((tree / f).resolve().relative_to(root)) for f in py if project_root(tree, f) == root]
            groups = loose_tests(root, mine)
            if not groups:
                notes.append(f"{label}: no project (pyproject, setup.py, requirements or tests/) and no "
                             f"test_*.py beside {', '.join(mine)}; lint only")
                lint_only.append(f"{label}: no project and no test_*.py beside the code")
                continue
            ran += _test_loose(root, tree, groups, cache, base_tree, timeout_s, notes, skips, lint_only, py, base_runs,
                               all_changed=all_changed)
            continue
        if tests_only_project(root):
            if not (groups := project_test_groups(root)):
                notes.append(f"{label}: no test_*.py in its tests/ or beside its code, lint only")
                lint_only.append(f"{label}: no test_*.py in its tests/ or beside its code")
                continue
            ran += _test_loose(root, tree, groups, cache, base_tree, timeout_s, notes, skips, lint_only, py, base_runs,
                               every_dir=True, all_changed=all_changed)
            continue
        if skip := netns.plan_for(root).skip:  # the tests couldn't run isolated: don't build their env either
            skips.append(f"{label}: {skip}")
            continue
        untrusted = has_untrusted_deps(root, tree, all_changed, base_tree)
        with ephemeral_venv_cache() if untrusted else contextlib.nullcontext(cache) as env_cache:
            python, err = ensure_test_venv(root, env_cache)
            if python is None:
                notes.append(f"{label}: test env did not build, lint only: {err[:300]}")
                lint_only.append(f"{label}: {_ENV_NOT_BUILT}{public_cause(err)}")
                continue
            stubbed = stub_version_files(root)
            if stubbed:
                notes.append(f"{label}: wrote a stub for the build-generated {', '.join(stubbed)}")
            if refused := _refused_first(root, tree, base_tree, python, timeout_s, label):
                ran.append((label, refused))
                continue
            outcome, res = _run_project_tests(root, python, timeout_s)
            if outcome == "no_network":
                skips.append(f"{label}: {res.skipped_reason}")
            elif outcome == "no_tests":
                notes.append(f"{label}: no tests collected, lint only")
                lint_only.append(f"{label}: no tests collected")
            elif outcome == "env_gap":
                notes.append(f"{label}: tests need a module the env lacks, lint only: {_env_gap_line(res)}")
                lint_only.append(f"{label}: {_env_gap_cause(res, root, tree, py)}")
            elif not res.passed and base_tree is not None:
                res = _against_base(root, tree, base_tree, python, timeout_s, res, label, notes,
                                    kept=None if untrusted else base_runs)
                ran.append((label, res))
            else:
                ran.append((label, res))
            if outcome != "no_network" and (net_note := netns.plan_for(root).note):
                notes.append(f"{label}: {net_note}")
    return ran


def first_tests(root: Path) -> list[str]:
    """The test files of the validated repo that ``validate.first_tests`` names and *root* has."""
    from auditor import limits

    named = (entry.partition(":") for entry in limits.words("validate.first_tests"))
    return [path for repo, _, path in named if repo == VALIDATED_REPO.get() and tree_file(root, path)]


_FIRST_TESTS_S = 60  # the most one run of them may take: they are there to be quick


def _refused_first(root: Path, tree: Path, base_tree: "Callable[[], Path | None] | None", python: Path,
                   timeout_s: int, label: str) -> ValidationResult | None:
    """The failed result of the :func:`first_tests` when the patch breaks one, else None: run the whole suite.

    It only ever refuses. The patch must be named as what broke the test (:func:`_against_base`: the base passes it,
    and it fails again on a second run), so a guard already red on the base, a flake, a timeout or a run that can't be
    compared goes on to the whole suite. A refusal is marked ``stopped_first``: it says nothing of the suite's length."""
    first = first_tests(root)
    if not first or base_tree is None:
        return None
    limit = min(timeout_s, _FIRST_TESTS_S)
    outcome, res = _run_project_tests(root, python, limit, only=first)
    if outcome != "ran" or res.passed:
        return None
    judged = _against_base(root, tree, base_tree, python, limit, res, label, [], only=first, finished=True)
    if judged.passed or not judged.raw_output.startswith(_NEW_FAILURES):
        return None
    judged.stopped_first = True
    # among the errors: a failed result carries no notes, and without this a refusal reads as the whole list of failures
    judged.errors = [f"{label}: stopped at {', '.join(first)}, which this patch breaks; the rest of the suite was not "
                     "run, so there may be more failures", *judged.errors]
    return judged


def _test_loose(
    root: Path, tree: Path, groups: dict[str, list[str]], cache: Path,
    base_tree: Callable[[], Path | None] | None, timeout_s: int, notes: list[str], skips: list[str],
    lint_only: list[str], changed: list[str], base_runs: BaseRuns | None = None, *, every_dir: bool = False,
    all_changed: list[str] | None = None,
) -> list[tuple[str, ValidationResult]]:
    """Run a markerless root's loose tests (#102), one pytest run per directory so one file that
    fails to collect doesn't stop the rest. They run from *root*, as the repo's CI runs them.

    *every_dir*: *groups* is every directory of a :func:`tests_only_project`, not just the ones the patch
    touches. A directory there whose ``test_*.py`` holds no tests (a helpers module) lost no coverage: it is
    noted, never put on *lint_only*, or one such file would mark every patch to the repo lint only (#839)."""
    ran: list[tuple[str, ValidationResult]] = []
    if skip := netns.plan_for(root).skip:  # the tests couldn't run isolated: don't build their env either
        skips += [f"{d if root == tree.resolve() else f'{_label(root, tree)}/{d}'}: {skip}" for d in groups]
        return ran
    all_tests = [t for ts in groups.values() for t in ts]
    extra = loose_test_deps(root, all_tests)
    untrusted = has_untrusted_deps(
        root, tree, all_changed if all_changed is not None else changed, base_tree, extra=extra, loose_files=all_tests,
    )
    with ephemeral_venv_cache() if untrusted else contextlib.nullcontext(cache) as env_cache:
        python, err = ensure_test_venv(root, env_cache, extra)
        if python is None:
            notes.append(f"{_label(root, tree)}: test env did not build, lint only: {err[:300]}")
            lint_only += [f"{d if root == tree.resolve() else f'{_label(root, tree)}/{d}'}: {_ENV_NOT_BUILT}{public_cause(err)}"
                          for d in groups]
            return ran
        for d, tests in groups.items():
            label = d if root == tree.resolve() else f"{_label(root, tree)}/{d}"
            outcome, res = _run_project_tests(root, python, timeout_s, only=tests)
            if outcome == "no_network":
                skips.append(f"{label}: {res.skipped_reason}")
            elif outcome == "no_tests" and every_dir:
                notes.append(f"{label}: no tests collected from {', '.join(tests)}")
            elif outcome == "no_tests":
                notes.append(f"{label}: no tests collected from {', '.join(tests)}, lint only")
                lint_only.append(f"{label}: no tests collected")
            elif outcome == "env_gap":
                notes.append(f"{label}: tests need a module the env lacks, lint only: {_env_gap_line(res)}")
                lint_only.append(f"{label}: {_env_gap_cause(res, root, tree, changed)}")
            else:
                if not res.passed and base_tree is not None:
                    res = _against_base(root, tree, base_tree, python, timeout_s, res, label, notes, only=tests,
                                        kept=None if untrusted else base_runs)
                ran.append((label, res))
        if ran and (net_note := netns.plan_for(root).note):
            notes.append(f"{_label(root, tree)}: {net_note}")
    return ran


def _label(root: Path, tree: Path) -> str:
    return str(root.relative_to(tree.resolve())) if root != tree.resolve() else "."


_ENV_NOT_BUILT = "the test env did not build"
_MISSING_MODULE_RE = re.compile(r"No module named '([\w.]+)'")


def _tree_path(tree: Path, rel: str | Path) -> Path | None:
    try:
        return safe_join(tree, rel, allow_root=True, label="changed file")
    except PathRefused:
        return None


def _env_gap_cause(res: ValidationResult, root: Path, tree: Path, changed: list[str]) -> str:
    """Why an ``env_gap`` run loaded no tests: what the env lacks, or a module of the repo's own the patch broke.
    Module names and fixed text only: pytest's ImportError line and an OSError can hold this host's paths."""
    if validate_cache.ENV_GONE in res.errors:
        return "the cached test env was evicted mid-run; validate again"
    if "missing_modules" not in res.tests:  # pytest never started
        return "the test env's interpreter did not start"
    names = res.tests["missing_modules"]
    if not names:
        return "the tests failed at import, not on a missing module"
    here = root.relative_to(tree.resolve())
    removed = []  # this project's modules the patch took away, as imported from its root or src/
    for f in changed:
        target = _tree_path(tree, f)
        if target is None or target.is_file():
            continue
        p = Path(f)
        if p.is_relative_to(here):
            parts = p.relative_to(here).with_suffix("").parts
            removed.append("." + ".".join(parts) + ".")
            if parts[0] == "src":
                removed.append("." + ".".join(parts[1:]) + ".")
            # a package gone whole from beside the tests, whose folder pytest puts on the path (tests/helpers/)
            gone = _tree_path(tree, p.parent)
            if gone is None:
                continue
            while not gone.parent.exists():
                gone = gone.parent
            if not gone.exists() and p.name != "__init__.py" and not is_test_file(p.name) and any(gone.parent.glob("test_*.py")):
                removed.append(f".{gone.name}.")
    own: list[str] = []
    unsure: list[str] = []
    lacks: list[str] = []
    for n in names:
        if any(r.startswith(f".{n}.") or r.endswith(f".{n}.") for r in removed):
            own.append(n)
        else:
            {"own": own, "folder": unsure, "": lacks}[_in_project(root, n.split(".")[0])].append(n)
    return "; ".join(text for found, text in (
        (lacks, f"the env lacks {_listed(lacks)}"),
        (own, f"the tests can't load {_listed(own)} (repo code, by name)"),
        (unsure, f"the tests can't load {_listed(unsure)}: either a dependency is missing, or a file in the repo's "
                 "folder of that name"),
    ) if found)


def _in_project(root: Path, top: str) -> str:
    """``own`` when *top* is the repo's module or package where the tests' path looks (*root* and its ``src``).
    ``folder`` for a folder with no ``__init__.py``: it may be the repo's namespace package, or only share the name of
    a missing dependency, which it then stands in for (``alembic/`` with alembic not installed)."""
    try:
        for d in (root, root / "src"):
            if (d / f"{top}.py").is_file() or (d / top / "__init__.py").is_file():
                return "own"
        return "folder" if any((d / top).is_dir() for d in (root, root / "src")) else ""
    except OSError:  # a name no file can have (too long)
        return ""


def _listed(names: list[str]) -> str:
    return ", ".join(n[:80] for n in names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def _env_gap_line(res: ValidationResult) -> str:
    m = _ENV_GAP_RE.search(res.raw_output)
    return next((ln for ln in res.raw_output.splitlines() if m and m.group(1) in ln), "").strip()[:200]


def _test_files(root: Path, ids: list[str] | set[str]) -> list[str]:
    """The files under *root* that hold the tests *ids*."""
    return [f for f in sorted({i.partition("::")[0] for i in ids}) if tree_file(root, f)]


_NEW_FAILURES = "new failures from this patch: "


# The lines a failing run opens with that say what the patch broke: pytest's, and npm's ("-- web npm run typecheck",
# then "new typecheck errors from this patch: ...").
_VERDICT_RE = re.compile(r"(?:(?:-- .* npm run .*|new [\w:.-]+(?: errors)? from this patch: .*)\n)+")


def _fit(text: str, limit: int) -> str:
    """The end of *text* in *limit* characters. The opening lines that name what the patch broke stay, in at most half
    of them: they are the verdict, and :func:`_refused_first` reads pytest's."""
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    m = _VERDICT_RE.match(text)
    if m is None or limit < 3:
        return text[-limit:]
    head = m[0][:-1][:limit // 2] + "\n"
    return head + text[m.end():][-(limit - len(head)):]


def _shares(lengths: list[int], limit: int) -> list[int]:
    """How much of *limit* each text of these *lengths* gets: all it needs, or an equal part of what the shorter ones
    leave."""
    out = [0] * len(lengths)
    left = limit
    for done, i in enumerate(sorted(range(len(lengths)), key=lengths.__getitem__)):
        out[i] = min(lengths[i], left // (len(lengths) - done))
        left -= out[i]
    return out


def _against_base(
    root: Path, tree: Path, base_tree: "Callable[[], Path | None]", python: Path, timeout_s: int,
    res: ValidationResult, label: str, notes: list[str], only: list[str] | None = None,
    kept: BaseRuns | None = None, finished: bool = False,
) -> ValidationResult:
    """Re-judge a failing run by what the patch broke: failures also present without it don't count.

    *finished*: the patch is named only when the base run and the rerun both finished. Otherwise a run cut short, which
    lists no failure, reads as a base that passes, or as a rerun that cleared nothing.

    A test that fails only with the patch is run once more on the patched tree, and one that then
    passes is a flake, not the patch's (#97). Tests that *error* on both trees are reported apart
    from ones that fail on both: an error at setup usually means the test env, not the repo.

    With *kept* holding a complete base run of this commit, project, test selection and env, the whole
    suite isn't run on the base again: the patch's failures that run listed are run on the base tree alone,
    and only those failing there again are set aside (:mod:`auditor.validate_base_cache`). Every other
    failure counts as the patch's, as when the base suite runs. A complete base run is kept for the next.

    Where either tree's suite is split across workers (:func:`parallel_args`), a test that leans on another one's
    leftovers, or on having the machine to itself, can fail for the split alone, so runs in one process decide:

    - a failure on both trees is set aside only if the base tree fails it in one process too: its test file, and then
      the whole suite, for a test that leans on another file always fails in its own. Else a test the split broke
      there would excuse a patch that really breaks it. That whole run is kept, so a base commit pays for it once.
      Where it doesn't finish in its time, the test file decides, or a slow suite's old failures would fail every patch,
      and once it has done so twice it isn't started again for a day (:meth:`BaseRuns.will_time_out`);
    - a failure only the patch has is run again with its whole test file, for the test it may lean on;
    - one that still fails, and fails that way without the patch too, is either spoiled by its own file, and passes
      run by itself, or leans on another file. Only for the second is the patched suite run whole in one process, and
      what passes there isn't the patch's;
    - a test whose id changes from run to run (a random parameter) isn't cleared by a run where it fails under another.

    With no kept base run, the files of the patch's failures run first on the base tree, in one process. Where they all
    pass there, no failure could be set aside, so the whole base suite isn't run to learn the same.

    A new test that leans on another file still counts against its patch: the base tree can't say that it leans, and
    the repo's own split run fails it too.

    All these runs together get the time of two (*timeout_s* each): with the patched run that is the three a client
    waits for (:func:`validate_client.request_timeout_s`). A run on the patched tree cut short clears nothing."""
    patched = _failed_ids(res.raw_output)
    if not patched or _reported_failures(res.raw_output) > len(_failure_lines(res.raw_output)):
        # the stored output is a tail: when pytest counts more failures than it shows lines for, the
        # cut-off ones can't be compared, so the failure stands. Lines, not ids: one test can count
        # more than once (each failing subtest, or a call failure plus a teardown error)
        return res
    try:
        rel = root.resolve().relative_to(tree.resolve())
    except ValueError:
        return res
    base = base_tree()
    if base is None:
        return res
    base_root = base / rel
    if not base_root.is_dir():
        return res
    stub_version_files(base_root)
    base_only = [t for t in only if (base_root / t).is_file()] if only else None
    if only and not base_only:  # every test file is new in the patch: nothing to compare with
        return res
    base_split = [] if only else parallel_args(base_root, python)
    split = bool(base_split) or not only and bool(parallel_args(root, python))
    until = time.monotonic() + 2 * timeout_s

    def time_left() -> int:
        # a suite in one process has at most the two runs, each with its whole limit
        return max(1, min(timeout_s, int(until - time.monotonic()))) if split else timeout_s

    def run(where: Path, **how: Any) -> tuple[str, ValidationResult]:
        return _run_project_tests(where, python, time_left(), **how)

    def says_timed_out(ran: ValidationResult) -> bool:
        """Whether the words are in *ran*'s error, a test's own message included. No sign of a timeout
        (``ran.timed_out`` is), so only ever a reason to excuse less: such a run is not kept and clears nothing."""
        return any("timed out" in e for e in ran.errors)

    def keep(key: str, ran: ValidationResult) -> dict[str, list[str]]:
        """What a whole base run failed and errored, kept under *key* when the run is complete."""
        failed = _failed_ids(ran.raw_output)
        errored = failed & set(_ERRORED_ID_RE.findall(ran.raw_output))
        if kept is not None and key and _complete_run(ran) and not says_timed_out(ran) and not tripwire.tripped():
            kept.put(key, failed=failed - errored, errored=errored, duration_ms=ran.duration_ms)
        return {"failed": sorted(failed - errored), "errored": sorted(errored)}

    cut_short = False  # the base tree's failures could not be run again in one process in the time there is

    def passed_there(ids: set[str], failed: set[str]) -> set[str]:
        """Those of *ids* a complete run cleared: it neither failed them nor, after a split run, failed the same test
        under an id no other run has."""
        renamed = {i.partition("[")[0] for i in failed - patched - already} if split else set()
        return {i for i in ids - failed if i.partition("[")[0] not in renamed}

    # A file the env lacks a module for is an env gap when run alone, and one more failure in a split run.
    settled = ("ran", "env_gap") if split else ("ran",)

    def alone(where: Path, ids: list[str] | set[str]) -> list[str]:
        """What to run in one process to judge *ids*: their whole files after a split run, else just them."""
        files = _test_files(where, ids) if split else []
        return files if len(files) == len({i.partition("::")[0] for i in ids}) else sorted(ids)

    def passes_alone() -> ValidationResult | None:
        """The base tree's run of the files the patch fails, when it finished and failed none of the same tests."""
        there = {i for i in patched if tree_file(base_root, i.partition("::")[0])}
        if not there:  # every failing file is new in the patch
            return ValidationResult(passed=True, tool="pytest", duration_ms=0, errors=[], raw_output="")
        outcome, ran = run(base_root, only=alone(base_root, there))
        return ran if outcome == "ran" and _complete_run(ran) and not _failed_ids(ran.raw_output) & patched else None

    key = kept.key(project=str(rel), only=base_only, python=python, plan=netns.plan_for(base_root),
                   split=base_split) if kept else ""
    prior = kept.get(key) if kept and key else None
    if prior is not None:
        suspects = sorted(patched & {*prior["failed"], *prior["errored"]})
        base_res = ValidationResult(passed=True, tool="pytest", duration_ms=0, errors=[], raw_output="")
        if suspects:  # confirmed on the base tree now: a kept flake or a since-fixed test excuses nothing
            outcome, base_res = run(base_root, only=alone(base_root, suspects))
            if outcome not in settled:
                return res
        cut_short = split and base_res.timed_out
        already = set(suspects) if cut_short else _failed_ids(base_res.raw_output) & set(suspects)
        notes.append(f"{label}: compared with a kept complete run of the base commit in this test env; "
                     f"{len(suspects)} of the patch's failure(s) it listed were re-run on the base tree, "
                     + ("which didn't finish in time" if cut_short else f"{len(already)} failed there again"))
    elif split and (alone_res := passes_alone()) is not None:
        base_res, already = alone_res, set()
        notes.append(f"{label}: the base tree passes the test files this patch fails, so its whole suite was not run")
    else:
        outcome, base_res = run(base_root, only=base_only)
        if outcome != "ran" or finished and not _complete_run(base_res):
            return res
        already = _failed_ids(base_res.raw_output)
        keep(key, base_res)
        if split and (shared := patched & already):
            spent = base_res.duration_ms
            outcome, base_res = run(base_root, only=alone(base_root, shared))
            if outcome not in settled:
                return res
            base_res.duration_ms += spent
            cut_short = base_res.timed_out
            already = shared if cut_short else _failed_ids(base_res.raw_output) & shared
            if cut_short:
                notes.append(f"{label}: {len(shared)} failure(s) on both trees didn't finish in one process on the base "
                             "tree, so its split run decides them")
    duration = res.duration_ms + base_res.duration_ms
    if split and patched & already and not cut_short:  # a suite holding those files wouldn't finish either
        whole_key = kept.key(project=str(rel), only=None, python=python, plan=netns.plan_for(base_root),
                             split=_IN_ONE_PROCESS) if kept else ""
        whole = kept.get(whole_key) if kept and whole_key else None
        limit, began = time_left(), time.monotonic()
        skip = whole is None and kept is not None and kept.will_time_out(whole_key, limit)
        if whole is None and not skip:
            outcome, base_whole = run(base_root, serial=True)
            duration += base_whole.duration_ms
            if outcome not in settled:
                return res
            whole = keep(whole_key, base_whole) if _complete_run(base_whole) else None
            if kept is not None and base_whole.timed_out and not tripwire.tripped():
                kept.timed_out(whole_key, limit, took_s=time.monotonic() - began)
        if whole is not None:
            already &= {*whole["failed"], *whole["errored"]}
        else:
            why = ("wasn't run in one process, as it lately ran out of time on this commit twice" if skip
                   else "didn't finish in one process")
            notes.append(f"{label}: the base suite {why}, so {len(patched & already)} "
                         "failure(s) on both trees were confirmed by their own test files alone")
    new = sorted(patched - already)
    flaky: list[str] = []
    if new:
        r_outcome, rerun = run(root, only=alone(root, new))
        duration += rerun.duration_ms
        if finished and not (r_outcome == "ran" and _complete_run(rerun)):
            return res
        if r_outcome == "ran" and rerun.passed:
            flaky, new = new, []
        elif (r_outcome == "ran" and (still := _failed_ids(rerun.raw_output))
              and _reported_failures(rerun.raw_output) <= len(_failure_lines(rerun.raw_output))):
            # only a complete list splits them: from a cut-off tail, a test missing from it may still
            # have failed, so every new failure stands
            cleared = passed_there(set(new), still)
            flaky, new = sorted(cleared), sorted(set(new) - cleared)
    if new and split and (files := _test_files(base_root, new)):
        how: dict[str, Any]
        outcome, base_alone = run(base_root, only=files)
        duration += base_alone.duration_ms
        leaning = _failed_ids(base_alone.raw_output) & set(new) if outcome == "ran" else set()
        # by themselves first (another test in the file spoils them, on the base tree too), then the whole suite
        for how in ({"only": sorted(leaning)}, {"serial": True}):
            if not leaning:
                break
            outcome, again = run(root, **how)
            duration += again.duration_ms
            if outcome == "ran" and _complete_run(again) and not says_timed_out(again):
                cleared = passed_there(leaning, _failed_ids(again.raw_output))
                leaning -= cleared
                flaky, new = sorted({*flaky, *cleared}), sorted(set(new) - cleared)
    if new:
        res.raw_output = _fit(f"{_NEW_FAILURES}{', '.join(new)}\n{res.raw_output}", _OUTPUT_LIMIT)
        return res
    both = patched & already
    errored = sorted(both & set(_ERRORED_ID_RE.findall(res.raw_output)) & set(_ERRORED_ID_RE.findall(base_res.raw_output)))
    failed = sorted(both - set(errored))
    if flaky:
        notes.append(f"{label}: {len(flaky)} test(s) failed only with the patch but passed on a rerun"
                     f"{' in one process' if split else ''} (flaky), not counted: {_abbreviated(flaky)}")
    if errored:
        notes.append(f"{label}: {len(errored)} test(s) error on the base branch too (likely the test env, "
                     f"not the repo), not counted: {_abbreviated(errored)}")
    if failed:
        notes.append(f"{label}: {len(failed)} test(s) fail on the base branch too, not counted: {_abbreviated(failed)}")
    lists = {k: v for k, v in (("failed", failed), ("errored", errored), ("flaky", flaky)) if v}
    return ValidationResult(passed=True, tool="pytest", duration_ms=duration, errors=[], raw_output=res.raw_output,
                            tests=res.tests, base_failures={label: lists} if lists else {})


# What names a failure in the output of a whole-repo run that isn't pytest's. Go: a test, and its package (``[build
# failed]`` kept: it is another failure than a failed test there). Cargo: a test, and the target it is in.
_WHOLE_RUN_FAILURE_RE = {
    "go_test": re.compile(r"^\s*--- FAIL: (\S+)|^FAIL[ \t]+(\S+(?: \[[^\]\n]+\])?)", re.M),
    "cargo_test": re.compile(r"^test (.+?) \.\.\. FAILED|^\s+`(-[^`\n]+)`$", re.M),
}


def _whole_run_failures(res: ValidationResult) -> set[str] | None:
    """What a whole-repo run failed, or None when its output can't say: it didn't finish, its list may be cut off,
    or it failed without naming a test."""
    if res.passed:
        return set()
    if res.timed_out or res.tool == "skipped":
        return None
    if res.tool == "pytest":
        return (_failed_ids(res.raw_output) or None) if _complete_run(res) else None
    named = _WHOLE_RUN_FAILURE_RE.get(res.tool)
    # a panic ends a Go package's run, and output at the limit is a tail: either can hide a failure
    if named is None or len(res.raw_output) >= _OUTPUT_LIMIT or re.search(r"^panic: ", res.raw_output, re.M):
        return None
    return {a or b for a, b in named.findall(res.raw_output)} or None


def _whole_against_base(tree: Path, base_tree: "Callable[[], Path | None]", timeout_s: int,
                        whole: ValidationResult) -> ValidationResult:
    """Re-judge *whole*, a failed :func:`validate_repo` run of the patched *tree*, by the rule of :func:`_against_base`:
    a failure the base tree has too doesn't count, nor one that is gone when the patched tree runs again.

    :func:`validate_repo` stops at the first failure (pytest's ``-x``, cargo's first failing target), and an old one
    there would hide the patch's own, so both trees run to the end, with the same command. Where a run can't be
    compared, *whole* stands. The runs here get the time of two together, as in :func:`_against_base`."""
    commands = {"go_test": ["go", "test", "./..."], "cargo_test": ["cargo", "test", "--no-fail-fast"]}
    if whole.tool == "pytest" and (runner := _find_python_runner(tree)):
        commands["pytest"] = [*runner, "--maxfail=0", "--continue-on-collection-errors", "--tb=short", "-q", "-rsfE"]
    if whole.timed_out or whole.tool not in commands:
        return whole
    until = time.monotonic() + 2 * timeout_s
    spent = whole.duration_ms

    def run(where: Path) -> tuple[ValidationResult, set[str] | None]:
        nonlocal spent
        left = max(1, min(timeout_s, int(until - time.monotonic())))
        res = _exec_confined(commands[whole.tool], cwd=where, tool=whole.tool, timeout_s=left)
        spent += res.duration_ms
        return res, _whole_run_failures(res)

    res, patched = run(tree)
    if patched is None:
        return whole
    already: set[str] = set()
    if patched:
        base = base_tree()
        if base is None or _detect_language(base) != _detect_language(tree):
            return whole
        if (there := run(base)[1]) is None:
            return whole
        already = there
    new, flaky = patched - already, set()
    if new and (again := run(tree)[1]) is not None:
        new, flaky = new & again, new - again
    res.duration_ms = spent
    if res.tool == "pytest":
        res.tests = pytest_counts(res.raw_output)
    if new:
        res.raw_output = _fit(f"{_NEW_FAILURES}{', '.join(sorted(new))}\n{res.raw_output}", _OUTPUT_LIMIT)
        return res
    lists = {k: sorted(v) for k, v in (("failed", patched & already), ("flaky", flaky)) if v}
    why = {"failed": "fail on the base branch too", "flaky": "failed only with the patch but passed on a rerun (flaky)"}
    notes = [f"{len(v)} failure(s) {why[k]}, not counted: {_abbreviated(v)}" for k, v in lists.items()]
    return ValidationResult(passed=True, tool=res.tool, duration_ms=spent, errors=[], tests=res.tests,
                            raw_output="\n".join(notes) or "the first run failed, and a run of every test passed",
                            base_failures={".": lists} if lists else {})


def _complete_run(res: ValidationResult) -> bool:
    """Whether *res* is a whole pytest run worth keeping: it finished with pytest's summary line, and its
    output lists every failure that line counts. A timeout, a crash or a cut-off tail is not."""
    out = res.raw_output
    if res.timed_out or not _summary_line(out):
        return False
    return _reported_failures(out) <= len(_failure_lines(out))


def _abbreviated(ids: list[str], limit: int = 400) -> str:
    """*ids* for a note, cut at *limit* chars with a pointer to the whole list in ``base_failures``."""
    text = ", ".join(ids)
    return text if len(text) <= limit else text[:limit].rsplit(", ", 1)[0] + ", … (all listed in base_failures)"
