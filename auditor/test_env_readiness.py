"""Test-env readiness: can ``validate_patch`` run each project's tests, or will it fall back to lint?

validate_patch builds a test env per project from what the project declares (``validator.ensure_test_venv``
for Python, ``validate_node.ensure_node_modules`` for npm). When a project's tests import something
it doesn't declare, pytest stops at collection, *every* patch to that project validates on lint
alone, and the evidence bar (#58) can only leave its packs unverified or waived. That is the
largest source of lint-only resolutions, and nothing else surfaces it before an agent hits it.

This check exports each repo's ``dev`` tip (``validate_base``, the mirror is never written), finds
the projects the validator would map files to, builds their envs with the validator's own code and
cache, and runs collection only (``pytest --collect-only``; no test runs). One project, one status:

==============  =============================================================================
ready           collection succeeded; ``tests`` is the count
import_errors   collection failed on missing modules (``missing``): pytest collects nothing, so
                every patch to the project validates lint-only until they are declared
collect_errors  collection failed for another reason (syntax error, conftest error, ...)
no_tests        nothing to collect
env_failed      the venv or ``npm ci`` failed (``error``)
no_checks       npm project with no typecheck, lint, ``*:check`` or test script
==============  =============================================================================

Collection runs as validate_patch runs tests, with no network route out (#274, :mod:`auditor.netns`):
``network`` is ``isolated``, ``allowed`` (listed in ``config/validate_network.yaml``) or ``not isolated``
with the reason isolation is unavailable here. A Python project that collects only with the network is
marked ``needs_network_to_collect``. That is the cheap half of measuring which suites need the network;
a full offline run of each suite is not part of this check.

It runs in the nightly repo-audit tail and with ``ai-audit test-env``, never in the API process:
building envs takes minutes. ``reports/test_env_readiness.json`` is what the API serves.

It has to run on the interpreter validate_patch uses (#136): which pins install, and each env's cache
key, depend on the Python version. That's the API image's (``ARG PYTHON_VERSION`` in the Dockerfile,
``AI_AUDIT_VALIDATOR_PYTHON`` in the image or to override). Run anywhere else, such as the host's
nightly, the check runs itself in the API image (``docker compose run audit-api ai-audit test-env``),
and refuses when it can't, rather than report another interpreter's statuses. A report written on
another interpreter is served with ``stale_interpreter`` set. The same goes for a host with no ``node`` or
``npm`` on PATH (a systemd unit's PATH has no nvm): there every npm project would read ``env_failed``.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

REPORT_NAME = "test_env_readiness.json"
COLLECT_TIMEOUT_S = 300
_MISSING_RE = re.compile(r"ModuleNotFoundError: No module named '([^']+)'")
_CANT_IMPORT_RE = re.compile(r"ImportError: cannot import name '([^']+)' from '([^']+)'")
_COLLECTED_RE = re.compile(r"(\d+) tests? collected")
_ERROR_FILE_RE = re.compile(r"^ERROR (\S+)", re.M)
BAD = ("import_errors", "collect_errors", "env_failed")


def _skipped(rel: Path) -> bool:
    from auditor.validator import TEST_DATA_DIRS

    return any(p in TEST_DATA_DIRS for p in rel.parts)


def python_projects(tree: Path) -> list[Path]:
    """Project roots the validator maps this tree's .py files to (``validator.project_root``)."""
    from auditor.validator import _has_project, project_root

    roots: set[Path] = set()
    tree = tree.resolve()
    for f in tree.rglob("*.py"):
        rel = f.relative_to(tree)
        if _skipped(rel):
            continue
        root = project_root(tree, str(rel))
        if _has_project(root):
            roots.add(root)
    return sorted(roots)


def node_projects(tree: Path) -> list[Path]:
    tree = tree.resolve()
    return sorted(p.parent for p in tree.rglob("package.json") if not _skipped(p.relative_to(tree)))


def parse_collect(output: str, returncode: int) -> dict[str, Any]:
    """Status and details from ``pytest --collect-only -q`` output."""
    m = _COLLECTED_RE.search(output)
    tests = int(m.group(1)) if m else len([ln for ln in output.splitlines() if "::" in ln])
    if returncode == 5:
        return {"status": "no_tests", "tests": 0}
    if returncode == 0:
        return {"status": "ready", "tests": tests}
    missing = sorted({x.split(".")[0] for x in _MISSING_RE.findall(output)}
                     | {f"{mod} ({name})" for name, mod in _CANT_IMPORT_RE.findall(output)})
    files = sorted(set(_ERROR_FILE_RE.findall(output)))
    out: dict[str, Any] = {"tests": tests, "error_files": files[:30]}
    if missing:
        return {"status": "import_errors", "missing": missing, **out}
    tail = "\n".join(output.strip().splitlines()[-15:])
    return {"status": "collect_errors", "error": tail[-1200:], **out}


def check_python(root: Path, cache: Path, timeout_s: int = COLLECT_TIMEOUT_S) -> dict[str, Any]:
    """Build *root*'s test venv as validate_patch does, then collect its tests. A project only by its
    ``tests/`` dir is collected one directory at a time, as validate_patch runs it."""
    from auditor.validator import (
        ensure_test_venv,
        loose_test_deps,
        project_test_groups,
        requires_python,
        tests_only_project,
        venv_python_version,
    )

    groups = project_test_groups(root) if tests_only_project(root) else None
    extra = loose_test_deps(root, [t for ts in groups.values() for t in ts]) if groups else None
    python, err = ensure_test_venv(root, cache, extra)
    if python is None:
        return {"status": "env_failed", "error": err[-1200:], "requires_python": requires_python(root)}
    if groups is None:
        res = _collect(root, python, timeout_s)
    elif not groups:
        res = {"status": "no_tests", "tests": 0}
    else:
        res = _merge([_collect(root, python, timeout_s, only=ts) for ts in groups.values()])
    res["python"] = venv_python_version(python)  # per project: requires-python may pick another (#141)
    return res


def _merge(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """One project's status from its directories' collections: the worst of them, with every missing module,
    error file and test counted."""
    order = ["env_failed", "import_errors", "collect_errors", "ready", "no_tests"]
    worst = min(parts, key=lambda r: order.index(r["status"]) if r["status"] in order else 0)
    out: dict[str, Any] = {"status": worst["status"], "tests": sum(int(r.get("tests") or 0) for r in parts)}
    if missing := sorted({m for r in parts for m in r.get("missing", [])}):
        out["missing"] = missing
    if files := sorted({f for r in parts for f in r.get("error_files", [])}):
        out["error_files"] = files[:30]
    if "error" in worst:
        out["error"] = worst["error"]
    if any(r.get("needs_network_to_collect") for r in parts):
        out["needs_network_to_collect"] = True
    out["network"] = worst.get("network", "")
    return out


def _collect(root: Path, python: Path, timeout_s: int, only: list[str] | None = None) -> dict[str, Any]:
    from auditor.validator import stub_version_files

    stub_version_files(root)
    # Same interpreter, PYTHONPATH and cwd as validator._run_project_tests.
    paths = [str(root / "src")] if (root / "src").is_dir() else []
    from auditor.proc import child_env

    env = child_env(PYTHONPATH=os.pathsep.join([*paths, str(root)]), PYTHONDONTWRITEBYTECODE="1")
    from auditor import netns

    # Collected as validate_patch runs tests: with no network route out (#274). ``network`` says how it ran.
    net = netns.plan_for(root)
    cmd = [str(python), "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
           *(["--", *only] if only else [])]

    def collect(plan: netns.Plan) -> dict[str, Any]:
        try:
            proc = subprocess.run(plan.wrap(cmd), cwd=root, env=env, capture_output=True, text=True, timeout=timeout_s,
                                  check=False)
        except subprocess.TimeoutExpired:
            return {"status": "collect_errors", "error": f"collection timed out after {timeout_s}s"}
        except OSError as exc:
            return {"status": "env_failed", "error": str(exc)}
        if why := netns.setup_failed(proc.returncode, proc.stderr):
            return {"status": "env_failed", "error": f"network isolation failed: {why}"}
        return parse_collect(proc.stdout + proc.stderr, proc.returncode)

    open_net = netns.Plan(isolate=False)
    if net.skip:  # the dev tip's own code, not a patch's: measured without isolation, and marked so
        return {**collect(open_net), "network": f"not isolated: {net.skip}"}
    if not net.isolate:
        return {**collect(open_net), "network": "allowed"}
    res = collect(net)
    # Only a genuine collection failure ("collect_errors", "import_errors") counts: an ``env_failed`` result
    # (OSError, or the sandbox's own setup failing) never got to collect, and marking it
    # ``needs_network_to_collect`` would name the wrong cause to whoever reads the status.
    if res["status"] not in ("ready", "no_tests", "env_failed") and collect(open_net)["status"] == "ready":
        # collects only with the network: every patch to it would fail or skip until that's fixed or allowed
        res["needs_network_to_collect"] = True
    return {**res, "network": "isolated"}


def check_node(root: Path, cache: Path) -> dict[str, Any]:
    """Install *root*'s locked deps as validate_patch does; report which checks it declares."""
    from auditor import validate_node

    checks = [s for s, _ in validate_node.project_checks(root)]
    if not checks:
        return {"status": "no_checks"}
    modules, err = validate_node.ensure_node_modules(root, cache)
    if modules is None:
        return {"status": "env_failed", "error": err[-1200:], "checks": checks}
    return {"status": "ready", "checks": checks}


def check_tree(tree: Path, *, venv_cache: Path, node_cache: Path,
               timeout_s: int = COLLECT_TIMEOUT_S) -> list[dict[str, Any]]:
    tree = tree.resolve()
    out = []
    for kind, roots, fn in (("python", python_projects(tree), lambda r: check_python(r, venv_cache, timeout_s)),
                            ("node", node_projects(tree), lambda r: check_node(r, node_cache))):
        for root in roots:
            t0 = time.monotonic()
            try:
                res = fn(root)
            except Exception as exc:  # one project never sinks the repo's report
                logger.warning("test env check crashed on %s: %s", root, exc, exc_info=True)
                res = {"status": "env_failed", "error": f"check crashed: {exc}"[:600]}
            rel = str(root.relative_to(tree)) if root != tree else "."
            out.append({"project": rel, "kind": kind, **res, "ms": int((time.monotonic() - t0) * 1000)})
    return out


def check_repo(name: str, repo_path: Path, *, output_dir: Path, venv_cache: Path, node_cache: Path,
               timeout_s: int = COLLECT_TIMEOUT_S) -> dict[str, Any]:
    """Export *repo_path*'s ``dev`` tip (validate_patch's base) and check every project in it."""
    from auditor import validate_base

    base = validate_base.resolve_base(repo_path, output_dir=output_dir)
    with tempfile.TemporaryDirectory(prefix=f"test-env-{name}-") as tmp:
        tree = Path(tmp) / "tree"
        validate_base.export_tree(base, repo_path, tree)
        from auditor import netns

        with netns.repo_scope(name, Path(tmp)):  # a project's network allowance applies as in validate_patch
            projects = check_tree(tree, venv_cache=venv_cache, node_cache=node_cache, timeout_s=timeout_s)
    return {"base_sha": base.sha, "base_source": base.source, "fetch_error": base.fetch_error or "",
            "projects": projects}


def summarize(repos: dict[str, dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    failing: dict[str, list[str]] = {}
    for name, r in repos.items():
        for p in r.get("projects") or []:
            counts[p["status"]] = counts.get(p["status"], 0) + 1
            if p["status"] in BAD:
                failing.setdefault(name, []).append(p["project"])
        if r.get("error"):
            counts["repo_error"] = counts.get("repo_error", 0) + 1
            failing.setdefault(name, []).append("(repo)")
    return {"by_status": counts, "failing": failing}


def _node_version() -> str:
    from auditor import validate_node

    return validate_node._node_version()


REPO_ROOT = Path(__file__).resolve().parents[1]
CONTAINER_TIMEOUT_S = 4 * 3600


class InterpreterMismatch(RuntimeError):
    """This interpreter isn't the validator's, and the check couldn't run in the API image."""


def validator_python() -> str:
    """``major.minor`` of the interpreter validate_patch runs under, or "" when unknown."""
    v = os.getenv("AI_AUDIT_VALIDATOR_PYTHON", "").strip()
    if v:
        return ".".join(v.split(".")[:2])
    try:
        text = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    except OSError:
        return ""
    m = re.search(r"^ARG\s+PYTHON_VERSION=(\d+\.\d+)", text, re.M) or re.search(r"^FROM\s+python:(\d+\.\d+)", text, re.M)
    return m.group(1) if m else ""


def this_python() -> str:
    return f"{sys.version_info[0]}.{sys.version_info[1]}"


def stale_interpreter(report: dict[str, Any]) -> str:
    """Why *report* doesn't describe the validator's interpreter, or "" when it does (or can't tell)."""
    want, had = validator_python(), ".".join(str(report.get("python") or "").split(".")[:2])
    return f"built on Python {had}, but validate_patch runs on {want}" if want and had and had != want else ""


def not_the_validators_env() -> str:
    """Why a check run here would not describe the env validate_patch runs in, or "" when it would. The
    interpreter decides which pins install (#136). Without node or npm every npm project would be reported
    ``env_failed``, though the API image, where validate_patch runs, has both."""
    want = validator_python()
    if want and want != this_python():
        return f"Python {this_python()} here, but validate_patch runs on {want}"
    missing = [tool for tool in ("node", "npm") if shutil.which(tool) is None]
    if missing:
        return f"no {' or '.join(missing)} on PATH here, but validate_patch runs with both"
    return ""


def _in_api_image(out: Path, repos: list[str] | None, workers: int,
                  timeout_s: int = COLLECT_TIMEOUT_S, why: str = "") -> dict[str, Any]:
    """Run the check in the API's image, where validate_patch runs, and return the report it wrote."""
    mounted = REPO_ROOT / "reports"  # docker-compose.yml mounts ./reports at the image's output dir
    if out.resolve() != mounted.resolve():
        raise InterpreterMismatch(f"the API image writes its report to {mounted}, not {out}: run it there by hand")
    # A known name, so a timeout can remove the container: killing the compose client leaves it running.
    name = f"ai-audit-test-env-{os.getpid()}-{int(time.time())}"
    cmd = ["docker", "compose", "run", "--rm", "--no-deps", "-T", "--name", name, "audit-api", "ai-audit", "test-env",
           "--workers", str(workers)]
    for r in repos or []:
        cmd += ["--repo", r]
    if timeout_s != COLLECT_TIMEOUT_S:  # only when set, so an image without the flag still runs the default
        cmd += ["--timeout", str(timeout_s)]
    logger.info("test env: %s: running the check in the API image", why or "this is not the validator's env")
    before = _report_stamp(out / REPORT_NAME)  # a report this run didn't write is an earlier run's, not this one's
    try:
        proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=CONTAINER_TIMEOUT_S,
                              check=False)
    except subprocess.TimeoutExpired as exc:
        try:
            subprocess.run(["docker", "rm", "-f", name], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60,
                           check=False)
        except (OSError, subprocess.TimeoutExpired) as rm_exc:
            logger.warning("test env: could not remove container %s: %s", name, rm_exc)
        raise InterpreterMismatch(f"the check in the API image timed out after {CONTAINER_TIMEOUT_S}s") from exc
    report = load_report(out)
    if proc.returncode != 0 or report is None or stale_interpreter(report):
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise InterpreterMismatch(f"the check in the API image failed (exit {proc.returncode}): {' | '.join(tail)}"[:600])
    if _report_stamp(out / REPORT_NAME) == before:
        raise InterpreterMismatch(f"the check in the API image exited 0 but wrote no new {REPORT_NAME}: the one there "
                                  "is an earlier run's")
    return report


def _report_stamp(path: Path) -> tuple[int, int, int] | None:
    """The report file's identity: the check writes it with atomic_write_text (a new file renamed into place), so a
    new write always changes the inode, even within one mtime tick."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def _output_dir(output_dir: str | Path | None, cfg: Any = None) -> Path:
    """Where the report goes: the argument, ``AI_AUDIT_OUTPUT_DIR``, the ecosystem config's, or ``reports``."""
    if output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR"):
        return Path(output_dir or os.environ["AI_AUDIT_OUTPUT_DIR"])
    if cfg is None:
        from auditor.config import load_ecosystem_config

        cfg = load_ecosystem_config()
    return Path(cfg.output_dir or "reports")


def run(output_dir: str | Path | None = None, *, repos: list[str] | None = None, workers: int = 3,
        timeout_s: int = COLLECT_TIMEOUT_S, write: bool = True) -> dict[str, Any]:
    """Check every enabled repo in the ecosystem config (or *repos*); write the report. Where the env is not
    the validator's (another interpreter, #136, or no node and npm), run in the API image instead, or refuse."""
    if why := not_the_validators_env():
        out = _output_dir(output_dir)
        if write and shutil.which("docker") and os.getenv("AI_AUDIT_TEST_ENV_IN_IMAGE", "1").strip().lower() not in (
                "0", "false", "no", "off"):
            return _in_api_image(out, repos, workers, timeout_s, why)
        raise InterpreterMismatch(f"{why}: the report would describe another env. Run it in the API image "
                                  "(docker compose run --rm --no-deps audit-api ai-audit test-env)")
    from auditor.config import load_ecosystem_config
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    out = _output_dir(output_dir, cfg)
    venv_cache = Path(os.getenv("AI_AUDIT_VALIDATE_VENV_DIR") or out / "_validate_venvs")
    node_cache = Path(os.getenv("AI_AUDIT_VALIDATE_NODE_DIR") or out / "_validate_node")
    wanted = [r for r in cfg.repos if r.enabled and (not repos or r.name in repos)]

    def one(r) -> tuple[str, dict[str, Any]]:
        try:
            return r.name, check_repo(r.name, resolve_repo_path(r), output_dir=out, venv_cache=venv_cache,
                                      node_cache=node_cache, timeout_s=timeout_s)
        except Exception as exc:  # one repo's failure is its row's error, not the run's
            logger.warning("test env check failed for %s: %s", r.name, exc, exc_info=True)
            return r.name, {"error": str(exc)[:600], "projects": []}

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = dict(sorted(pool.map(one, wanted)))
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "python": sys.version.split()[0],
        "node": _node_version(),
        "duration_s": round(time.monotonic() - t0, 1),
        "repos": results,
        "summary": summarize(results),
    }
    if write:
        if repos:  # a partial run updates those repos in the last full report
            prev = load_report(out) or {}
            if prev.get("stale_interpreter"):  # another interpreter's statuses: don't carry them over
                prev = {}
            merged = {**(prev.get("repos") or {}), **results}
            report["repos"] = dict(sorted(merged.items()))
            report["summary"] = summarize(report["repos"])
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1, default=str))
    return report


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    """The last report, with ``stale_interpreter`` set when it describes another interpreter."""
    try:
        report = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict):  # a list or scalar is no usable report
        return None
    report["stale_interpreter"] = stale_interpreter(report)
    return report


def enabled() -> bool:
    return os.getenv("AI_AUDIT_TEST_ENV_CHECK", "1").strip().lower() not in ("0", "false", "no", "off")


def run_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never fail the caller."""
    if not enabled():
        return {"skipped": "AI_AUDIT_TEST_ENV_CHECK=0"}
    try:
        return run(output_dir, **kw)["summary"]
    except InterpreterMismatch as exc:
        logger.warning("test env check skipped: %s", exc)
        return {"skipped": str(exc)[:300]}
    except Exception as exc:  # pipeline tail: never fail the caller
        logger.warning("test env check failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}
