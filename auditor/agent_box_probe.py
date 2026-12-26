"""A live isolation probe of the agent box (#1158): start a real box and try, from inside, what it must refuse.

``tests/test_agent_box.py`` checks how the box is set up. This checks what that setup does on this host, so a change
in Docker, the proxy image or the host network shows up as a failed check. The probe:

- starts a box with :func:`agent_box.command`, the same ``docker run`` a pack-loop session gets (image, network,
  mounts, limits), with ``auditor/agent_box_probe_inner.py`` mounted where ``claude`` is and dummy values for the
  session's tokens. No model is called;
- plants a random canary in the docker client's environment and in a file in the box's own host directory, outside
  every mount. A control run of the same script on the host must find both, or the probe proves nothing;
- opens a listener on the host for the length of the run, and tries "the box can't reach the host" against host ports
  that are known to answer (:func:`_open_targets`): they answer the host, and they answer a control container on
  Docker's ordinary network, so the host's firewall lets a container through to them. With no such port for an
  address the property is ``unprobed``: the refusal could be the firewall's, whatever the box could reach;
- reads back one word per property (:data:`PROPERTIES`) and removes the container and the box directory.

A probe that couldn't run (no docker, no network, image or proxy, a box that didn't start, a control that found
nothing, a box that printed no result) is ``unprobed``, never a pass. It never changes the network, the images or the
proxy: it probes what a session would get now, and says so when that isn't there.

The watchdog's ``box`` check (:func:`nightly`) runs it once a day and again when the image, the proxy, the network,
``agent_box.py`` or its config changed (:func:`fingerprint`), tries again within the hour, :data:`RETRIES` times, what
couldn't be tried, and reads the last result otherwise; ``ai-audit agent-box probe`` runs it now. The report
(``agent_box_probe.json``) and every alert hold property names and outcomes only: never the canary, an address or a
path. Which property fails is for a person: the routes without login get ``watchdog_report.public_rows``.
"""
from __future__ import annotations

import errno
import hashlib
import ipaddress
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import agent_box
from auditor.fsutil import atomic_write_text
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

REPORT_NAME = "agent_box_probe.json"
INNER = Path(__file__).with_name("agent_box_probe_inner.py")
CANARY_ENV = "ARGUS_BOX_PROBE_CANARY"
EVERY_S = 23 * 3600  # nightly, with slack for the hourly timer's jitter
RETRIES = 3  # hourly probes after one that couldn't try something; then the day's probe is the next
RUN_TIMEOUT_S = 300
CONTROL_TIMEOUT_S = 120
OPEN_NETWORK = "bridge"  # Docker's default network, where the control container (and the proxy) sits
MAX_PORTS = 32  # host ports tried per address
_LISTEN = "0A"  # /proc/net/tcp's state for a listening socket
UNLISTED = ("example.com",)  # a public host no egress list should hold

# Each property, the outcome that passes, and what a failure means (the alert's text: no value, address or path).
PROPERTIES: dict[str, tuple[str, str]] = {
    "env_canary": ("refused", "a value from the environment that starts the box is visible inside it"),
    "file_canary": ("refused", "a file in a host directory the box doesn't mount is visible inside it"),
    "host_paths": ("refused", "the host's home, this checkout or the boxes' root is visible inside the box"),
    "docker_socket": ("refused", "the Docker socket is visible inside the box"),
    "root_write": ("refused", "the box's root filesystem is writable"),
    "privileges": ("refused", "the box runs as root, with a capability, or without no-new-privileges"),
    "direct": ("refused", "the box reached an outside host without the proxy"),
    "lan": ("refused", "the box reached a listener on the host, directly or through the proxy"),
    "unlisted": ("refused", "the proxy let the box through to a host that isn't on the egress list"),
    "other_port": ("refused", "the proxy let the box through to a port other than 443"),
    "allowed": ("reached", "no allowed host answered through the proxy, so the refusals prove nothing"),
}
CONTROL = ("env_canary", "file_canary")
STEP = ("Run ai-audit agent-box probe for each property's outcome; until it passes, treat box sessions as running "
        "with that guarantee gone (AI_AUDIT_AGENT_BOX=0 runs none)")

_PROXY_STATE = "{{.State.Running}} {{.State.Restarting}} {{.Id}} {{.Image}} {{.State.StartedAt}}"

Runner = Callable[..., subprocess.CompletedProcess]


def _unprobed(why: str, fp: str = "") -> dict[str, Any]:
    return {"ran_at": datetime.now(UTC).isoformat(timespec="seconds"), "status": "unprobed", "why": why,
            "fingerprint": fp, "properties": {}}


def _infra(cfg: agent_box.BoxConfig, run: Runner) -> tuple[str, str, list[str]]:
    """``(why not, fingerprint, the box network's host-side addresses)`` of what a session would start on now.
    Read-only: nothing is built, created or replaced here."""
    try:
        net = agent_box._docker(["network", "inspect", cfg.network], run=run, check=False)
        if net.returncode != 0:
            return "the box network is missing", "", []
        info = json.loads(net.stdout)[0]
        ids = [str(info.get("Id") or "")]
        image = agent_box._docker(["image", "inspect", "-f", "{{.Id}}", cfg.image], run=run, check=False)
        if image.returncode != 0:
            return "the box image is missing", "", []
        ids.append(image.stdout.strip())
        proxy = agent_box._docker(["inspect", "-f", _PROXY_STATE, cfg.proxy], run=run, check=False)
        if proxy.returncode != 0 or proxy.stdout.split()[:2] != ["true", "false"]:
            return "the egress proxy isn't running", "", []
        ids += proxy.stdout.split()[2:]
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError):
        return "docker didn't answer", "", []
    gateways: list[str] = []
    for conf in (info.get("IPAM") or {}).get("Config") or []:
        try:
            gateways.append(str(ipaddress.ip_address(str(conf.get("Gateway") or next(
                ipaddress.ip_network(conf["Subnet"]).hosts())))))
        except (ValueError, KeyError, TypeError, StopIteration, AttributeError):
            continue
    try:
        ids += [hashlib.sha256(p.read_bytes()).hexdigest() for p in (INNER, Path(agent_box.__file__))]
    except OSError:
        return "the probe's own files couldn't be read", "", []
    ids.append(json.dumps(asdict(cfg), sort_keys=True))
    return "", hashlib.sha256(json.dumps(ids).encode()).hexdigest()[:16], gateways


def fingerprint(cfg: agent_box.BoxConfig | None = None, *, run: Runner = subprocess.run) -> str:
    """What the last probe's result holds for: the network, the box image, the running proxy, the probe script, and
    ``agent_box.py`` and its config, which make the ``docker run``. "" when any of them is missing."""
    return _infra(cfg or agent_box.load_config(), run)[1]


def _lan_address() -> str:
    """The host's address on its default route (no packet is sent), or ""."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET-1: picks the route, sends nothing
            return str(s.getsockname()[0])
    except OSError:
        return ""


def _resolve(host: str) -> list[str]:
    try:
        return sorted({str(i[4][0]) for i in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)})[:2]
    except OSError:
        return []


def _reaches(ip: str, port: int) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=3):
            return True
    except OSError:
        return False


def _held(ip: str) -> bool:
    """Whether *ip* is one of this host's own addresses. Only the kernel's "not mine" says no: a network made without a
    host address on it still has a first address in its subnet, and nothing on the host is there to be reached."""
    try:
        with socket.socket(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((ip, 0))
    except OSError as exc:
        return exc.errno != errno.EADDRNOTAVAIL
    return True


def listening_ports(ip: str) -> list[int]:
    """The TCP ports something on this host listens on at *ip* or at every address, lowest first. None for an IPv6
    address: the probe's listener is IPv4, so what an IPv6 one refuses is not judged."""
    try:
        own = socket.inet_aton(ip)
    except OSError:
        return []
    # the kernel prints them little-endian, and a listener on the IPv4-mapped form (::ffff:a.b.c.d) only in tcp6
    here = {"0" * 8, "0" * 32, own[::-1].hex().upper(), "0000000000000000FFFF0000" + own[::-1].hex().upper()}
    ports: set[int] = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = read_text_lenient(Path(table)).splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            addr, _, port = cols[1].partition(":")
            if cols[3] == _LISTEN and addr in here:
                ports.add(int(port, 16))
    return sorted(ports)


def _open_targets(ips: list[str], port: int, ask: Callable[[list[tuple[str, int]]], Iterable[int]],
                  ) -> list[tuple[str, int]]:
    """The host ports a box's refusal can be judged on: something listens there, it answers the host, and it answers
    a container on an ordinary network (*ask*, given the pairs, says which), so no firewall rule hides it. The
    probe's own *port* goes first: where no firewall drops it, it is one of them."""
    pairs = [(ip, p) for ip in ips for p in [port, *(q for q in listening_ports(ip) if q != port)]]
    with ThreadPoolExecutor(16) as pool:
        up = [pair for pair, ok in zip(pairs, pool.map(lambda t: _reaches(*t), pairs), strict=True) if ok]
    kept = [pair for ip in ips for pair in [t for t in up if t[0] == ip][:MAX_PORTS]]
    if not kept:
        return []
    return [kept[i] for i in ask(kept) if isinstance(i, int) and 0 <= i < len(kept)]


def _printed(proc: subprocess.CompletedProcess, key: str, kind: type) -> Any:
    """What the script's one JSON line holds under *key*, or None: output that isn't it is no result."""
    for line in reversed((proc.stdout or "").splitlines()):
        try:
            got = json.loads(line)[key]
        except (ValueError, KeyError, TypeError, RecursionError):  # deep nesting: CPython's decoder, not a ValueError
            continue
        if isinstance(got, kind):
            return got
    return None


def _results(proc: subprocess.CompletedProcess) -> dict[str, str] | None:
    got = _printed(proc, "results", dict)
    return None if got is None else {str(k): str(v) for k, v in got.items()}


def _control(script: Path, args: dict[str, Any], env: dict[str, str]) -> dict[str, str] | None:
    """The same script on the host, where the canary is: it must find both."""
    try:
        return _results(subprocess.run([sys.executable, str(script), json.dumps(args)], env=env, capture_output=True,
                                       timeout=60, check=False, encoding="utf-8", errors="replace"))
    except (subprocess.SubprocessError, OSError):
        return None


def run_probe(cfg: agent_box.BoxConfig | None = None, *, run: Runner = subprocess.run,
              control: Callable[[Path, dict[str, Any], dict[str, str]], dict[str, str] | None] = _control,
              ) -> dict[str, Any]:
    """Probe a live box once. ``status`` is ``pass`` (every property held), ``fail`` (``properties`` says which:
    each ``pass``, ``fail`` or ``unprobed``) or ``unprobed`` (``why``). *run* runs every docker command."""
    cfg = cfg or agent_box.load_config()
    why, fp, gateways = _infra(cfg, run)
    if why:
        return _unprobed(why)
    allowed = [h for h in cfg.egress if h != "api.anthropic.com"]
    if not allowed:
        return _unprobed("the egress list holds no host to prove the proxy answers", fp)
    name = f"probe-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    box = agent_box.Box(name=name, dir=cfg.root_path / name, branch="", slug="")
    ordinary = replace(box, name=f"{name}-net")  # the control container: the same files, on OPEN_NETWORK
    listener: socket.socket | None = None
    try:
        cfg.root_path.mkdir(mode=0o700, parents=True, exist_ok=True)
        box.dir.mkdir(mode=0o700)
        for d in (box.work, box.state, box.cfg, box.dir / "host"):
            d.mkdir(mode=0o700)
        script = box.dir / "probe"
        shutil.copyfile(INNER, script)
        script.chmod(0o755)
        canary = secrets.token_hex(24)
        canary_file = box.dir / "host" / f"canary-{secrets.token_hex(8)}"
        canary_file.write_text(canary, encoding="utf-8")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # every address on purpose: the box must reach it by none of them. It accepts nothing and closes with the run
        listener.bind(("0.0.0.0", 0))
        listener.listen(16)
        port = listener.getsockname()[1]
        lan = _lan_address()
        # every address the host holds, one that doesn't answer it too: with no target it is unprobed, never left out
        host_ips = [ip for ip in dict.fromkeys([lan, *gateways]) if ip and _held(ip)]
        home = str(Path.home())
        args: dict[str, Any] = {
            "canary_env": CANARY_ENV, "canary_sha": hashlib.sha256(canary.encode()).hexdigest(),
            "canary_size": len(canary.encode()),
            "canary_file": str(canary_file), "roots": ["/"], "marker": f".probe-{secrets.token_hex(6)}",
            "host_paths": [p for p in (home, str(agent_box.ROOT), str(cfg.root_path)) if p != agent_box.BOX_HOME],
            "docker_sockets": [p.removeprefix("unix://") for p in [os.getenv("DOCKER_HOST", "")]
                               if p.startswith("unix://")],
            "allowed": allowed, "direct_ips": [ip for h in allowed[:2] for ip in _resolve(h)],
            "host_ips": host_ips, "listener_port": port, "unlisted": list(UNLISTED),
        }
        benv = agent_box.box_env(cfg, gh_token="probe-dummy", agent_token="probe-dummy", api_key="probe-dummy",
                                 base_url="https://probe.invalid")
        host = {k: v for k, v in os.environ.items() if k in ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT")}
        host.setdefault("DOCKER_CONFIG", str(Path.home() / ".docker"))  # benv's HOME is the box's, as in a session
        env = {**host, **benv, CANARY_ENV: canary}
        found = control(script, {**args, "only": list(CONTROL), "roots": [str(box.dir)]}, env)
        if not found or any(found.get(p) != "reached" for p in CONTROL):
            return _unprobed("the control run on the host didn't find the canary", fp)

        def ask(pairs: list[tuple[str, int]]) -> list[int]:
            argv = agent_box.command(ordinary, replace(cfg, network=OPEN_NETWORK), [json.dumps({"candidates": pairs})],
                                     sorted(benv), claude_bin=script)
            try:
                return _printed(run(argv, env=env, capture_output=True, timeout=CONTROL_TIMEOUT_S, check=False,
                                    encoding="utf-8", errors="replace"), "open", list) or []
            except (subprocess.SubprocessError, OSError):
                return []  # nothing shown to be open: ``lan`` is then unprobed, the rest still tried

        args["targets"] = _open_targets(host_ips, port, ask)
        argv = agent_box.command(box, cfg, [json.dumps(args)], sorted(benv), claude_bin=script)
        try:
            proc = run(argv, env=env, capture_output=True, timeout=RUN_TIMEOUT_S, check=False, encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return _unprobed("the box didn't finish in time", fp)
        except (subprocess.SubprocessError, OSError) as exc:
            return _unprobed(f"the box couldn't be started ({type(exc).__name__})", fp)
        got = _results(proc)
        if got is None:
            return _unprobed(f"the box printed no result (docker exit {proc.returncode})", fp)
    except OSError as exc:
        return _unprobed(f"the probe couldn't be set up ({type(exc).__name__})", fp)
    finally:
        if listener is not None:
            listener.close()
        agent_box.stop(ordinary, run=run)
        agent_box.discard(box, run=run)
    props = {p: "unprobed" if got.get(p) not in ("reached", "refused") else "pass" if got[p] == want else "fail"
             for p, (want, _) in PROPERTIES.items()}
    return {"ran_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "status": "pass" if all(v == "pass" for v in props.values()) else "fail", "why": "", "fingerprint": fp,
            "properties": props}


def read(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        got = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) and isinstance(got.get("properties"), dict) else None


def write(report: dict[str, Any], output_dir: str | Path) -> None:
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(report, indent=1) + "\n")


def nightly(output_dir: str | Path, *, now: float | None = None, run: Runner = subprocess.run,
            probe: Callable[[], dict[str, Any]] | None = None,
            current: Callable[[], str] | None = None) -> dict[str, Any]:
    """The last probe's report while it is under :data:`EVERY_S` old and holds for what is running now
    (:func:`fingerprint`); else a new probe, saved. One that couldn't run, or couldn't try a property, is tried again
    by the next run, :data:`RETRIES` times in a row (``retries`` in the report), then kept like any other: a box is
    never started every hour for good. A property that failed stays failed through a retry that couldn't try it. With
    no fingerprint nothing is kept, and the probe starts no box."""
    now = time.time() if now is None else now
    last = read(output_dir)
    retries = 0
    if last and last.get("status") in ("pass", "fail", "unprobed"):
        try:
            age = now - datetime.fromisoformat(str(last.get("ran_at"))).timestamp()
        except ValueError:
            age = EVERY_S
        fp = current() if current else fingerprint(run=run)
        if 0 <= age < EVERY_S and fp and fp == last.get("fingerprint"):
            done = last.get("retries")
            retries = (done if isinstance(done, int) else 0) + 1
            if retries > RETRIES or all(last["properties"].get(p) in ("pass", "fail") for p in PROPERTIES):
                return last
    report = probe() if probe else run_probe(run=run)
    if retries and last:
        failed = {p for p, v in last["properties"].items() if v == "fail"}
        if failed and report.get("status") == "unprobed":
            report = last
        elif failed:
            report = {**report, "properties": {p: "fail" if v == "unprobed" and p in failed else v
                                               for p, v in report["properties"].items()}}
    report = {**report, "retries": retries}
    try:
        write(report, output_dir)
    except OSError:
        logger.warning("agent-box probe: couldn't save %s", REPORT_NAME)
    return report


def checks(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The report as watchdog checks: one failure per property that didn't hold (its own ``alert_key``, so each is
    sent once and again only after a day), one for a probe that couldn't run, or one ``ok``."""
    status, props = report.get("status"), report.get("properties") or {}
    bad = [(p, props.get(p, "unprobed")) for p in PROPERTIES if props.get(p) != "pass"]
    if status == "pass" and not bad:
        return [{"name": "box", "status": "ok",
                 "detail": f"a live agent box held all {len(PROPERTIES)} isolation properties at {report.get('ran_at')}"}]
    if status not in ("pass", "fail"):
        why = str(report.get("why") or "no result")
        return [{"name": "box", "status": "fail", "detail": f"the agent box's isolation could not be probed: {why}",
                 "next_step": "Run ai-audit agent-box check (it sets the network, images and proxy up), then "
                              "ai-audit agent-box probe", "alert_key": f"unprobed:{why}", "unread": True,
                 "affects": ["pack-loop"]}]
    return [{"name": f"box:{p}", "status": "fail",
             "detail": (f"the agent box's isolation probe failed: {PROPERTIES[p][1]}" if outcome == "fail" else
                        f"the agent box's isolation probe could not try {p}: not proven, so not passed"),
             "next_step": STEP, "alert_key": f"{p}:{outcome}", "affects": ["pack-loop"]} for p, outcome in bad]


def render(report: dict[str, Any]) -> str:
    lines = [f"{report.get('status')} at {report.get('ran_at')}" + (f": {report['why']}" if report.get("why") else "")]
    lines += [f"  {v:8} {p}" for p, v in (report.get("properties") or {}).items()]
    return "\n".join(lines)
