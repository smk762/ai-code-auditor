"""Run a patch's tests with no network route out (#274).

``validate_patch`` runs code an agent wrote: a patch's tests can do anything a process can.
``proc.child_env`` keeps the host's secrets and service URLs out of their env; this keeps their
packets in. Each pytest run and npm check runs in a fresh network namespace that holds only its own
loopback (up, so a test's local server still works), so nothing it starts can reach a LAN service or
the internet. Dependency installs (``ensure_test_venv``, ``npm ci``) run before and outside it: they
need the package index, and they run what the project declares, not the patch's tests.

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
ISOLATE, ALLOW = "isolate", "allow"
CONFIG_FILE = "validate_network.yaml"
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


def main(argv: list[str]) -> None:
    if argv[:1] == ["--probe"]:
        _enter()
        _self_check()
        os._exit(0)
    if argv[:1] != ["--"] or len(argv) < 2:
        _fail("usage: netns.py -- cmd [args...] | netns.py --probe")
    _enter()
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
    """How one project's tests run: isolated, unisolated with *note*, or not at all (*skip*)."""
    isolate: bool
    skip: str = ""
    note: str = ""

    def wrap(self, cmd: list[str]) -> list[str]:
        """*cmd*, run inside the namespace when isolating. Raises ``FileNotFoundError`` as ``Popen`` would when
        the command isn't there, so callers still read a missing interpreter as an env gap, not a test result."""
        if not self.isolate:
            return list(cmd)
        if shutil.which(cmd[0]) is None:
            raise FileNotFoundError(2, "No such file or directory", cmd[0])
        return [sys.executable, "-I", _SELF, "--", *cmd]

def mode() -> str:
    raw = (os.getenv(MODE_ENV) or ISOLATE).strip().lower()
    if raw not in (ISOLATE, ALLOW):
        logger.error("%s=%r is neither %r nor %r: isolating", MODE_ENV, raw, ISOLATE, ALLOW)
        return ISOLATE
    return raw

def _run_probe(runner: Callable[..., Any] = subprocess.run) -> str:
    """``""`` when a namespace with no way out can be made here, else why not."""
    try:
        r = runner([sys.executable, "-I", _SELF, "--probe"], capture_output=True, text=True, timeout=30,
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
    if reason := allowance(root):
        return Plan(isolate=False, note=f"network allowed for this project ({CONFIG_FILE}: {reason}), "
                                        "so its tests ran with network access")
    if mode() == ALLOW:
        return Plan(isolate=False, note=f"network isolation is off ({MODE_ENV}={ALLOW}), "
                                        "so the tests ran with network access")
    if reason := probe():
        return Plan(isolate=True, skip=f"network isolation unavailable, so the tests didn't run: {reason}")
    return Plan(isolate=True)

def setup_failed(returncode: int, output: str) -> str:
    """The wrapper's own error when it, not the command, failed (the command never ran), else ``""``."""
    if returncode != EXIT_SETUP_FAILED:
        return ""
    line = next((ln for ln in (output or "").splitlines() if ln.startswith(SENTINEL)), "")
    return line[len(SENTINEL):].strip() if line else ""


if __name__ == "__main__":
    main(sys.argv[1:])
