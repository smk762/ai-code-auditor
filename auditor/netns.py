"""Run a patch's tests with no network route out (#274).

``validate_patch`` runs code an agent wrote: a patch's tests can do anything a process can.
``proc.child_env`` keeps the host's secrets and service URLs out of their env; this keeps their
packets in. Each pytest run and npm check runs in a fresh network namespace that holds only its own
loopback (up, so a test's local server still works), so nothing it starts can reach a LAN service or
the internet. Dependency installs (``ensure_test_venv``, ``npm ci``) run before and outside it: they
need the package index. ``npm ci`` runs with ``--ignore-scripts``; pip runs a package's build code, so its
install keeps the network but is confined to its venv and caches (:func:`install_wrap`): it can't read the
tree, HOME or the auditor's checkout.

How: this file, run as a script by the auditor's own interpreter (``python -I netns.py -- cmd``),
calls ``unshare(CLONE_NEWUSER | CLONE_NEWNET)``, maps the caller's own uid and gid (so the tests run
as the same user, with no extra privilege once ``exec`` drops the namespace's capabilities), brings
``lo`` up, checks that ``lo`` is the only interface, and ``exec``s the command (same pid, so a timeout
still kills its whole process group). Stdlib only: it runs under ``-I``. Unprivileged user
namespaces need the kernel to allow them, and in Docker a seccomp profile that lets ``unshare``
through (``docker/seccomp-userns.json``; Docker's default refuses it without ``CAP_SYS_ADMIN``).

Policy (:func:`plan_for`):

* ``AI_AUDIT_VALIDATE_NETWORK=isolate`` (the default): isolate, and when isolation is unavailable
  here (:func:`probe`, once per process) don't run the tests: the caller reports them skipped with
  the reason, never passed or failed.
* ``AI_AUDIT_VALIDATE_NETWORK=allow``: run without isolation, with a note on the result saying so.
  A deliberate host-wide opt-out, for a host that can't isolate and accepts the risk.
* ``config/validate_network.yaml``: a project whose tests genuinely need the network runs without
  isolation, named per repo and project with a reason, and the result's note says so.

Unix sockets on the filesystem are not network-namespaced: a socket the container can reach by path
stays reachable (the audit-api container mounts none).

Files (#356): the same wrapper confines what the command can open with Landlock, an unprivileged LSM
that needs no mount (Docker's AppArmor profile refuses mounts even in a user namespace) and that the
seccomp profile lets through. After the namespace is set up, it allows reading the system
directories (:data:`SYSTEM_RO`), the install prefix of each tool the run uses (its interpreter or
venv, node and npm, :func:`fs_paths`) and the project's linked ``node_modules``, plus writing to
the standard devices (:data:`SYSTEM_RW`), the tree under test, the run's own TMPDIR and decoy HOME (:mod:`auditor.tripwire`), and
nothing else. The auditor's checkout, the real HOME, the mirrors and ``reports/`` are out of reach;
``open`` on them fails with ``EACCES``. Landlock doesn't govern ``stat``: a test
can still see that a path exists, not what is in it. A project allowed the network
(``config/validate_network.yaml``) still runs confined, with ``--keep-net``.

* ``AI_AUDIT_VALIDATE_FS=isolate`` (the default): confine, and when Landlock is unavailable here
  (:func:`probe_fs`) don't run the tests, as for the network.
* ``AI_AUDIT_VALIDATE_FS=allow``: run unconfined. A deliberate host-wide opt-out, logged once.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Iterator
from typing import Any

# Printed to stderr, with exit status 125, when the namespace couldn't be set up: the command never ran.
SENTINEL = "ai-audit-netns:"
EXIT_SETUP_FAILED = 125

MODE_ENV = "AI_AUDIT_VALIDATE_NETWORK"
FS_MODE_ENV = "AI_AUDIT_VALIDATE_FS"
ISOLATE, ALLOW = "isolate", "allow"
CONFIG_FILE = "validate_network.yaml"

# Readable by every confined run.
SYSTEM_RO = ("/usr", "/lib", "/lib32", "/lib64", "/libx32", "/bin", "/sbin", "/etc", "/opt", "/proc", "/sys")
# Writable by every confined run: the devices any program may expect, terminals and shared memory (multiprocessing's
# semaphores). Never /dev itself: it also holds whatever hardware the container was given, such as the GPU.
SYSTEM_RW = ("/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom", "/dev/tty", "/dev/ptmx", "/dev/pts",
             "/dev/shm")

# Landlock (uapi/linux/landlock.h). The syscall numbers are the same on every architecture.
_SYS_LL_CREATE, _SYS_LL_ADD_RULE, _SYS_LL_RESTRICT = 444, 445, 446
_LL_VERSION = 1  # LANDLOCK_CREATE_RULESET_VERSION
_LL_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38
_LL_EXECUTE, _LL_WRITE_FILE, _LL_READ_FILE, _LL_READ_DIR = 1, 2, 4, 8
_LL_REFER, _LL_TRUNCATE, _LL_IOCTL_DEV = 1 << 13, 1 << 14, 1 << 15
_LL_READ = _LL_EXECUTE | _LL_READ_FILE | _LL_READ_DIR
# The rights a rule on a file (not a directory) may carry
_LL_FILE_RIGHTS = _LL_EXECUTE | _LL_WRITE_FILE | _LL_READ_FILE | _LL_TRUNCATE | _LL_IOCTL_DEV
MIN_REASON = 20

_CLONE_NEWUSER = 0x10000000
_CLONE_NEWNET = 0x40000000
_SIOCGIFFLAGS = 0x8913
_SIOCSIFFLAGS = 0x8914
_IFF_UP = 0x1


# ── The wrapper (runs as a script, stdlib only) ──────────────────────────────

def _fail(msg: str) -> None:
    sys.stderr.write(f"{SENTINEL} {msg}\n")
    sys.stderr.flush()
    os._exit(EXIT_SETUP_FAILED)


def _enter() -> None:
    """Move this process into a new user and network namespace with only ``lo``, up."""
    import ctypes
    import fcntl
    import socket
    import struct

    uid, gid = os.getuid(), os.getgid()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(_CLONE_NEWUSER | _CLONE_NEWNET) != 0:
        err = ctypes.get_errno()
        _fail(f"unshare(CLONE_NEWUSER|CLONE_NEWNET) failed: {os.strerror(err)} (errno {err})")
    try:
        for name, text in (("setgroups", "deny"), ("uid_map", f"{uid} {uid} 1"), ("gid_map", f"{gid} {gid} 1")):
            with open(f"/proc/self/{name}", "w", encoding="ascii") as f:
                f.write(text)
    except OSError as exc:
        _fail(f"could not map the user into the namespace: {exc}")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            ifr = struct.pack("16sH22x", b"lo", 0)
            flags = struct.unpack("16sH22x", fcntl.ioctl(s, _SIOCGIFFLAGS, ifr))[1]
            fcntl.ioctl(s, _SIOCSIFFLAGS, struct.pack("16sH22x", b"lo", flags | _IFF_UP))
    except OSError as exc:
        _fail(f"could not bring up loopback: {exc}")
    names = sorted(n for _, n in socket.if_nameindex())
    if names != ["lo"]:  # never run the command in a namespace that has a way out
        _fail(f"the namespace has interfaces besides lo: {names}")


def _self_check() -> None:
    """Loopback works and nothing else is routable: what :func:`probe` asks of a fresh namespace."""
    import socket

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        with socket.create_connection(srv.getsockname(), timeout=5):
            pass
    for addr in (("192.168.1.1", 80), ("10.0.0.1", 80), ("1.1.1.1", 443)):
        with socket.socket() as s:
            s.settimeout(2)
            if s.connect_ex(addr) == 0:
                _fail(f"{addr[0]} is reachable inside the namespace")


def _handled_rights(abi: int) -> int:
    rights = (1 << 13) - 1  # ABI 1: execute .. make_sym
    if abi >= 2:
        rights |= _LL_REFER
    if abi >= 3:
        rights |= _LL_TRUNCATE
    if abi >= 5:
        rights |= _LL_IOCTL_DEV
    return rights


def _landlock(ro: list[str], rw: list[str]) -> None:
    """Confine this process and whatever it ``exec``s to reading *ro* and reading and writing *rw*."""
    import ctypes
    import stat
    import struct

    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(_SYS_LL_CREATE, None, ctypes.c_size_t(0), ctypes.c_uint32(_LL_VERSION))
    if abi < 1:
        err = ctypes.get_errno()
        _fail(f"Landlock is unavailable: {os.strerror(err)} (errno {err})")
    handled = _handled_rights(abi)
    attr = ctypes.create_string_buffer(struct.pack("=Q", handled), 8)
    ruleset = libc.syscall(_SYS_LL_CREATE, attr, ctypes.c_size_t(8), ctypes.c_uint32(0))
    if ruleset < 0:
        err = ctypes.get_errno()
        _fail(f"landlock_create_ruleset failed: {os.strerror(err)} (errno {err})")
    for paths, access in ((ro, _LL_READ), (rw, handled)):
        for path in paths:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _fail(f"could not open {path} for a Landlock rule: {exc}")
            try:
                allowed = access if stat.S_ISDIR(os.fstat(fd).st_mode) else access & _LL_FILE_RIGHTS
                rule = ctypes.create_string_buffer(struct.pack("=Qi", allowed & handled, fd), 12)
                if libc.syscall(_SYS_LL_ADD_RULE, ctypes.c_int(ruleset), ctypes.c_int(_LL_RULE_PATH_BENEATH),
                                rule, ctypes.c_uint32(0)) != 0:
                    err = ctypes.get_errno()
                    _fail(f"landlock_add_rule({path}) failed: {os.strerror(err)} (errno {err})")
            finally:
                os.close(fd)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        err = ctypes.get_errno()
        _fail(f"prctl(PR_SET_NO_NEW_PRIVS) failed: {os.strerror(err)} (errno {err})")
    if libc.syscall(_SYS_LL_RESTRICT, ctypes.c_int(ruleset), ctypes.c_uint32(0)) != 0:
        err = ctypes.get_errno()
        _fail(f"landlock_restrict_self failed: {os.strerror(err)} (errno {err})")
    os.close(ruleset)


def _probe_fs() -> None:
    """Landlock confines here: the system directories stay readable and a directory outside them doesn't."""
    def inside_rules(p: str) -> bool:
        return any(p == r or p.startswith(r + os.sep) for r in map(os.path.realpath, SYSTEM_RO))

    def readable(p: str) -> bool:  # before Landlock: else a plain EACCES (say /root) would pass for confinement
        try:
            os.listdir(p)
        except OSError:
            return False
        return True

    candidates = [os.path.dirname(os.path.abspath(__file__)), "/var", "/home", "/root", "/srv"]
    outside = next((p for p in map(os.path.realpath, candidates)
                    if os.path.isdir(p) and not inside_rules(p) and readable(p)), None)
    if outside is None:
        _fail("no directory outside the Landlock rules to test confinement with")
    _landlock(list(SYSTEM_RO), [])
    try:
        os.listdir("/usr")
    except OSError as exc:
        _fail(f"Landlock kept /usr out too: {exc}")
    try:
        os.listdir(outside)
    except PermissionError:
        return
    _fail(f"Landlock did not confine: {outside}, outside the rules, was still readable")


_USAGE = "usage: netns.py [--keep-net] [--ro PATH]... [--rw PATH]... -- cmd [args...] | --probe | --probe-fs"


def main(argv: list[str]) -> None:
    if argv[:1] == ["--probe"]:
        _enter()
        _self_check()
        os._exit(0)
    if argv[:1] == ["--probe-fs"]:
        _probe_fs()
        os._exit(0)
    keep_net, ro, rw, i = False, [], [], 0
    while i < len(argv) and argv[i] != "--":
        if argv[i] == "--keep-net":
            keep_net, i = True, i + 1
        elif argv[i] in ("--ro", "--rw") and i + 1 < len(argv) and argv[i + 1] != "--":
            (ro if argv[i] == "--ro" else rw).append(argv[i + 1])
            i += 2
        else:
            _fail(_USAGE)
    argv = argv[i:]
    if argv[:1] != ["--"] or len(argv) < 2:
        _fail(_USAGE)
    if not keep_net:
        _enter()
    if ro or rw:
        _landlock(ro, rw)
    try:
        os.execvp(argv[1], argv[1:])
    except OSError as exc:  # like a shell: the command itself is missing, which callers read as an env gap
        sys.stderr.write(f"{argv[1]}: {exc.strerror}\n")
        os._exit(127)


# ── The policy (imported by the validator) ───────────────────────────────────

logger = logging.getLogger(__name__)

_SELF = str(Path(__file__).resolve())
# (repo name, the directory holding the trees a run exports: tree, base, repro base)
_scope: ContextVar[tuple[str, Path] | None] = ContextVar("netns_scope", default=None)

# A failure that reads as the test reaching for the network it doesn't have here.
NETWORK_FAILURE_RE = re.compile(
    r"Network is unreachable|ENETUNREACH|Temporary failure in name resolution|EAI_AGAIN|"
    r"Name or service not known|No address associated with hostname|getaddrinfo ENOTFOUND|"
    r"nodename nor servname provided|Could not resolve host|Failed to resolve '|"
    r"\[Errno -[23]\]")

NEEDS_NETWORK = (f"the tests failed reaching for the network, which validate_patch cuts off (#274); a project "
                 f"whose tests need it is listed in config/{CONFIG_FILE}")


@dataclass(frozen=True)
class Plan:
    """How one project's tests run: isolated, unisolated with *note*, or not at all (*skip*).
    *isolate* is the network; *fs* confines files to :func:`fs_paths` of *root*."""
    isolate: bool
    skip: str = ""
    note: str = ""
    fs: bool = False
    root: Path | None = None

    def wrap(self, cmd: list[str]) -> list[str]:
        """*cmd*, run inside the namespace when isolating. Raises ``FileNotFoundError`` as ``Popen`` would when
        the command isn't there, so callers still read a missing interpreter as an env gap, not a test result."""
        if not self.isolate and not self.fs:
            return list(cmd)
        if shutil.which(cmd[0]) is None:
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        args = [sys.executable, "-I", _SELF]
        if not self.isolate:
            args.append("--keep-net")
        if self.fs:
            ro, rw = fs_paths(self.root or Path.cwd(), cmd)
            args += [a for p in ro for a in ("--ro", p)] + [a for p in rw for a in ("--rw", p)]
        return [*args, "--", *cmd]


def _never_readable() -> list[Path]:
    """Directories a confined run must never be given, nor any directory holding them."""
    try:
        home = [Path.home().resolve()]
    except RuntimeError:  # no HOME and no passwd entry (the container's uid): nothing there to keep out
        home = []
    return [*home, Path(_SELF).parents[1]]  # the real HOME, the auditor's own checkout


def _tool_prefixes(cmd0: str) -> list[Path]:
    """The install prefixes a run needs to read: of *cmd0* (an interpreter in a venv: the venv, and the
    interpreter it links to) and of node, npm and npx, wherever they are installed (nvm puts them in HOME)."""
    out: list[Path] = []
    for tool in dict.fromkeys([cmd0, "node", "npm", "npx"]):
        found = shutil.which(tool)
        if not found:
            continue
        for exe in (Path(found).absolute(), Path(found).resolve()):
            out.append(exe.parent.parent)
    return out


def fs_paths(root: Path, cmd: list[str]) -> tuple[list[str], list[str]]:
    """``(readable, writable)`` for a confined run of *cmd* on the project at *root* (module docstring).

    Writable: the tree *root* is in (the whole exported tree under a :func:`repo_scope`, so a monorepo
    test can reach a sibling package), the run's TMPDIR and decoy HOME when a tripwire is armed, else
    the system temp dir. A prefix that is or holds the real HOME or the auditor's checkout is dropped."""
    import tempfile

    from auditor import tripwire

    root = Path(root).resolve()
    never = _never_readable()

    def allowed(p: Path) -> bool:
        p = p.resolve()
        return p != Path("/") and not any(p == n or p in n.parents for n in never)

    ro = [*SYSTEM_RO, *(str(p) for p in _tool_prefixes(cmd[0]) if allowed(p))]
    modules = root / "node_modules"
    if modules.is_symlink():  # validate_node links the cache's node_modules in: readable, never writable
        # The tree is the patch's: a committed node_modules -> ~/.ssh must not open HOME up, so only
        # a link into validate_node's install cache counts.
        from auditor.validate_cache import is_cache_modules

        target = modules.resolve()
        if allowed(target) and is_cache_modules(target):
            ro.append(str(target))
    tree = root
    if (scope := _scope.get()) is not None:
        try:
            tree = scope[1] / root.relative_to(scope[1]).parts[0]
        except (ValueError, IndexError):
            pass
    wire = tripwire.active()
    # The same filter as the readable prefixes: a tree or temp dir that is or holds HOME or the checkout is
    # left out, so the run fails closed (it can't even read its tree) rather than writing there.
    rw = [*SYSTEM_RW, *(str(p) for p in (tree, *((wire.home, wire.tmp) if wire else (Path(tempfile.gettempdir()),)))
                        if allowed(p))]
    return list(dict.fromkeys(ro)), list(dict.fromkeys(rw))


def install_wrap(cmd: list[str], *, rw: list[Path], ro: list[Path] = ()) -> tuple[list[str], str]:
    """*cmd* (a dependency install: it needs the package index) wrapped to keep the network but confine files:
    readable the system directories, the install prefix of ``cmd[0]`` and *ro*; writable :data:`SYSTEM_RW`, *rw* and,
    under a tripwire, the active one's decoy HOME and TMPDIR (for an env's build, its own: ``Tripwire.at``). Never the
    system temp dir, where trees are exported: without a tripwire the caller passes a private HOME/TMPDIR in *rw* and
    points the env at it. Not the tree under test, not HOME, not the auditor's checkout: a package's build code (an
    sdist's ``setup.py``, which pip runs) can then neither read the repo's code nor the host's files to send out.

    Returns ``(cmd, "")`` to run, or ``([], why)`` when Landlock is unavailable here, so nothing is installed.
    ``AI_AUDIT_VALIDATE_FS=allow`` runs it unconfined, the same host-wide opt-out as for tests."""
    from auditor import tripwire

    if fs_mode() == ALLOW:
        _warn_fs_off()
        return list(cmd), ""
    if reason := probe_fs():
        return [], f"filesystem isolation unavailable, so dependencies weren't installed: {reason}"
    never = _never_readable()

    def allowed(p: Path) -> bool:
        p = Path(p).resolve()
        return p != Path("/") and not any(p == n or p in n.parents for n in never)

    wire = tripwire.active()
    temp = (wire.home, wire.tmp) if wire else ()
    readable = [*SYSTEM_RO, *(str(p) for p in (*_tool_prefixes(cmd[0]), *ro) if allowed(p))]
    writable = [*SYSTEM_RW, *(str(p) for p in (*rw, *temp) if allowed(p))]
    args = [sys.executable, "-I", _SELF, "--keep-net"]
    args += [a for p in dict.fromkeys(readable) for a in ("--ro", p)]
    args += [a for p in dict.fromkeys(writable) for a in ("--rw", p)]
    return [*args, "--", *cmd], ""

def _mode(env: str) -> str:
    raw = (os.getenv(env) or ISOLATE).strip().lower()
    if raw not in (ISOLATE, ALLOW):
        logger.error("%s=%r is neither %r nor %r: isolating", env, raw, ISOLATE, ALLOW)
        return ISOLATE
    return raw


def mode() -> str:
    return _mode(MODE_ENV)


def fs_mode() -> str:
    return _mode(FS_MODE_ENV)


def _run_probe(runner: Callable[..., Any] = subprocess.run, flag: str = "--probe") -> str:
    """``""`` when a namespace with no way out (*flag* ``--probe-fs``: a Landlock confinement) can be made
    here, else why not."""
    try:
        r = runner([sys.executable, "-I", _SELF, flag], capture_output=True, text=True, timeout=30,
                   check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"the probe could not run: {exc}"
    if r.returncode == 0:
        return ""
    text = (r.stderr or r.stdout or "").strip()
    line = next((ln for ln in text.splitlines() if SENTINEL in ln), text[-300:])
    return line.replace(SENTINEL, "").strip() or f"the probe exited {r.returncode}"

@functools.lru_cache(maxsize=1)
def probe() -> str:
    """:func:`_run_probe`, once per process: whether the kernel and container allow it doesn't change."""
    reason = _run_probe()
    if reason:
        logger.warning("validate_patch: network isolation unavailable: %s", reason)
    return reason


@functools.lru_cache(maxsize=1)
def probe_fs() -> str:
    """Whether Landlock confines here, once per process."""
    reason = _run_probe(flag="--probe-fs")
    if reason:
        logger.warning("validate_patch: filesystem isolation unavailable: %s", reason)
    return reason


@functools.lru_cache(maxsize=1)
def _warn_fs_off() -> None:
    logger.warning("validate_patch: filesystem isolation is off (%s=%s): a patch's tests can read any file this "
                   "user can", FS_MODE_ENV, ALLOW)

def set_scope(repo: str, trees_dir: Path) -> Token:
    """Name the repo whose trees under *trees_dir* (``<trees_dir>/<tree>/<project>``) are being run, so a
    project's allowance in ``config/validate_network.yaml`` applies to them. Undo with :func:`reset_scope`."""
    return _scope.set((repo, Path(trees_dir).resolve()))


def reset_scope(token: Token) -> None:
    _scope.reset(token)


@contextmanager
def repo_scope(repo: str, trees_dir: Path) -> Iterator[None]:
    """:func:`set_scope` for a ``with`` block."""
    token = set_scope(repo, trees_dir)
    try:
        yield
    finally:
        reset_scope(token)


def load_allowances(path: str | Path | None = None) -> list[dict[str, str]]:
    """The per-project allowances. A malformed entry is a load error (``ValueError``)."""
    import yaml

    from auditor.profile import config_path

    target = Path(path) if path is not None else config_path(CONFIG_FILE)
    if not target.exists():
        return []
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{target.name} must be a mapping")
    entries = [] if raw.get("allow") is None else raw["allow"]
    if not isinstance(entries, list):
        raise ValueError(f"{target.name}: allow must be a list")
    out: list[dict[str, str]] = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict) or set(e) - {"repo", "project", "reason"}:
            raise ValueError(f"{target.name}: allow[{i}] takes repo, project and reason only")
        repo, project, reason = (str(e.get(k) or "").strip() for k in ("repo", "project", "reason"))
        if not repo:
            raise ValueError(f"{target.name}: allow[{i}] names no repo")
        if len(reason) < MIN_REASON:
            raise ValueError(f"{target.name}: allow[{i}] ({repo}) needs a reason of at least {MIN_REASON} chars")
        if project and (Path(project).is_absolute() or ".." in Path(project).parts):
            raise ValueError(f"{target.name}: allow[{i}] project must be a path inside the repo")
        out.append({"repo": repo, "project": str(Path(project or ".")), "reason": reason})
    return out

def allowance(root: Path, entries: list[dict[str, str]] | None = None) -> str:
    """The reason *root*'s project may use the network, or ``""``. Needs a :func:`repo_scope`."""
    scope = _scope.get()
    if scope is None:
        return ""
    repo, trees_dir = scope
    try:
        parts = Path(root).resolve().relative_to(trees_dir).parts[1:]  # drop the tree's own dir
    except ValueError:
        return ""
    project = str(Path(*parts)) if parts else "."
    if entries is None:
        try:
            entries = load_allowances()
        except (OSError, ValueError) as exc:  # a broken allow list allows nothing
            logger.error("validate_patch: %s unreadable, no network allowances apply: %s", CONFIG_FILE, exc)
            return ""
    for e in entries:
        if e["repo"] == repo and e["project"] == project:
            return e["reason"]
    return ""

def plan_for(root: Path) -> Plan:
    """How *root*'s tests run (module docstring)."""
    isolate, note = True, ""
    if reason := allowance(root):
        isolate, note = False, (f"network allowed for this project ({CONFIG_FILE}: {reason}), "
                                "so its tests ran with network access")
    elif mode() == ALLOW:
        isolate, note = False, f"network isolation is off ({MODE_ENV}={ALLOW}), so the tests ran with network access"
    elif reason := probe():
        return Plan(isolate=True, skip=f"network isolation unavailable, so the tests didn't run: {reason}")
    if fs_mode() == ALLOW:
        _warn_fs_off()  # the log, once a process; the note goes into every result that ran this way
        off = f"filesystem isolation is off ({FS_MODE_ENV}={ALLOW}), so the tests could read any file this user can"
        return Plan(isolate=isolate, note="; ".join(n for n in (note, off) if n))
    if reason := probe_fs():
        return Plan(isolate=isolate, note=note,
                    skip=f"filesystem isolation unavailable, so the tests didn't run: {reason}")
    return Plan(isolate=isolate, note=note, fs=True, root=Path(root))

def setup_failed(returncode: int, output: str) -> str:
    """The wrapper's own error when it, not the command, failed (the command never ran), else ``""``.
    Host folders are cut from it (and logged): callers put it in a skip reason, which is posted on PRs."""
    from auditor.install_cause import without_host_dirs

    if returncode != EXIT_SETUP_FAILED:
        return ""
    line = next((ln for ln in (output or "").splitlines() if ln.startswith(SENTINEL)), "")
    why = line[len(SENTINEL):].strip() if line else ""
    clean = without_host_dirs(why)
    if clean:
        logger.warning("the sandbox failed to start: %s", clean[:500])
    return clean


if __name__ == "__main__":
    main(sys.argv[1:])
