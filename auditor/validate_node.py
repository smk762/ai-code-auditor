"""validate_patch for TypeScript/JavaScript: run each touched npm project's own checks on the patched tree.

A changed ``.ts/.tsx/.js/...`` file maps to its nearest ``package.json`` (``web/``, ``frontend/``, or
the repo root). That project's dependencies are installed once per lockfile hash with
``npm ci --ignore-scripts`` into a cache, and the cache's ``node_modules`` is symlinked into the
temp tree. Then the scripts the project declares run in a fixed order: ``typecheck``, ``lint``,
every ``*:check`` (the Argus front ends' ``wire:check`` and similar drift checks, which read no
network), and ``test``.

A failing check is run again on the base tree, and only errors the patch introduced count. Errors
are compared as tsc diagnostics (file, code, message), eslint errors (file, rule, message), vitest
failures (test id) or, for any other script, output lines. Line numbers are left out, because a
patch shifts them.

A file that gets no check at all is reported in ``unvalidated``, and the caller doesn't treat the
patch as passed. That happens when npm is missing, the install fails, the project has no lockfile
or declares no checks, or a ``.ts`` file has no ``package.json`` above it. A plain ``.js`` file with
no project gets ``node --check`` (syntax only), like the Python fatal-only lint.

A Bombadil package's ``test`` is not run (``browser_test``): it drives the real app in Chrome for a minute, and the
validator has neither Chrome nor the app's own environment. Its ``.js`` files get the syntax check, which is no
evidence by itself; anything else in it with no other check is ``unvalidated``.
"""
from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from argus_cortex import fs

from auditor.contracts import ValidationResult
from auditor.install_cause import public_cause
from auditor.public_errors import public_error
from auditor.safe_paths import tree_file
from auditor import netns, tripwire, validate_cache

logger = logging.getLogger(__name__)

TOOL = "npm_checks"
SYNTAX_TOOL = "node_check"
TS_EXTS = (".ts", ".tsx", ".mts", ".cts")
JS_EXTS = (".js", ".jsx", ".mjs", ".cjs")
CODE_EXTS = TS_EXTS + JS_EXTS + (".vue", ".svelte")
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json")
INSTALL_TIMEOUT_S = 900
_OUTPUT_LIMIT = 8000
_TYPECHECK_SCRIPTS = ("typecheck", "type-check", "tsc")
_PASS_WITH_NO_TESTS_RUNNERS = ("jest", "vitest", "playwright", "bun")
_NPM_DEFAULT_TEST = "no test specified"
_BROWSER_HARNESS = "@antithesishq/bombadil"
_UNIT_RUNNER_RE = re.compile(r"\b(?:vitest|jest|mocha|ava|bun test|node\b.*\s--test)\b")

_TSC_RE = re.compile(r"^(?P<file>\S.*?)\(\d+,\d+\): error (?P<code>TS\d+): (?P<msg>.*)$", re.MULTILINE)
_ESLINT_ROW_RE = re.compile(r"^\s+\d+:\d+\s+error\s+(?P<msg>.*?)\s{2,}(?P<rule>\S+)\s*$")
_VITEST_FAIL_RE = re.compile(r"^\s*FAIL\s+(?P<id>\S.*?)\s*$", re.MULTILINE)
# node:test's TAP reporter (`node --test`): a failing test or subtest, indented by depth. A `# TODO` failure doesn't
# fail the run. Its YAML blocks carry `duration_ms: 0.14` with no unit, so the plain-lines fallback read a new id
# into every run: argus-realms' arena tests failed every patch as "new test errors" that were only timings.
_TAP_FAIL_RE = re.compile(r"^\s*not ok \d+ (?:- )?(?P<id>.*?)\s*$", re.MULTILINE)
_TIMING_RE = re.compile(r"\b\d+(?:\.\d+)?\s?m?s\b")
_ENV_GAP_RE = re.compile(r"(sh: \d+: \S+: not found|command not found|(?:\S*/)?env: .?node.?: No such file)")


@dataclass
class NodeOutcome:
    """What the npm side found. ``ran``: (label, result) per project that ran at least one check."""

    ran: list[tuple[str, ValidationResult]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    unvalidated: list[str] = field(default_factory=list)
    syntax_only: bool = False  # only `node --check` ran, no project checks


# ── Mapping changed files to projects ────────────────────────────────────────

def node_root(tree: Path, rel_path: str) -> Path | None:
    """Nearest directory with a ``package.json`` from *rel_path* up to *tree*, else None."""
    tree = tree.resolve()
    try:  # walk up the real directories from where the file really is, never a lexical parent of a link
        joined = fs.safe_join(tree, rel_path, label="changed path")
    except fs.PathRefused:  # the file leads out of the tree: its real parent is not a project here
        return None
    try:
        # safe_join follows a link that exists. A dangling link to a path outside is still outside:
        # resolve appends the missing target, and that target is not a file of any project in the tree.
        real = joined.resolve()
    except (OSError, RuntimeError):
        return None
    if not real.is_relative_to(tree):
        return None
    p = real.parent
    while True:
        try:
            rel = p.resolve().relative_to(tree)
        except ValueError:
            return None
        if "node_modules" not in rel.parts and (p / "package.json").is_file():
            return p.resolve()
        if p.resolve() == tree:
            return None
        p = p.parent


def node_files(tree: Path, changed: list[str]) -> list[str]:
    """Changed files the npm side should look at: code files anywhere, and JSON inside an npm project.

    Deleted files count: removing a module breaks whatever imports it."""
    out = []
    for f in changed:
        if "node_modules/" in f:
            continue
        if f.endswith(CODE_EXTS) or (f.endswith(".json") and node_root(tree, f) is not None):
            out.append(f)
    return sorted(set(out))


# ── Environment ──────────────────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def _node_version() -> str:
    try:
        return subprocess.run(["node", "--version"], check=False, capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _env(npm_cache: Path | None = None) -> dict[str, str]:
    """Child env. npm's cache must be writable: in the container the API runs as a uid with no
    passwd entry, so HOME is ``/`` and npm's default ``/.npm`` fails every install with EACCES."""
    from auditor.proc import child_env

    env = child_env(CI="1", NO_COLOR="1", FORCE_COLOR="0", NEXT_TELEMETRY_DISABLED="1",
                    VITE_CONFIG_NATIVE_IGNORE_WARNING="true", npm_config_update_notifier="false")
    if npm_cache is not None:
        env["npm_config_cache"] = str(npm_cache)
    elif not env.get("npm_config_cache"):
        env["npm_config_cache"] = str(Path(tempfile.gettempdir()) / "ai-audit-npm-cache")
    return env


_DEFAULT_REGISTRY = "https://registry.npmjs.org"
_DEP_FIELDS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")


def _origin(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        u = urlsplit(url.strip())
        return f"{u.scheme.lower()}://{u.netloc.lower()}" if u.scheme in ("http", "https") and u.netloc else ""
    except ValueError:
        return ""


def allowed_registries() -> set[str]:
    """Origins ``npm ci`` may download from: npmjs, the configured ``npm_config_registry``, and any
    in ``AI_AUDIT_NPM_REGISTRIES`` (comma-separated)."""
    urls = [_DEFAULT_REGISTRY, os.getenv("npm_config_registry") or "",
            *(os.getenv("AI_AUDIT_NPM_REGISTRIES") or "").split(",")]
    return {o for o in map(_origin, urls) if o}


def _lock_entries(lock: dict) -> list[tuple[str, dict]]:
    """``(name, entry)`` for every package a lockfile names: v2/v3 ``packages``, v1 nested ``dependencies``."""
    out = [(k, v) for k, v in (lock.get("packages") or {}).items() if isinstance(v, dict)] \
        if isinstance(lock.get("packages"), dict) else []
    stack = [lock.get("dependencies")]
    while stack:
        deps = stack.pop()
        if not isinstance(deps, dict):
            continue
        for k, v in deps.items():
            if isinstance(v, dict):
                out.append((k, v))
                stack.append(v.get("dependencies"))
    return out


def _lock_key_in_node_modules(key: str) -> bool:
    """Whether a lockfile ``packages`` key is only ``node_modules/<name>`` or ``node_modules/@scope/<name>``
    pairs. npm reifies each entry at its key, so ``node_modules/../../x``, an absolute path or a
    backslash would put a tarball outside node_modules, or outside the checkout."""
    parts, i = key.split("/"), 0
    while i < len(parts):
        if parts[i] != "node_modules":
            return False
        width = 2 if i + 1 < len(parts) and parts[i + 1].startswith("@") else 1
        names = parts[i + 1:i + 1 + width]
        if len(names) != width or any(not n or n.startswith(".") or "\\" in n or n == "@" for n in names):
            return False
        i += 1 + width
    return True


def _registry_alias(spec: str) -> bool:
    """*spec* is an ``npm:`` alias of a registry package: ``npm:name[@range]`` or ``npm:@scope/name[@range]``.

    npm resolves the alias's inner spec, so ``npm:x@github:u/r``, ``npm:x@https://...`` or ``npm:x@file:..``
    would fetch from git, any host or a host path: the target's name and range may hold no ``:`` or ``/``
    beyond the scope's one slash."""
    if not spec.startswith("npm:"):
        return False
    inner = spec[4:]
    scope = ""
    if inner.startswith("@"):
        scope, slash, inner = inner[1:].partition("/")
        if not scope or not slash:
            return False
    name, _, version = inner.partition("@")
    return bool(name) and not any(c in part for c in ":/" for part in (scope, name, version))


def install_refusal(pkg_bytes: bytes, lock_bytes: bytes) -> str:
    """Why the audited repo's manifests must not reach ``npm ci``, or "" when they may.

    ``--ignore-scripts`` stops lifecycle scripts, not what npm fetches: an untrusted lockfile could
    send it to any host (``resolved`` URLs, git remotes) or link host paths into node_modules
    (``file:``/``link:`` specs, workspaces). Only registry tarballs from :func:`allowed_registries` pass."""
    try:
        pkg, lock = json.loads(pkg_bytes or b"{}"), json.loads(lock_bytes or b"{}")
    except ValueError:
        return "package.json or the lockfile isn't valid JSON"
    if not isinstance(pkg, dict) or not isinstance(lock, dict):
        return "package.json or the lockfile isn't a JSON object"
    if pkg.get("workspaces"):
        return "npm workspaces aren't supported (they link local paths)"
    for field_ in _DEP_FIELDS:
        deps = pkg.get(field_)
        for name, spec in (deps.items() if isinstance(deps, dict) else []):
            spec = str(spec).strip()
            if (":" in spec or "/" in spec) and not _registry_alias(spec):  # url, path, git, user/repo
                return f"{field_} {name[:80]!r} is not a registry version ({spec[:80]!r})"
    packages = lock.get("packages") if isinstance(lock.get("packages"), dict) else {}
    for name in packages:  # "" is the project; anything else outside node_modules is a local dir
        if name and not _lock_key_in_node_modules(str(name)):
            return f"lockfile package {str(name)[:80]!r} is a local path"
    allowed = allowed_registries()
    for name, meta in _lock_entries(lock):
        if meta.get("link"):
            return f"lockfile package {name[:80]!r} is a local link"
        resolved = meta.get("resolved")
        if resolved is not None and _origin(str(resolved)) not in allowed:
            return f"lockfile package {name[:80]!r} resolves outside the allowed registries ({str(resolved)[:80]!r})"
        version = str(meta.get("version") or "")
        if ":" in version and not _registry_alias(version):
            return f"lockfile package {name[:80]!r} is not a registry version ({version[:80]!r})"
    return ""


def _read_nofollow(path: Path) -> bytes:
    """*path*'s bytes, refusing a symlink (``O_NOFOLLOW``) or anything but a regular file."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        return fh.read()


def _declares_no_deps(pkg: Path) -> bool:
    """*pkg* is a readable package.json (not a link) that names no dependency of any kind: npm has nothing to
    install, and writes no lockfile for it. A `node --test` project with no dependencies was refused for lack
    of a lockfile, in validate_patch and in the repro (#839)."""
    try:
        data = json.loads(_read_nofollow(pkg))
    except (OSError, ValueError):
        return False
    # A workspaces root installs its packages' deps too: with no lockfile it isn't dependency-free.
    return isinstance(data, dict) and not any(data.get(f) for f in (*_DEP_FIELDS, "workspaces"))


def _no_deps_modules(cache_dir: Path) -> Path:
    """An empty ``node_modules`` for a project with no dependencies: a cache entry like an installed one (lock
    file, ``.ready``), so a confined run may read through its link and eviction treats it like the others."""
    cache_dir = cache_dir.resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    validate_cache.register_root(cache_dir)
    entry = cache_dir / "no-deps"
    with open(cache_dir / f".{entry.name}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        if (entry / ".ready").exists():
            validate_cache.touch(entry)
        else:
            shutil.rmtree(entry, ignore_errors=True)
            (entry / "node_modules").mkdir(parents=True, exist_ok=True)
            (entry / ".ready").write_text("no dependencies", encoding="utf-8")
    return entry / "node_modules"


def ensure_node_modules(root: Path, cache_dir: Path) -> tuple[Path | None, str]:
    """``node_modules`` holding *root*'s locked deps, installed once per lockfile hash.

    ``npm ci --ignore-scripts``: install scripts never run, and the patched tree is not
    touched. npm's HOME and temp are this install's own, removed with it: a ``~/.npmrc`` a test process or another
    build wrote is never its configuration. Returns ``(node_modules, "")`` or ``(None, error)``."""
    lock = next((root / n for n in LOCKFILES if (root / n).is_file() or (root / n).is_symlink()), None)
    pkg = root / "package.json"
    if lock is None:
        if _declares_no_deps(pkg):
            return _no_deps_modules(cache_dir), ""
        return None, "no package-lock.json (yarn and pnpm lockfiles aren't supported)"
    for f in (pkg, lock):
        # The audited repo is untrusted: a symlinked manifest could point at a host file, whose
        # contents would be copied into the cache and quoted back in npm's parse errors.
        if f.is_symlink():
            return None, f"{f.name} is a symlink, not followed"
        if not f.is_file():
            return None, f"no {f.name}"
    h = hashlib.sha256(_node_version().encode())
    try:
        # Read once, without following a link swapped in since the check above: these exact bytes
        # are checked, hashed and written to the cache entry, so a later swap on disk can't reach npm.
        manifests = [_read_nofollow(f) for f in (pkg, lock)]
    except OSError as exc:
        return None, str(exc)
    if refusal := install_refusal(*manifests):
        return None, f"not installed: {refusal}"
    for data in manifests:
        h.update(data)
    cache_dir = cache_dir.resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    validate_cache.register_root(cache_dir)  # a confined run may read node_modules links into this cache only
    entry = cache_dir / f"{validate_cache.ENV_PREFIX}-{h.hexdigest()[:16]}"
    modules = entry / "node_modules"
    scratch = validate_cache.scratch_dir(cache_dir, entry.name)
    with open(cache_dir / f".{entry.name}.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # one install per lockfile; others wait, then reuse it
        if (entry / ".ready").exists():
            validate_cache.touch(entry)  # last use, for eviction
            return modules, ""
        try:
            shutil.rmtree(entry, ignore_errors=True)  # a half-written entry from a killed install
            entry.mkdir(parents=True, exist_ok=True)  # rmtree may have left some of it behind
            for f, data in zip((pkg, lock), manifests, strict=True):
                (entry / f.name).write_bytes(data)
            shutil.rmtree(scratch, ignore_errors=True)
            scratch.mkdir(mode=0o700, exist_ok=True)  # rmtree may have left some of a killed install's behind:
            own = Path(tempfile.mkdtemp(dir=scratch))  # never in the way of this one's
            env = {**_env(cache_dir / ".npm-cache"), **_own_home(own)}
            subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=entry,
                           env=env, check=True, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_S)
        except subprocess.CalledProcessError as exc:
            shutil.rmtree(entry, ignore_errors=True)
            return None, ((exc.stderr or exc.stdout or "").strip()[-800:] or str(exc))
        except (subprocess.TimeoutExpired, OSError) as exc:
            shutil.rmtree(entry, ignore_errors=True)
            return None, str(exc)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        (entry / ".ready").write_text(lock.name, encoding="utf-8")
        logger.info("installed node_modules %s for %s", entry.name, root)
        validate_cache.evict_in_background(cache_dir)
        return modules, ""


def _own_home(scratch: Path) -> dict[str, str]:
    """HOME and temp in *scratch* for an install, with the run's decoys planted when a tripwire is active."""
    home = tmp = scratch
    if (wire := tripwire.active()) is not None:
        own = wire.at(scratch / "home")
        home, tmp = own.home, own.tmp
    return {"HOME": str(home), "TMPDIR": str(tmp), "TMP": str(tmp), "TEMP": str(tmp)}


def _link_modules(root: Path, modules: Path) -> None:
    """Point *root*'s ``node_modules`` at *modules*. A symlink to anything else (a dangling link to
    an evicted cache entry, or another lockfile's deps) is replaced; a real directory is left alone."""
    link = root / "node_modules"
    if link.is_symlink():
        if os.readlink(link) == str(modules):
            return
        link.unlink(missing_ok=True)
    elif link.exists():
        return
    try:
        link.symlink_to(modules, target_is_directory=True)
    except FileExistsError:  # a concurrent run linked it first
        pass


# ── Running checks ───────────────────────────────────────────────────────────

def _table(root: Path, name: str) -> dict[str, str]:
    """The *name* table of *root*'s package.json; {} when it's missing, unreadable or not an
    object (valid JSON such as ``[]`` or ``"scripts": "x"`` included). Non-string values are dropped."""
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    table = pkg.get(name) if isinstance(pkg, dict) else None
    if not isinstance(table, dict):
        return {}
    return {k: v for k, v in table.items() if isinstance(v, str)}


def _scripts(root: Path) -> dict[str, str]:
    return _table(root, "scripts")


def browser_test(root: Path) -> bool:
    """Whether *root*'s ``test`` script is a Bombadil run of the real app in a browser, which can't start here (#3084).
    A project that has Bombadil beside a unit runner its ``test`` names keeps its ``test``."""
    test = _scripts(root).get("test", "")
    return bool(test) and not _UNIT_RUNNER_RE.search(test) and any(
        _BROWSER_HARNESS in _table(root, f) for f in _DEP_FIELDS)


def project_checks(root: Path) -> list[tuple[str, list[str]]]:
    """``(script, npm args)`` for the checks *root* declares, in run order."""
    scripts = _scripts(root)
    if not scripts:
        return []
    out: list[tuple[str, list[str]]] = []
    typecheck = next((s for s in _TYPECHECK_SCRIPTS if s in scripts), None)
    if typecheck:
        out.append((typecheck, ["run", "-s", typecheck]))
    if "lint" in scripts:
        out.append(("lint", ["run", "-s", "lint"]))
    out += [(s, ["run", "-s", s]) for s in sorted(scripts) if s.endswith(":check")]
    test = str(scripts.get("test") or "")
    if test and _NPM_DEFAULT_TEST not in test and not browser_test(root):
        args = ["run", "-s", "test"]
        if any(r in test.lower() for r in _PASS_WITH_NO_TESTS_RUNNERS):
            args += ["--", "--passWithNoTests"]
        out.append(("test", args))
    return out


def _run(cmd: list[str], cwd: Path, timeout_s: int, tool: str = TOOL, *, isolate: bool = True,
         env: dict[str, str] | None = None) -> ValidationResult:
    """Run *cmd*; on timeout kill its whole process group (npm leaves node children behind). *env* adds
    variables to the child's.

    *isolate*: run it with no network route out (:mod:`auditor.netns`, #274). When that can't be done the
    command doesn't run, and the result carries ``skipped_reason``: never a pass or a failure."""
    net = netns.plan_for(cwd) if isolate else netns.Plan(isolate=False)
    if net.skip:
        return ValidationResult(passed=False, tool=tool, duration_ms=0, errors=[], raw_output=net.skip,
                                skipped_reason=net.skip)
    if not validate_cache.touch_linked(cwd):  # in use again: eviction must not take it mid-run
        # Read like a missing node (_env_gap_is_the_cause): the check is skipped, never passed or failed.
        return ValidationResult(passed=False, tool=tool, duration_ms=0, errors=[validate_cache.ENV_GONE],
                                raw_output=f"env: node: No such file: {validate_cache.ENV_GONE}")
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(net.wrap(cmd), cwd=cwd, env={**_env(), **(env or {})}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace", start_new_session=True)
    except OSError as exc:
        said = public_error(exc)
        return ValidationResult(passed=False, tool=tool, duration_ms=0, errors=[f"{tool} could not be run: {said}"],
                                raw_output=f"env: node: No such file: {said}")
    try:
        out, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:  # bounded: a descendant that left the group (setsid) can hold the pipe open forever
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            if proc.stdout is not None:
                proc.stdout.close()
            try:  # bounded too: a child the kill didn't end would hold the validation for good
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.warning("%s (pid %s) is still running after its kill: left unreaped", tool, proc.pid)
        return ValidationResult(passed=False, tool=tool, duration_ms=int((time.monotonic() - t0) * 1000),
                                errors=[f"timed out after {timeout_s}s"], raw_output="", timed_out=True)
    out = tripwire.screen(out)  # under validate_patch: decoys and host secrets recorded and blanked
    if why := netns.setup_failed(proc.returncode, out or ""):
        reason = f"network isolation failed, so the check didn't run: {why}"
        return ValidationResult(passed=False, tool=tool, duration_ms=0, errors=[], raw_output=reason,
                                skipped_reason=reason)
    needs_network = net.isolate and proc.returncode != 0 and bool(netns.NETWORK_FAILURE_RE.search(out or ""))
    out = (out or "")[-_OUTPUT_LIMIT:]
    return ValidationResult(passed=proc.returncode == 0, tool=tool, duration_ms=int((time.monotonic() - t0) * 1000),
                            errors=[] if proc.returncode == 0 else [out.strip()[-1000:]], raw_output=out,
                            skipped_reason=netns.NEEDS_NETWORK if needs_network else "")


def error_ids(script: str, output: str, root: Path, tree: Path | None = None) -> Counter:
    """The errors in a check's *output*, keyed without line numbers, *root*'s path or that of the *tree* it is in:
    a check can name a file outside its own project, and each run's tree has its own temp directory (#3084)."""
    text = output
    # longest first, in a fixed order: a relative root's "repo/" is a substring of the resolved
    # "/home/u/repo/", and stripping it first would leave "/home/u/" in every id
    dirs = [root] if tree is None else [root, tree]
    for prefix in sorted({str(p) + os.sep for d in dirs for p in (d.resolve(), d)}, key=len, reverse=True):
        text = text.replace(prefix, "")
    ids: Counter = Counter()
    tsc = list(_TSC_RE.finditer(text))
    if tsc:
        ids.update(f"{m['file']}: {m['code']}: {m['msg'].strip()}" for m in tsc)
        return ids
    current = ""
    for line in text.splitlines():
        if line and not line[0].isspace() and re.match(r"^\S+\.\w+$", line):
            current = line.strip()
            continue
        m = _ESLINT_ROW_RE.match(line)
        if m and current:
            ids[f"{current}: {m['rule']}: {m['msg']}"] += 1
    if ids:
        return ids
    fails = [m["id"] for m in _VITEST_FAIL_RE.finditer(text)]
    if fails:
        ids.update(fails)
        return ids
    tap = [m["id"] for m in _TAP_FAIL_RE.finditer(text) if not re.search(r"#\s*TODO\b", m["id"], re.IGNORECASE)]
    if tap:
        ids.update(re.sub(r"\s+#\s*SKIP\b.*$", "", i, flags=re.IGNORECASE) for i in tap)
        return ids
    # anything else (a drift check): its output lines, timings dropped
    ids.update(ln for ln in (_TIMING_RE.sub("", x).strip() for x in text.splitlines()) if ln)
    return ids


def _run_on_base(args: list[str], root: Path, tree: Path, base_tree: Callable[[], Path | None], cache_dir: Path,
                 timeout_s: int) -> tuple[Path, Path, ValidationResult] | None:
    """``(base tree, base project root, result)`` of ``npm *args`` on the base tree, or None when it has no such project
    or its install fails."""
    base = base_tree()
    if base is None:
        return None
    base_root = base.resolve() / root.relative_to(tree.resolve())
    if not (base_root / "package.json").is_file():
        return None
    modules, _ = ensure_node_modules(base_root, cache_dir)
    if modules is None:
        return None
    _link_modules(base_root, modules)
    return base, base_root, _run(["npm", *args], base_root, timeout_s)


def _gap_from_patch(script: str, args: list[str], root: Path, tree: Path,
                    base_tree: Callable[[], Path | None] | None, cache_dir: Path, timeout_s: int) -> bool | None:
    """Whether a check that couldn't start on the patched tree ran on the base tree: then the patch made it
    unrunnable (dropped the tool from the lockfile, renamed the script's command), and that is a failure.
    False when the base can't start it either; None when there is no base run to tell (no base tree, no
    such project there, its install failed, or the check didn't run there)."""
    ran = None if base_tree is None else _run_on_base(args, root, tree, base_tree, cache_dir, timeout_s)
    if ran is None:
        return None
    _, base_root, base_res = ran
    if base_res.skipped_reason and base_res.skipped_reason != netns.NEEDS_NETWORK:  # the base never ran
        return None
    if validate_cache.ENV_GONE in base_res.errors:
        return None
    return base_res.passed or not _env_gap_is_the_cause(base_root, script, base_res.raw_output)


def _headed(header: str, out: str) -> str:
    """*header* then the tail of *out*, within ``_OUTPUT_LIMIT``: the header says what failed, so it is the part
    kept (a tail slice of header + out would cut it first)."""
    return header + (out or "")[len(header) - _OUTPUT_LIMIT:] if len(header) < _OUTPUT_LIMIT else header[:_OUTPUT_LIMIT]


def _against_base(script: str, args: list[str], root: Path, tree: Path, base_tree: Callable[[], Path | None],
                  cache_dir: Path, timeout_s: int, res: ValidationResult, label: str,
                  notes: list[str]) -> ValidationResult:
    """Re-judge a failing check by what the patch broke: errors also present without it don't count."""
    patched = error_ids(script, res.raw_output, root, tree)
    if not patched:
        return res
    ran = _run_on_base(args, root, tree, base_tree, cache_dir, timeout_s)
    if ran is None:
        return res
    base, base_root, base_res = ran
    if base_res.passed:
        return res
    if base_res.skipped_reason and base_res.skipped_reason != netns.NEEDS_NETWORK:  # the base never ran
        notes.append(f"{label}: {script} couldn't be compared with the base branch: {base_res.skipped_reason}")
        return res
    if validate_cache.ENV_GONE in base_res.errors:  # the base never ran: nothing to discount, the failure stands
        notes.append(f"{label}: {script} couldn't be compared with the base branch: {validate_cache.ENV_GONE}")
        return res
    new = patched - error_ids(script, base_res.raw_output, base_root, base)
    if new:
        res.raw_output = _headed(f"new {script} errors from this patch: {'; '.join(sorted(new))[:1500]}\n",
                                 res.raw_output)
        return res
    notes.append(f"{label}: {script} fails on the base branch too ({sum(patched.values())} error(s)), not counted")
    return ValidationResult(passed=True, tool=TOOL, duration_ms=res.duration_ms + base_res.duration_ms,
                            errors=[], raw_output=res.raw_output,
                            base_failures={label: {"checks": {script: sorted(patched)}}})


def _env_gap_is_the_cause(root: Path, script: str, output: str) -> bool:
    """True when *script* couldn't start here: node itself is missing, or the command the script
    runs first isn't installed. A missing command reported from inside a running check is not."""
    if re.search(r"(^|\n)(?:\S*/)?env: .?node.?: No such file", output):
        return True
    cmd = _scripts(root).get(script) or ""
    first = next((t for t in cmd.split() if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t)), "")
    if not first:
        return False
    b = re.escape(first)
    return bool(re.search(rf"(^|\n)(sh: \d+: {b}: not found|(\S+: )*(line \d+: )?{b}: command not found)", output))


def _syntax_check(tree: Path, files: list[str], timeout_s: int) -> ValidationResult:
    """``node --check`` each plain JS file: syntax only, the JS counterpart of the fatal-only ruff lint."""
    failed: list[str] = []
    total = 0
    tree_r = tree.resolve()
    for f in files:
        if not (tree / f).resolve().is_relative_to(tree_r):
            failed.append(f"{f}: resolves outside the tree, not checked")
            continue
        # "--" ends node's options: a file named "--require=x.js" must be a path, not an option.
        r = _run(["node", "--check", "--", f], tree, timeout_s, tool=SYNTAX_TOOL, isolate=False)  # parses, runs nothing
        total += r.duration_ms
        if not r.passed:
            failed.append(r.raw_output.strip())
    return ValidationResult(passed=not failed, tool=SYNTAX_TOOL, duration_ms=total, errors=failed[:5],
                            raw_output="\n".join(failed)[-_OUTPUT_LIMIT:])


# ── Entry point ──────────────────────────────────────────────────────────────

def validate_node_projects(
    tree: Path, files: list[str], *, timeout_s: int = 120, cache_dir: Path,
    base_tree: Callable[[], Path | None] | None = None,
) -> NodeOutcome:
    """Check every npm project *files* touch, plus a syntax check of plain JS outside any project."""
    out = NodeOutcome()
    if shutil.which("npm") is None or shutil.which("node") is None:
        out.unvalidated.append(f"node/npm not installed, so {', '.join(files)} got no check")
        return out
    roots: dict[Path, list[str]] = {}
    loose_js: list[str] = []
    for f in files:
        root = node_root(tree, f)
        if root is not None:
            roots.setdefault(root, []).append(f)
        elif f.endswith(JS_EXTS) and tree_file(tree, f):
            loose_js.append(f)
        elif f.endswith(JS_EXTS):  # deleted outside any project: no check can see what used it
            out.unvalidated.append(f"{f}: deleted outside any npm project, so no check looked at what used it")
        elif f.endswith(TS_EXTS + (".vue", ".svelte")):
            out.unvalidated.append(f"{f}: no package.json above it, so nothing can typecheck it")
    if loose_js:
        out.notes.append(f"no npm project for {', '.join(loose_js)}: syntax check only")
    tree_r = tree.resolve()
    for root in sorted(r for r in roots if browser_test(r)):
        label = str(root.relative_to(tree_r)) if root != tree_r else "."
        out.notes.append(f"{label}: test not run: it drives the app in a browser, which the validator doesn't have")
        if project_checks(root):
            continue
        mine = roots.pop(root)
        plain = [f for f in mine if f.endswith(JS_EXTS) and tree_file(tree, f)]
        loose_js += plain
        if rest := [f for f in mine if f not in plain]:
            out.unvalidated.append(f"{label}: its only check is a browser run, which can't start here, so nothing "
                                   f"checked {', '.join(rest)}")
    if loose_js:
        out.ran.append(("node --check", _syntax_check(tree, loose_js, timeout_s)))
    for root, fs in sorted(roots.items()):
        label = str(root.relative_to(tree_r)) if root != tree_r else "."
        checks = project_checks(root)
        if not checks:
            out.unvalidated.append(f"{label}: package.json declares no typecheck, lint, *:check or test script")
            continue
        net = netns.plan_for(root)
        if net.skip:  # nothing of the patch's may run with a way out (#274), and npm ci isn't worth a fetch
            out.unvalidated.append(f"{label}: {net.skip}")
            continue
        modules, err = ensure_node_modules(root, cache_dir)
        if modules is None:
            # The skip reason is posted on public PRs; npm's words, which can name a private registry, go in the notes.
            out.unvalidated.append(f"{label}: npm ci failed, so its checks didn't run{public_cause(err)}")
            out.notes.append(f"{label}: npm ci failed: {err[:300]}")
            continue
        if net.note:
            out.notes.append(f"{label}: {net.note}")
        _link_modules(root, modules)
        results: list[tuple[str, ValidationResult]] = []
        for script, args in checks:
            res = _run(["npm", *args], root, timeout_s)
            if res.skipped_reason and res.skipped_reason != netns.NEEDS_NETWORK:  # didn't run at all
                out.notes.append(f"{label}: {script} didn't run: {res.skipped_reason}")
                continue
            if not res.passed and _env_gap_is_the_cause(root, script, res.raw_output):
                line = next((ln for ln in res.raw_output.splitlines() if _ENV_GAP_RE.search(ln)), "")
                # Skipped only when the base can't run it either: a check the base runs and the patch
                # can't start (its tool dropped, its command renamed) is the patch's failure, and one with
                # no base run to compare is unvalidated, never discounted.
                gap = _gap_from_patch(script, args, root, tree, base_tree, cache_dir, timeout_s)
                if gap:
                    res.raw_output = _headed(f"{script} runs on the base branch but can't start with this patch: "
                                             f"{line.strip()[:200]}\n", res.raw_output)
                    results.append((script, res))
                    continue
                if gap is None:
                    out.unvalidated.append(f"{label}: {script} can't start here, and with no base run to "
                                           "compare it may be the patch's doing")
                    out.notes.append(f"{label}: {script} said: {line.strip()[:200]}")  # can hold a host path
                    continue
                out.notes.append(f"{label}: {script} can't run here, skipped: {line.strip()[:200]}")
                continue
            # Any other failure, even one whose output mentions a missing command (a patch can break
            # an import or spawn a missing binary), is judged against the base tree: it is only
            # discounted when the base fails the same way.
            if not res.passed and base_tree is not None:
                res = _against_base(script, args, root, tree, base_tree, cache_dir, timeout_s, res, label,
                                    out.notes)
            results.append((script, res))
        if not results:
            out.unvalidated.append(f"{label}: none of its checks could run")
            continue
        failed = [(s, r) for s, r in results if not r.passed]
        if failed and all(r.skipped_reason == netns.NEEDS_NETWORK for _, r in failed):
            seen = next((ln.strip() for _, r in failed for ln in r.raw_output.splitlines()
                         if netns.NETWORK_FAILURE_RE.search(ln)), "")
            out.unvalidated.append(f"{label}: {', '.join(s for s, _ in failed)}: {netns.NEEDS_NETWORK}")
            out.notes.append(f"{label}: the tests said: {seen[:200]}")  # can name a private host: not in the reason
            continue
        checks = {s: ids for _, r in results for s, ids in r.base_failures.get(label, {}).get("checks", {}).items()}
        merged = ValidationResult(
            passed=not failed, tool=TOOL, duration_ms=sum(r.duration_ms for _, r in results),
            errors=[f"{label} {s}: {e}" for s, r in failed for e in r.errors][:10],
            raw_output=("\n".join(f"-- {label} npm run {s}\n{r.raw_output}" for s, r in failed)
                        if failed else ", ".join(s for s, _ in results))[-_OUTPUT_LIMIT:],
            base_failures={label: {"checks": checks}} if checks else {},
            timed_out=any(r.timed_out for _, r in failed),
        )
        out.ran.append((label, merged))
    out.syntax_only = bool(out.ran) and all(lbl == "node --check" for lbl, _ in out.ran)
    return out
