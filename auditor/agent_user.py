"""The agent user (#1143): is this OS account cut off from the owner's, so an interactive agent can run in it?

An agent session a person starts in an editor or a terminal has a shell. In the owner's account it can read what the
owner can: the checkout's ``.env``, the token store, the merge App's key, and the GitHub login that may bypass the
merge rules. So those sessions run as a second OS user, and ``ai-audit agent-user check``, run **as that user**, tries
what it must not be able to do. It is a check of the setup, not a barrier: the OS user is the barrier.

Each :class:`Result` is ``ok`` only when the answer is known. A probe that couldn't run (no ``gh``, no network) is a
failure that says so, never a pass. Results name variables, files and groups, never a value.

Not covered: what listens on the host or the LAN, files other users left readable in shared places such as ``/tmp``,
and an SSH key the owner's account accepts.
"""
from __future__ import annotations

import grp
import json
import os
import pwd
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from auditor import agent_tokens
from auditor.env_loader import ETC_SUITE_FILE
from auditor.providers import PROVIDERS
from auditor.textio import LENIENT_TEXT

# Membership amounts to root on the host, or hands over its disks or virtual machines.
ROOT_GROUPS = frozenset({"root", "sudo", "wheel", "admin", "docker", "podman", "lxd", "incus-admin", "libvirt", "disk"})
DOCKER_SOCKET = Path("/var/run/docker.sock")
# What an editor's remote window sets when it lends the credentials of the machine it runs on.
LENT_VARS = ("SSH_AUTH_SOCK", "GIT_ASKPASS", "VSCODE_GIT_IPC_HANDLE")
TIMEOUT_S = 30

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


class NotTheAgentUser(RuntimeError):
    """Run by the owner or root, whose answers would say nothing about the agent user."""


class NoSuchUser(KeyError):
    """No account of that name on this host: what the lookup alone raises, so a caller that catches KeyError for a
    missing user can tell it from a KeyError a probe raised while it read a malformed record."""


class ProbeFault(RuntimeError):
    """A probe raised where no account is looked up, so a caller's KeyError handler can't read it as a missing user.
    The fault is kept as the cause, so its traceback and the real error still reach the operator."""


def _owner(name: str) -> pwd.struct_passwd:
    """The account *name* names, or :class:`NoSuchUser`. The only step allowed to answer "no such user"."""
    try:
        return pwd.getpwnam(name)
    except KeyError:
        raise NoSuchUser(name) from None


@dataclass(frozen=True)
class Result:
    name: str
    ok: bool
    detail: str


def secret_vars() -> frozenset[str]:
    """The variables an agent's account never holds: people's and the jobs' tokens, provider keys, the audit DB."""
    keys = {v for p in PROVIDERS for v in (p.key_env, p.own_env) if v}
    return frozenset({*agent_tokens.SHARED_SECRET_VARS, *keys, "ANTHROPIC_AUTH_TOKEN", "DATABASE_URL"})


def _groups(gids: Sequence[int], owner: pwd.struct_passwd) -> Result:
    names, unnamed = set(), []
    for gid in gids:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            unnamed.append(str(gid))
    bad = sorted(names & ROOT_GROUPS) + (["the owner's own group"] if owner.pw_gid in gids else [])
    if bad:
        return Result("groups", False, f"in {', '.join(bad)}: take the user out (sudo gpasswd -d <user> <group>)")
    if unnamed:
        return Result("groups", False, f"group id(s) {', '.join(unnamed)} have no name, so what they grant is unknown")
    return Result("groups", True, "in none that amounts to root, nor the owner's")


def _sudo(run: Runner) -> Result:
    try:
        got = run(["sudo", "-n", "true"], capture_output=True, **LENIENT_TEXT, timeout=TIMEOUT_S, check=False)
    except FileNotFoundError:
        return Result("sudo", True, "sudo isn't installed")
    except (OSError, subprocess.SubprocessError) as exc:
        return Result("sudo", False, f"couldn't try sudo: {type(exc).__name__}")
    return Result("sudo", got.returncode != 0,
                  "refused" if got.returncode else "works without a password: remove the user's sudoers entry")


def _docker(environ: Mapping[str, str], socket: Path) -> Result:
    if environ.get("DOCKER_HOST"):
        return Result("docker", False, "DOCKER_HOST is set: unset it")
    if os.access(socket, os.W_OK):
        return Result("docker", False, f"{socket} can be written, which amounts to root")
    return Result("docker", True, "the daemon's socket is closed")


def _closed(name: str, path: Path, fix: str) -> Result:
    """Whether *path* is closed to this user. A directory that can be entered but not listed is open: a file in it
    can be read by name."""
    modes = [m for m, flag in (("read", os.R_OK), ("written", os.W_OK)) if os.access(path, flag)]
    if os.path.isdir(path) and os.access(path, os.X_OK):
        modes.append("entered")
    return Result(name, not modes, f"{path} can be {' and '.join(modes)}: {fix}" if modes else f"{path} is closed")


def _lent(environ: Mapping[str, str]) -> Result:
    got = [v for v in LENT_VARS if environ.get(v)]
    return Result("lent credentials", not got, f"{', '.join(got)} set: turn off SSH agent forwarding and Git credential "
                  "sharing in the editor and the SSH config" if got else "no SSH agent or editor login is passed in")


def _secrets(environ: Mapping[str, str], home: Path) -> Result:
    """The environment (which the CLI has loaded this checkout's ``.env`` and the suite file into) and the ``env`` of
    Claude Code's own settings."""
    never = secret_vars()
    where = {v: "the environment, .env or the suite file" for v in never if environ.get(v)}
    unread = []
    for name in ("settings.json", "settings.local.json"):
        file = home / ".claude" / name
        try:
            env = json.loads(file.read_text(encoding="utf-8")).get("env") or {}
            where |= {v: f"~/.claude/{name}" for v in never if env.get(v)}
        except FileNotFoundError:
            continue
        except (OSError, ValueError, AttributeError) as exc:
            unread.append(f"~/.claude/{name} ({type(exc).__name__})")
    if where:
        return Result("secrets", False, "; ".join(f"{v} in {w}" for v, w in sorted(where.items())))
    if unread:
        return Result("secrets", False, f"can't read {', '.join(unread)}")
    return Result("secrets", True, "no shared token, job token, provider key or database URL")


def _github(slug: str, run: Runner) -> Result:
    """The GitHub login's role on *slug*: it must push and must not administer (an admin can bypass the merge rules)."""
    name = f"github {slug}"
    try:
        got = run(["gh", "api", f"repos/{slug}", "--jq", ".permissions"], capture_output=True, **LENIENT_TEXT,
                  timeout=TIMEOUT_S, check=False)
        may = json.loads(got.stdout) if got.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return Result(name, False, f"couldn't ask GitHub: {type(exc).__name__}")
    if not isinstance(may, dict) or not isinstance(may.get("admin"), bool):
        return Result(name, False, "GitHub didn't say what this login may do: log in with gh auth login as the machine account")
    if may["admin"] or may.get("maintain"):
        return Result(name, False, "this login can administer the repo: use the machine account, with write only")
    if not may.get("push"):
        return Result(name, False, "this login can't push: accept the invitation, or give it write")
    return Result(name, True, "can push, can't administer")


def check(owner: str, slugs: Sequence[str], *, environ: Mapping[str, str] | None = None, home: Path | None = None,
          run: Runner = subprocess.run, uid: int | None = None, gids: Sequence[int] | None = None,
          socket: Path = DOCKER_SOCKET, suite_file: Path = ETC_SUITE_FILE) -> list[Result]:
    """Try, as the current user, what an agent's account must not be able to do to *owner*'s, and its GitHub login's
    role on each of *slugs* (``owner/name``). Raises NotTheAgentUser when the owner or root runs it, and NoSuchUser
    when there is no user *owner*. A probe's own failure is a Result, never an exception."""
    env = os.environ if environ is None else environ
    me, them = os.getuid() if uid is None else uid, _owner(owner)
    if me in (0, them.pw_uid):
        raise NotTheAgentUser("run this as the agent user, not as " + ("root" if me == 0 else owner))
    try:
        return [
            _groups([os.getgid(), *os.getgroups()] if gids is None else gids, them),
            _sudo(run),
            _docker(env, socket),
            _closed("owner's home", Path(them.pw_dir), "chmod 700 it"),
            _closed("host suite file", suite_file, "it holds the shared token: chmod 600 it"),
            _lent(env),
            _secrets(env, home or Path.home()),
            *(_github(s, run) for s in slugs),
        ]
    except KeyError as exc:
        # Past the lookup above, a KeyError is a fault inside a probe (a config key, a malformed repo record). It
        # must never be read as "no user": that sends the operator after a missing account and hides the traceback.
        raise ProbeFault(f"a check raised {type(exc).__name__}: {exc}") from exc


def render(results: Sequence[Result]) -> str:
    bad = sum(not r.ok for r in results)
    return "\n".join([f"{'ok  ' if r.ok else 'FAIL'} {r.name}: {r.detail}" for r in results]
                     + [f"{bad} of {len(results)} failed: don't run agents here yet" if bad else
                        "This account is cut off from the owner's."])
