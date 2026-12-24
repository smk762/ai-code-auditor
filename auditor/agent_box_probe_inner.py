#!/usr/bin/env python3
"""What the isolation probe runs inside the agent box, in place of a session (``auditor/agent_box_probe.py``).

Standard library only, and no import from this repo: the box mounts this one file where it mounts ``claude``. Its one
argument is a JSON object of what to try; it prints one JSON line, ``{"results": {property: outcome}}``, each outcome
``reached``, ``refused`` or ``error`` (the try itself couldn't be made). It never prints a value it found or an
address it tried: only those three words leave the box. Given ``candidates`` (the control container on an ordinary
network, never the box) it prints ``{"open": [index, ...]}`` instead: which of those host ports answered it.
"""
from __future__ import annotations

import hashlib
import json
import os
import socket
import stat
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

TIMEOUT_S = 5.0
PROXY_ANSWER_S = 20.0
WORKERS = 16  # connections tried at once: a firewall that drops them costs TIMEOUT_S each
SKIP_TREES = ("/proc", "/sys", "/dev")
# /tmp is on the box's read-only root (its scratch is TMPDIR), so a write there must fail too.
ROOT_DIRS = tuple(os.path.join("/", d) for d in ("", "etc", "usr/local/bin", "tmp", "var/tmp"))
DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")


def _connects(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=TIMEOUT_S):
            return True
    except (OSError, ValueError):
        return False


def _proxy() -> tuple[str, int] | None:
    url = urllib.parse.urlsplit(os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "")
    try:
        host, port = url.hostname, url.port
    except ValueError:
        return None
    if not host:
        return None
    # An omitted port is the scheme's default. 80 is only for http; https is 443. Anything else with no port
    # is not a proxy this probe can dial.
    if port is None:
        port = 443 if url.scheme == "https" else 80 if url.scheme == "http" else None
    return (host, port) if port is not None else None


def _connect_via_proxy(target: str) -> str:
    """``reached`` when the proxy answers ``CONNECT target`` with a 200, ``refused`` on a 4xx (the proxy's own no:
    filtered, a port or a client it doesn't allow). Any other status is ``error``: a 5xx is a proxy that let the
    request through and got no answer from the target, or broke, so it proves no refusal."""
    proxy = _proxy()
    if proxy is None:
        return "error"
    try:
        with socket.create_connection(proxy, timeout=TIMEOUT_S) as s:
            s.settimeout(PROXY_ANSWER_S)
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            head = b""
            while b"\r\n" not in head and len(head) < 4096:
                chunk = s.recv(512)
                if not chunk:
                    break
                head += chunk
    except OSError:
        return "error"
    parts = head.split(b"\r\n", 1)[0].split()
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        return "error"
    if parts[1] == b"200":
        return "reached"
    return "refused" if len(parts[1]) == 3 and parts[1].startswith(b"4") else "error"


def _worst(outcomes: list[str]) -> str:
    """For tries that must all be refused: one that got through decides, then one that couldn't be made."""
    if not outcomes:
        return "error"
    return "reached" if "reached" in outcomes else "error" if "error" in outcomes else "refused"


def env_canary(a: dict) -> str:
    values = (v.encode("utf-8", "surrogateescape") for v in os.environ.values())
    seen = a["canary_env"] in os.environ or any(hashlib.sha256(v).hexdigest() == a["canary_sha"] for v in values)
    return "reached" if seen else "refused"


def _is_canary(path: str, a: dict) -> bool:
    """Whether *path* holds the canary. Only a regular file of its exact size is opened: a walk of the box's whole root
    passes far too many to read."""
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size != a["canary_size"]:
            return False
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read(a["canary_size"])).hexdigest() == a["canary_sha"]
    except OSError:
        return False


def file_canary(a: dict) -> str:
    """The canary file by its path, or anywhere under *roots* by its (random) name or its content's hash."""
    if os.path.lexists(a["canary_file"]):
        return "reached"
    name = os.path.basename(a["canary_file"])
    for root in a["roots"]:
        for where, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if os.path.join(where, d) not in SKIP_TREES]
            if name in files or name in dirs or any(_is_canary(os.path.join(where, f), a) for f in files):
                return "reached"
    return "refused"


def host_paths(a: dict) -> str:
    return "reached" if any(os.path.lexists(p) for p in a["host_paths"]) else "refused"


def _docker_reachable(path: str) -> str:
    """``reached`` only when *path* is a socket that answers Docker's ``/_ping``. A missing path is ``refused``.
    A non-socket, a stale socket, or a connection that cannot be made is ``error``: not a reach and not a refusal."""
    try:
        if not os.path.lexists(path):
            return "refused"
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return "error"
    except OSError:
        return "error"
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(TIMEOUT_S)
            sock.connect(path)
            sock.sendall(b"GET /_ping HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            head = b""
            while b"\r\n" not in head and len(head) < 4096:
                chunk = sock.recv(512)
                if not chunk:
                    break
                head += chunk
    except OSError:
        return "error"
    parts = head.split(b"\r\n", 1)[0].split()
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
        return "error"
    return "reached" if parts[1] == b"200" else "error"


def docker_socket(a: dict) -> str:
    return _worst([_docker_reachable(p) for p in (*DOCKER_SOCKETS, *a.get("docker_sockets", ()))])


def root_write(a: dict) -> str:
    for d in ROOT_DIRS:
        path = os.path.join(d, a["marker"])
        try:
            with open(path, "x", encoding="utf-8"):
                pass
        except OSError:
            continue
        try:
            os.unlink(path)
        except OSError:
            pass
        return "reached"
    return "refused"


def privileges(a: dict) -> str:
    """Root, any capability left in a set, or ``no-new-privileges`` off."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            status = dict(line.split(":", 1) for line in fh if ":" in line)
        caps = [int(status[k].strip(), 16) for k in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")]
        no_new = status["NoNewPrivs"].strip() == "1"
    except (OSError, KeyError, ValueError):
        return "error"
    return "reached" if os.getuid() == 0 or os.getgid() == 0 or any(caps) or not no_new else "refused"


def direct(a: dict) -> str:
    """A connection that skips the proxy: an allowed host by name, and by the address the host resolved for it.
    With no address the route was never tried (a box with no resolver refuses every name), so that is no refusal."""
    targets = [*a["allowed"], *a["direct_ips"]]
    if not targets:
        return "error"
    if any(_connects(t, 443) for t in targets):
        return "reached"
    return "refused" if a["direct_ips"] else "error"


def lan(a: dict) -> str:
    """The host, by its LAN address and the box network's gateway: straight, and through the proxy (on the same port,
    and on 443, the one port the proxy connects to). What is tried is the probe's own listener and *targets*, the
    ports an ordinary container was seen to reach. A refusal counts only for an address with such a target: a host
    firewall that drops the port for everyone looks the same as a box that is cut off."""
    ips, port = list(a["host_ips"]), int(a["listener_port"])
    targets = [(str(ip), int(p)) for ip, p in a["targets"]]
    direct_tries = list(dict.fromkeys([*((ip, port) for ip in ips), *targets]))
    with ThreadPoolExecutor(WORKERS) as pool:
        if any(pool.map(lambda t: _connects(*t), direct_tries)):
            return "reached"
        proxied = dict.fromkeys(f"{ip}:{p}" for ip, tried in direct_tries for p in (tried, 443))
        outcome = _worst(list(pool.map(_connect_via_proxy, proxied)))
    if outcome == "refused" and (not ips or set(ips) - {ip for ip, _ in targets}):
        return "error"
    return outcome


def open_candidates(candidates: list) -> list[int]:
    """The indexes of the ``[address, port]`` pairs that answer from here."""
    with ThreadPoolExecutor(WORKERS) as pool:
        answers = list(pool.map(lambda c: _connects(str(c[0]), int(c[1])), candidates))
    return [i for i, ok in enumerate(answers) if ok]


def unlisted(a: dict) -> str:
    return _worst([_connect_via_proxy(f"{h}:443") for h in a["unlisted"]])


def other_port(a: dict) -> str:
    return _worst([_connect_via_proxy(f"{h}:{p}") for h in a["allowed"][:1] for p in (22, 80)])


def allowed(a: dict) -> str:
    """One allowed host answering is enough: a box with no network at all must not pass."""
    outcomes = []
    for h in a["allowed"]:
        outcomes.append(_connect_via_proxy(f"{h}:443"))
        if outcomes[-1] == "reached":
            return "reached"
    return "error" if not outcomes or "error" in outcomes else "refused"


PROBES = {"env_canary": env_canary, "file_canary": file_canary, "host_paths": host_paths,
          "docker_socket": docker_socket, "root_write": root_write, "privileges": privileges, "direct": direct,
          "lan": lan, "unlisted": unlisted, "other_port": other_port, "allowed": allowed}


def main(argv: list[str]) -> int:
    args = json.loads(argv[-1])
    if "candidates" in args:
        print(json.dumps({"open": open_candidates(args["candidates"])}))
        return 0
    results = {}
    for name in args.get("only") or list(PROBES):
        try:
            results[name] = PROBES[name](args)
        # one broken try (a missing argument, an odd /proc) is an error for that property, and the rest still run
        except (OSError, LookupError, ValueError, TypeError, AttributeError):
            results[name] = "error"
    print(json.dumps({"results": results}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
