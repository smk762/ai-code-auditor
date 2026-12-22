"""Run a child process so a timeout kills everything it started, not just the child itself.

``subprocess.run(..., timeout=...)`` kills only the direct child: pytest's workers, a test's own
servers or pip's build backends keep running, holding CPU, ports and temp dirs. ``run`` starts the
child in a new session (its own process group) and, on timeout, kills the whole group before
re-raising ``TimeoutExpired``, so callers keep their existing ``except`` clauses. On a normal exit
the group is killed too, so nothing the child left behind outlives the call."""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import sys
from typing import Any

from auditor import tripwire

logger = logging.getLogger(__name__)

# How long output is still collected after the group was killed, and then how long the child is waited for. A
# daemon that left the group (setsid, a double fork) keeps the pipes open, and reading them to EOF would wait on it
# forever; so would reaping a child the kill didn't end (one running as another user).
DRAIN_TIMEOUT_S = 5.0


def run(cmd: list[str], *, input: str | bytes | None = None, timeout: float | None = None, check: bool = False,
        capture_output: bool = False, **kwargs: Any) -> subprocess.CompletedProcess:
    if capture_output:
        kwargs.setdefault("stdout", subprocess.PIPE)
        kwargs.setdefault("stderr", subprocess.PIPE)
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
        text_mode = any(kwargs.get(k) for k in ("text", "universal_newlines", "encoding", "errors"))
        if isinstance(input, str) and not text_mode:
            input = input.encode()  # a binary stdin pipe takes bytes; failing in communicate() is after the spawn
    # No ``with``: Popen's own exit waits on the child with no timeout. ``release`` is that exit, bounded.
    proc = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    try:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            out, err = stop(proc)
            raise subprocess.TimeoutExpired(cmd, timeout, output=tripwire.screen(out),
                                            stderr=tripwire.screen(err)) from None
        except BaseException:
            kill_group(proc)
            raise
        # A clean exit can still leave descendants in the group (a test's server, a build backend that
        # detached its output): they would hold ports and temp dirs into the next run.
        kill_group(proc)
    finally:
        release(proc)
    # under validate_patch: a decoy or host secret in the output is recorded and blanked (auditor/tripwire.py)
    result = subprocess.CompletedProcess(cmd, proc.returncode, tripwire.screen(out), tripwire.screen(err))
    if check:
        result.check_returncode()
    return result


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass


def stop(proc: subprocess.Popen) -> tuple[Any, Any]:
    """Kill *proc*'s group and give what it wrote, waiting at most ``DRAIN_TIMEOUT_S`` for it: the way to end a
    child that ran out of time. ``(None, None)`` when something outside the group still holds the pipes: what was
    read so far is dropped. The caller still calls :func:`release`."""
    kill_group(proc)
    try:
        return proc.communicate(timeout=DRAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, None


def release(proc: subprocess.Popen) -> None:
    """Close *proc*'s pipes and reap it, as leaving ``with Popen(...)`` does, but waiting at most
    ``DRAIN_TIMEOUT_S``. A child that is still running then (never killed, or a kill that didn't land) is left
    behind and logged, never waited for."""
    for pipe in (proc.stdout, proc.stderr, proc.stdin):
        if pipe is not None:
            with contextlib.suppress(OSError):  # stdin's flush to a child that is gone
                pipe.close()
    try:
        proc.wait(timeout=DRAIN_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        logger.warning("child %s is still running %ss after its pipes were closed: left unreaped", proc.pid,
                       DRAIN_TIMEOUT_S)


_PR_SET_PDEATHSIG = 1  # prctl(2)


def end_with_parent(parent_pid: int) -> None:
    """Called from the main thread of a child in its own process group: have the kernel interrupt it (SIGINT) when *parent_pid*, the
    process that started it, ends in any way, a SIGKILL included. The parent's thread that started it must live as
    long as the wait on it does: the kernel watches that thread. Linux only; elsewhere this does nothing."""
    if sys.platform != "linux":
        return
    import ctypes

    # a parent started in the background (``nohup ... &``) hands down an ignored SIGINT
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_PDEATHSIG, signal.SIGINT, 0, 0, 0) != 0:
        logger.warning("not tied to process %s: %s", parent_pid, os.strerror(ctypes.get_errno()))
    if os.getppid() != parent_pid:  # it ended before the call above
        raise KeyboardInterrupt(f"process {parent_pid}, which started this one, has ended")


# What a child running code under audit may see of the host env. Everything else (API keys, the
# API token, DATABASE_URL, the RAG ingest URL and its signing secret, GITHUB_TOKEN, AI_AUDIT_*
# service config) stays out: a patch's tests are untrusted code, and a test that finds a live
# service URL in its env calls the real service (a RAG send that blocks for minutes while the GPU
# is busy, or worse, writes into the real collection).
_CHILD_ENV_KEEP = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LANGUAGE", "TZ",
    "TMPDIR", "TMP", "TEMP",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "PIP_CERT", "NODE_EXTRA_CA_CERTS",
    "PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_TRUSTED_HOST", "PIP_CACHE_DIR",
    "npm_config_cache", "npm_config_registry",
    "GOPATH", "GOCACHE", "GOMODCACHE", "GOFLAGS", "GOPROXY", "CARGO_HOME", "RUSTUP_HOME",
})


def child_env(**extra: str) -> dict[str, str]:
    """A minimal env for a child that runs audited code (tests, installs, checks): the allowlist
    above from the host env, the locale's ``LC_*``, then *extra*."""
    env = {k: v for k, v in os.environ.items() if k in _CHILD_ENV_KEEP or k.startswith("LC_")}
    # The container's uid has no passwd entry, so getpass.getuser() raises unless these name someone
    # (torch's inductor calls it at import: argus-echo's miso tests errored at collection only here).
    for key in ("USER", "LOGNAME"):
        env.setdefault(key, "validate")
    if (wire := tripwire.active()) is not None:
        # under validate_patch: the decoy HOME, and a TMPDIR and npm cache of the run's own (the only
        # places outside the tree a confined run may write, netns.fs_paths); never the host's
        env.update(HOME=str(wire.home), TMPDIR=str(wire.tmp), TMP=str(wire.tmp), TEMP=str(wire.tmp),
                   npm_config_cache=str(wire.tmp / "npm-cache"))
    env.update(extra)
    return env
