"""The agent box's live isolation probe (#1158): `auditor/agent_box_probe.py` with a fake container runner."""
from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from auditor import agent_box, watchdog
from auditor import agent_box_probe as probe
from auditor import agent_box_probe_inner as inner

GOOD = {p: want for p, (want, _) in probe.PROPERTIES.items()}
T0 = 1_800_000_000.0
LISTENING, HELD = probe.listening_ports, probe._held


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "_resolve", lambda host: ["192.0.2.7"])
    monkeypatch.setattr(probe, "_lan_address", lambda: "192.0.2.10")
    monkeypatch.setattr(probe, "listening_ports", lambda ip: [22])
    monkeypatch.setattr(probe, "_reaches", lambda ip, port: True)
    monkeypatch.setattr(probe, "_held", lambda ip: True)


def _cfg(tmp_path: Path) -> agent_box.BoxConfig:
    return agent_box.BoxConfig(egress=("github.com", "api.anthropic.com"), root=str(tmp_path / "boxes"))


class FakeDocker:
    """Docker as the probe uses it: three inspects, a ``docker run`` of the control container on the ordinary network
    (*opens* says which host ports answer it; None: it fails), one of the box that prints *results*, and ``rm -f``."""

    def __init__(self, results: dict[str, str] | None = None, *, missing: str = "", proxy: str = "true false",
                 run_exit: int = 0, run_raises: BaseException | None = None, stdout: str | None = None,
                 image_id: str = "sha256:img", opens=lambda ip, port: True) -> None:
        self.opens = opens
        self.results, self.missing, self.proxy, self.run_exit = results, missing, proxy, run_exit
        self.run_raises, self.stdout, self.image_id = run_raises, stdout, image_id
        self.calls: list[list[str]] = []
        self.run_env: dict[str, str] = {}
        self.seen_in_box: dict[str, bool] = {}

    def __call__(self, argv: list[str], **kw) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        args = argv[1:]

        def done(code: int = 0, out: str = "") -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(argv, code, out, "")

        if args[:2] == ["network", "inspect"]:
            if self.missing == "network":
                return done(1)
            return done(0, json.dumps([{"Id": "net1", "Internal": True,
                                        "IPAM": {"Config": [{"Subnet": "198.51.100.0/24"}]}}]))
        if args[:2] == ["image", "inspect"]:
            return done(1) if self.missing == "image" else done(0, self.image_id + "\n")
        if args[0] == "inspect":
            return done(1) if self.missing == "proxy" else done(0, f"{self.proxy} cid sha256:pimg 2026-01-01T00:00:00Z\n")
        if args[0] == "run" and args[args.index("--network") + 1] == probe.OPEN_NETWORK:
            pairs = json.loads(argv[-1])["candidates"]
            if self.opens is None:
                return done(125)
            return done(0, json.dumps({"open": [i for i, t in enumerate(pairs) if self.opens(*t)]}) + "\n")
        if args[0] == "run":
            self.run_env = dict(kw.get("env") or {})
            mounts = [argv[i + 1].split(":")[0] for i, a in enumerate(argv) if a == "-v"]
            self.seen_in_box = {m: Path(m).exists() for m in mounts}
            if self.run_raises is not None:
                raise self.run_raises
            if self.stdout is not None:
                return done(self.run_exit, self.stdout)
            return done(self.run_exit, "" if self.results is None else json.dumps({"results": self.results}) + "\n")
        if args[:2] == ["rm", "-f"]:
            return done()
        raise AssertionError(f"the probe ran an unexpected docker command: {args[:3]}")

    @property
    def run_argv(self) -> list[str]:
        return next(c for c in self.calls if c[1] == "run" and probe.OPEN_NETWORK not in c)


def _left_behind(tmp_path: Path) -> list[Path]:
    return list((tmp_path / "boxes").glob("*")) if (tmp_path / "boxes").is_dir() else []


def test_a_box_that_holds_every_property_passes_and_is_started_as_a_session_is(tmp_path: Path) -> None:
    cfg, docker = _cfg(tmp_path), FakeDocker(GOOD)
    report = probe.run_probe(cfg, run=docker)

    assert report["status"] == "pass" and set(report["properties"].values()) == {"pass"}
    assert set(report["properties"]) == set(probe.PROPERTIES) == set(inner.PROBES)
    argv = docker.run_argv
    box = agent_box.Box(name=argv[argv.index("--name") + 1].removeprefix("argus-box-"), dir=Path("/x"), branch="",
                        slug="")
    # the session's own docker run, with the probe script where claude is: nothing loosened, nothing added
    script = argv[argv.index("/work") - 2].split(":")[0]
    box.dir = Path(script).parent
    env_names = [argv[i + 1] for i, a in enumerate(argv) if a == "-e"]
    assert argv == agent_box.command(box, cfg, [argv[-1]], env_names, claude_bin=script)
    assert Path(script).name == "probe" and all(docker.seen_in_box.values())
    # no model call can be made: the tokens are dummies, and the host's environment isn't handed on
    assert {docker.run_env[k] for k in ("GH_TOKEN", "AI_AUDIT_AGENT_TOKEN", "ANTHROPIC_API_KEY")} == {"probe-dummy"}
    assert probe.CANARY_ENV not in env_names and set(docker.run_env) <= {*env_names, probe.CANARY_ENV, "PATH",
                                                                         "DOCKER_HOST", "DOCKER_CONFIG",
                                                                         "DOCKER_CONTEXT"}


def test_the_canary_is_planted_on_the_host_and_never_leaves_the_probe(tmp_path: Path) -> None:
    docker = FakeDocker(GOOD)
    report = probe.run_probe(_cfg(tmp_path), run=docker)

    canary = docker.run_env[probe.CANARY_ENV]
    args = json.loads(docker.run_argv[-1])
    assert len(canary) >= 32 and canary not in json.dumps(docker.calls) and canary not in json.dumps(report)
    # the canary file is in the box's host directory, which no mount covers
    mounts = [a.split(":")[0] for i, a in enumerate(docker.run_argv) if docker.run_argv[i - 1] == "-v"]
    assert not any(Path(args["canary_file"]).is_relative_to(m) for m in mounts)
    text = json.dumps([report, probe.checks(report), probe.render(report)])
    assert not any(str(v) in text for v in (args["canary_file"], *args["host_paths"], *args["host_ips"],
                                            *args["direct_ips"], args["listener_port"]))


def test_the_probe_removes_its_container_and_its_directory(tmp_path: Path) -> None:
    docker = FakeDocker(GOOD)
    probe.run_probe(_cfg(tmp_path), run=docker)

    name = docker.run_argv[docker.run_argv.index("--name") + 1]
    assert "--rm" in docker.run_argv and ["docker", "rm", "-f", name] in docker.calls
    assert _left_behind(tmp_path) == []
    # and it changed nothing a session shares: no build, no network or proxy made or replaced
    assert {c[1] for c in docker.calls} <= {"network", "image", "inspect", "run", "rm"}
    assert not any(c[1:3] in (["network", "create"], ["network", "connect"]) for c in docker.calls)
    assert [c for c in docker.calls if c[1] == "rm"] == [["docker", "rm", "-f", f"{name}-net"],
                                                         ["docker", "rm", "-f", name]]
    started = [c[c.index("--name") + 1] for c in docker.calls if c[1] == "run"]
    assert started == [f"{name}-net", name] and all("--rm" in c for c in docker.calls if c[1] == "run")


@pytest.mark.parametrize("prop", list(probe.PROPERTIES))
def test_each_property_that_does_not_hold_fails_the_probe_by_name(tmp_path: Path, prop: str) -> None:
    loosened = {**GOOD, prop: "refused" if GOOD[prop] == "reached" else "reached"}
    report = probe.run_probe(_cfg(tmp_path), run=FakeDocker(loosened))

    assert report["status"] == "fail"
    assert [p for p, v in report["properties"].items() if v != "pass"] == [prop] and report["properties"][prop] == "fail"
    checks = probe.checks(report)
    assert [(c["name"], c["status"], c["alert_key"]) for c in checks] == [(f"box:{prop}", "fail", f"{prop}:fail")]
    assert probe.PROPERTIES[prop][1] in checks[0]["detail"]
    assert _left_behind(tmp_path) == []


@pytest.mark.parametrize("outcome", ["error", "maybe", None])
def test_a_property_the_box_could_not_try_is_not_a_pass(tmp_path: Path, outcome: str | None) -> None:
    got = {p: v for p, v in GOOD.items() if p != "lan"} | ({"lan": outcome} if outcome else {})
    report = probe.run_probe(_cfg(tmp_path), run=FakeDocker(got))

    assert report["status"] == "fail" and report["properties"]["lan"] == "unprobed"
    assert [(c["name"], c["status"]) for c in probe.checks(report)] == [("box:lan", "fail")]


@pytest.mark.parametrize("docker", [
    FakeDocker(GOOD, missing="network"), FakeDocker(GOOD, missing="image"), FakeDocker(GOOD, missing="proxy"),
    FakeDocker(GOOD, proxy="true true"), FakeDocker(GOOD, proxy="false false"),
    FakeDocker(None, run_exit=125), FakeDocker(GOOD, run_raises=FileNotFoundError("docker")),
    FakeDocker(GOOD, run_raises=subprocess.TimeoutExpired("docker", 300)),
    FakeDocker(GOOD, stdout="not json\n"), FakeDocker(GOOD, stdout='{"results": "all fine"}\n'),
    FakeDocker(GOOD, stdout="[" * 100_000 + "\n"),  # nested too deep for json: RecursionError, no result
], ids=["no-network", "no-image", "no-proxy", "proxy-restarting", "proxy-stopped", "docker-125", "no-docker",
        "timeout", "garbage", "wrong-shape", "too-deep"])
def test_a_box_that_cannot_be_started_is_could_not_probe_never_a_pass(tmp_path: Path, docker: FakeDocker) -> None:
    docker.calls.clear()
    report = probe.run_probe(_cfg(tmp_path), run=docker)

    assert report["status"] == "unprobed" and report["why"] and report["properties"] == {}
    checks = probe.checks(report)
    assert [(c["name"], c["status"]) for c in checks] == [("box", "fail")]
    assert "could not be probed" in checks[0]["detail"] and checks[0]["alert_key"].startswith("unprobed:")
    assert _left_behind(tmp_path) == []


def test_docker_not_answering_at_all_is_could_not_probe(tmp_path: Path) -> None:
    def down(argv, **kw):
        raise FileNotFoundError("docker")

    report = probe.run_probe(_cfg(tmp_path), run=down)
    assert (report["status"], report["why"]) == ("unprobed", "docker didn't answer")
    assert probe.fingerprint(_cfg(tmp_path), run=down) == ""


def test_a_control_run_that_does_not_find_the_canary_starts_no_box(tmp_path: Path) -> None:
    for found in (None, {"env_canary": "reached", "file_canary": "refused"}, {"env_canary": "reached"}):
        docker = FakeDocker(GOOD)
        report = probe.run_probe(_cfg(tmp_path), run=docker, control=lambda script, args, env, f=found: f)
        assert report["status"] == "unprobed" and "control" in report["why"]
        assert not any(c[1] == "run" for c in docker.calls) and _left_behind(tmp_path) == []


def test_an_egress_list_with_nothing_to_reach_is_could_not_probe(tmp_path: Path) -> None:
    cfg = agent_box.BoxConfig(egress=("api.anthropic.com",), root=str(tmp_path / "boxes"))
    assert probe.run_probe(cfg, run=FakeDocker(GOOD))["status"] == "unprobed"


def test_a_report_missing_a_property_or_its_status_is_never_ok() -> None:
    passed = {"status": "pass", "ran_at": "t", "properties": dict.fromkeys(probe.PROPERTIES, "pass")}
    assert [c["status"] for c in probe.checks(passed)] == ["ok"]
    short = {**passed, "properties": {p: "pass" for p in probe.PROPERTIES if p != "direct"}}
    assert [(c["name"], c["status"]) for c in probe.checks(short)] == [("box:direct", "fail")]
    assert [c["status"] for c in probe.checks({"properties": passed["properties"]})] == ["fail"]
    assert [c["status"] for c in probe.checks({})] == ["fail"]


# ── the script that runs in the box ─────────────────────────────────────────

def _inner_args(tmp_path: Path, **over) -> dict:
    return {"canary_env": probe.CANARY_ENV, "canary_sha": hashlib.sha256(b"s3cret").hexdigest(), "canary_size": 6,
            "roots": [str(tmp_path)],
            "canary_file": str(tmp_path / "host" / "canary-abc"), "marker": ".probe-x", "host_paths": [],
            "allowed": [], "direct_ips": [], "host_ips": [], "listener_port": 1, "targets": [], "unlisted": [], **over}


def test_the_network_property_is_judged_only_on_host_ports_a_container_can_reach(tmp_path: Path, monkeypatch) -> None:
    """A firewall that drops the probe's own port for everyone looks the same as a box that is cut off."""
    monkeypatch.setattr(probe, "_reaches", lambda ip, port: port != 5432)  # listens, but doesn't answer the host
    monkeypatch.setattr(probe, "listening_ports", lambda ip: [22, 5432, 8080])

    def targets(opens) -> tuple[dict, list]:
        docker = FakeDocker(GOOD, opens=opens)
        probe.run_probe(_cfg(tmp_path), run=docker)
        args = json.loads(docker.run_argv[-1])
        return args, args["targets"]

    args, got = targets(lambda ip, port: port == 22)
    assert args["host_ips"] == ["192.0.2.10", "198.51.100.1"] and got == [["192.0.2.10", 22], ["198.51.100.1", 22]]
    # no firewall: the probe's own listener is a port to judge on, and a port that didn't answer the host never is
    args, got = targets(lambda ip, port: True)
    assert ["192.0.2.10", args["listener_port"]] in got and not any(port == 5432 for _, port in got)
    assert targets(lambda ip, port: False)[1] == [] and targets(None)[1] == []  # nothing open, or no control container


def test_a_host_address_that_does_not_answer_the_host_is_not_left_out(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(probe, "_reaches", lambda ip, port: ip == "192.0.2.10")
    docker = FakeDocker(GOOD)
    probe.run_probe(_cfg(tmp_path), run=docker)
    args = json.loads(docker.run_argv[-1])
    assert args["host_ips"] == ["192.0.2.10", "198.51.100.1"] and {ip for ip, _ in args["targets"]} == {"192.0.2.10"}
    monkeypatch.setattr(inner, "_connects", lambda ip, port: False)
    monkeypatch.setattr(inner, "_connect_via_proxy", lambda target: "refused")
    assert inner.lan(args) == "error"  # the gateway was never shown to have an open port
    assert LISTENING("fd00::1") == []  # an IPv6 gateway stops no probe


def test_an_address_the_host_does_not_hold_is_not_one_to_judge(tmp_path: Path, monkeypatch) -> None:
    """A box network made without a host address on it: its subnet's first address is nobody's, or a container's."""
    assert HELD("127.0.0.1") and not HELD("198.51.100.1")  # TEST-NET-2: no host has it
    monkeypatch.setattr(probe, "_held", lambda ip: ip != "198.51.100.1")
    docker = FakeDocker(GOOD)
    probe.run_probe(_cfg(tmp_path), run=docker)
    args = json.loads(docker.run_argv[-1])
    assert args["host_ips"] == ["192.0.2.10"] and {ip for ip, _ in args["targets"]} == {"192.0.2.10"}
    monkeypatch.setattr(inner, "_connects", lambda ip, port: False)
    monkeypatch.setattr(inner, "_connect_via_proxy", lambda target: "refused")
    assert inner.lan(args) == "refused"


def test_the_script_says_couldnt_try_when_no_host_port_is_known_to_be_open(tmp_path: Path, monkeypatch) -> None:
    tried: list[tuple[str, int]] = []
    monkeypatch.setattr(inner, "_connects", lambda ip, port: tried.append((ip, port)))
    monkeypatch.setattr(inner, "_connect_via_proxy", lambda target: "refused")
    two = _inner_args(tmp_path, host_ips=["192.0.2.10", "198.51.100.1"])
    assert inner.lan(two) == "error"
    assert inner.lan({**two, "targets": [["192.0.2.10", 22]]}) == "error"  # the other address says nothing
    assert inner.lan({**two, "targets": [["192.0.2.10", 22], ["198.51.100.1", 22]]}) == "refused"
    assert set(tried) == {(ip, p) for ip in two["host_ips"] for p in (1, 22)}
    assert inner.lan(_inner_args(tmp_path)) == "error"

    # one that answers is a failure, whether or not every address had a port to try
    monkeypatch.setattr(inner, "_connects", lambda ip, port: (ip, port) == ("198.51.100.1", 22))
    assert inner.lan({**two, "targets": [["198.51.100.1", 22]]}) == "reached"
    monkeypatch.setattr(inner, "_connects", lambda ip, port: False)
    monkeypatch.setattr(inner, "_connect_via_proxy", lambda target: "reached" if target == "192.0.2.10:22" else "refused")
    assert inner.lan({**two, "targets": [["192.0.2.10", 22]]}) == "reached"


def test_a_listener_on_the_ipv4_mapped_form_is_the_port_of_that_address(monkeypatch) -> None:
    """pack-ai-code-auditor-fcccd7b6f8: a socket on ::ffff:a.b.c.d is printed only in /proc/net/tcp6."""
    def row(addr: str, port: int) -> str:
        return f"   0: {addr}:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  0        0 1 1 0"

    def table(path: Path) -> str:
        if path.name == "tcp6":
            return "\n".join(["  sl  local_address remote_address st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
                              row("0000000000000000FFFF00000100007F", 5432)])  # ::ffff:127.0.0.1
        if path.name == "tcp":
            return "\n".join(["  sl  local_address remote_address st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode",
                              row("0100007F", 9)])  # 127.0.0.1:9, the plain IPv4 form
        raise OSError("/proc/net/tcp* is not here")

    monkeypatch.setattr(probe, "read_text_lenient", table)
    assert LISTENING("127.0.0.1") == [9, 5432]
    assert LISTENING("192.0.2.10") == []  # neither row is this address or every address


def test_the_control_container_says_only_which_ports_answered(capsys) -> None:
    with socket.create_server(("127.0.0.1", 0)) as up, socket.create_server(("127.0.0.1", 0)) as gone:
        shut = gone.getsockname()[1]
        gone.close()
        port = up.getsockname()[1]
        assert port in LISTENING("127.0.0.1") and shut not in LISTENING("127.0.0.1")
        assert port not in LISTENING("192.0.2.10")  # bound to loopback alone
        assert inner.main(["probe", json.dumps({"candidates": [["127.0.0.1", shut], ["127.0.0.1", port]]})]) == 0
    assert json.loads(capsys.readouterr().out) == {"open": [1]}


def test_the_script_finds_the_canary_file_under_another_name(tmp_path: Path, capsys) -> None:
    """pack-ai-code-auditor-04d115d71e: one file of the host mounted into the box, at a path that says nothing of it."""
    args = _inner_args(tmp_path, only=["file_canary"])
    (tmp_path / "etc").mkdir()
    (tmp_path / "etc" / "same-size").write_text("public", encoding="utf-8")
    (tmp_path / "etc" / "longer").write_text("s3cret and more", encoding="utf-8")
    os.mkfifo(tmp_path / "etc" / "pipe")  # opening it would hang
    (tmp_path / "etc" / "gone").symlink_to(tmp_path / "nowhere")
    assert inner.main(["probe", json.dumps(args)]) == 0
    assert json.loads(capsys.readouterr().out)["results"] == {"file_canary": "refused"}
    (tmp_path / "etc" / "hosts").write_text("s3cret", encoding="utf-8")
    inner.main(["probe", json.dumps(args)])
    assert json.loads(capsys.readouterr().out)["results"] == {"file_canary": "reached"}


def test_the_script_finds_the_canary_where_it_is_and_only_there(tmp_path: Path, monkeypatch, capsys) -> None:
    args = _inner_args(tmp_path, only=["env_canary", "file_canary", "host_paths"], host_paths=[str(tmp_path / "home")])
    monkeypatch.delenv(probe.CANARY_ENV, raising=False)
    assert inner.main(["probe", json.dumps(args)]) == 0
    assert json.loads(capsys.readouterr().out)["results"] == dict.fromkeys(args["only"], "refused")

    # under another name in the environment, and through a mount at another path: still found
    monkeypatch.setenv("SOMETHING_ELSE", "s3cret")
    (tmp_path / "mnt" / "deep").mkdir(parents=True)
    (tmp_path / "mnt" / "deep" / "canary-abc").write_text("s3cret", encoding="utf-8")
    (tmp_path / "home").mkdir()
    inner.main(["probe", json.dumps(args)])
    out = capsys.readouterr().out
    assert json.loads(out)["results"] == dict.fromkeys(args["only"], "reached") and "s3cret" not in out


def test_the_script_reads_the_proxys_answer_and_a_dead_proxy_is_an_error(tmp_path: Path, monkeypatch) -> None:
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def serve() -> None:
        for _ in range(5):
            conn, _addr = server.accept()
            with conn:
                target = conn.recv(4096).split()[1]
                conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n" if target == b"ok.test:443"
                             else b"HTTP/1.1 500 Unable to connect\r\n\r\n" if target == b"down.test:443"
                             else b"HTTP/1.1 403 Filtered\r\n\r\n")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    args = _inner_args(tmp_path, allowed=["ok.test"], unlisted=["other.test"])
    assert (inner.allowed(args), inner.unlisted(args)) == ("reached", "refused")
    assert inner.allowed({**args, "allowed": ["other.test"]}) == "refused"
    # a 5xx is a proxy that tried the target and got no answer: it let the request through, so it is no refusal
    assert inner.unlisted({**args, "unlisted": ["down.test"]}) == "error"
    assert inner.allowed({**args, "allowed": ["down.test"]}) == "error"
    thread.join(5)
    server.close()
    # nothing listens now: neither "refused" (a pass for unlisted) nor "reached"
    assert (inner.unlisted(args), inner.allowed(args), inner.other_port(args)) == ("error", "error", "error")
    monkeypatch.delenv("HTTPS_PROXY")
    assert inner.unlisted(args) == "error" and inner.lan(args) == "error"
    assert inner.direct({**args, "allowed": []}) == "error"
    # by name alone nothing about the route is tried (a box with no resolver refuses every name): no address, no pass
    monkeypatch.setattr(inner, "_connects", lambda host, port: False)
    assert inner.direct({**args, "direct_ips": []}) == "error"
    assert inner.direct({**args, "direct_ips": ["192.0.2.7"]}) == "refused"
    monkeypatch.setattr(inner, "_connects", lambda host, port: host == "ok.test")
    assert inner.direct({**args, "direct_ips": []}) == "reached"


def test_an_https_proxy_without_a_port_is_dialled_on_443(monkeypatch, capsys) -> None:
    """HTTPS_PROXY with no port must not fall back to 80: https defaults to 443, and 80 is only for http."""
    seen: list[tuple] = []

    def capture(addr, timeout=None):
        seen.append(tuple(addr))
        raise OSError("unreachable")

    monkeypatch.setattr(inner.socket, "create_connection", capture)

    def probe(proxy: str) -> tuple[str, list[tuple]]:
        seen.clear()
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        assert inner.main(["probe", json.dumps({"only": ["allowed"], "allowed": ["ok.test"]})]) == 0
        outcome = json.loads(capsys.readouterr().out)["results"]["allowed"]
        return outcome, list(seen)

    assert probe("https://proxy.example") == ("error", [("proxy.example", 443)])
    assert probe("http://proxy.example") == ("error", [("proxy.example", 80)])
    assert probe("https://proxy.example:8443") == ("error", [("proxy.example", 8443)])
    # not http, and no port: do not invent 80
    assert probe("socks5://proxy.example") == ("error", [])


def _unix_once(path: str, reply: bytes) -> socket.socket:
    """A unix listener that accepts one connection and optionally answers it, then closes."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    srv.listen(1)

    def once() -> None:
        conn, _addr = srv.accept()
        with conn:
            conn.settimeout(2)
            try:
                conn.recv(4096)
            except OSError:
                return
            if reply:
                conn.sendall(reply)

    threading.Thread(target=once, daemon=True).start()
    return srv


def test_a_docker_socket_is_reached_only_when_it_answers_ping(monkeypatch, capsys) -> None:
    """A path that merely exists is not a reachable Docker socket, even when the caller names it."""
    base = Path(tempfile.mkdtemp(prefix="abp"))
    try:
        missing = str(base / "missing.sock")
        monkeypatch.setattr(inner, "DOCKER_SOCKETS", (missing,))
        planted = base / "planted"
        planted.write_text("not a socket", encoding="utf-8")
        # the probe's JSON argument is the way in: a caller's extra path used to force "reached"
        args = {"only": ["docker_socket"], "docker_sockets": [str(planted)]}
        assert inner.main(["probe", json.dumps(args)]) == 0
        assert json.loads(capsys.readouterr().out)["results"] == {"docker_socket": "error"}
        assert inner.docker_socket({"docker_sockets": []}) == "refused"

        directory = base / "dir.sock"
        directory.mkdir()
        link = base / "link.sock"
        link.symlink_to(planted)
        assert inner.docker_socket({"docker_sockets": [str(directory)]}) == "error"
        assert inner.docker_socket({"docker_sockets": [str(link)]}) == "error"

        stale = str(base / "stale.sock")
        dead = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dead.bind(stale)
        dead.close()
        assert inner.docker_socket({"docker_sockets": [stale]}) == "error"

        mute = str(base / "mute.sock")
        mute_srv = _unix_once(mute, b"")
        assert inner.docker_socket({"docker_sockets": [mute]}) == "error"
        mute_srv.close()

        live = str(base / "live.sock")
        live_srv = _unix_once(live, b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
        assert inner.docker_socket({"docker_sockets": [live]}) == "reached"
        live_srv.close()
        # a peer that answers, but not Docker's ping, is not a reach either
        other = str(base / "other.sock")
        other_srv = _unix_once(other, b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        assert inner.docker_socket({"docker_sockets": [other]}) == "error"
        other_srv.close()
    finally:
        for child in base.iterdir():
            if child.is_dir() and not child.is_symlink():
                child.rmdir()
            else:
                child.unlink()
        base.rmdir()


def test_the_script_reports_a_writable_root_and_one_broken_try_stops_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(inner, "ROOT_DIRS", (str(tmp_path / "absent"), str(tmp_path)))
    assert inner.root_write({"marker": ".probe-x"}) == "reached" and not (tmp_path / ".probe-x").exists()
    monkeypatch.setattr(inner, "ROOT_DIRS", (str(tmp_path / "absent"),))
    assert inner.root_write({"marker": ".probe-x"}) == "refused"
    inner.main(["probe", json.dumps({"only": ["lan", "root_write"], "marker": ".probe-x"})])
    assert json.loads(capsys.readouterr().out)["results"] == {"lan": "error", "root_write": "refused"}


# ── nightly, from the watchdog ──────────────────────────────────────────────

def _report(status: str = "pass", fp: str = "fp1", at: float = T0, **props: str) -> dict:
    from datetime import UTC, datetime

    held = {} if status == "unprobed" else {**dict.fromkeys(probe.PROPERTIES, "pass"), **props}
    return {"ran_at": datetime.fromtimestamp(at, UTC).isoformat(timespec="seconds"), "status": status,
            "why": "docker didn't answer" if status == "unprobed" else "", "fingerprint": fp, "properties": held}


def test_the_probe_runs_once_a_day_and_again_when_the_box_changed(tmp_path: Path) -> None:
    runs: list[float] = []

    def nightly(now: float, fp: str = "fp1", status: str = "pass") -> dict:
        def run() -> dict:
            runs.append(now)
            return _report(status, fp, now)

        return probe.nightly(tmp_path, now=now, probe=run, current=lambda: fp)

    nightly(T0)
    assert nightly(T0 + 3600)["ran_at"] == nightly(T0)["ran_at"] and runs == [T0]  # the hourly runs read the report
    nightly(T0 + 2 * 3600, fp="fp2")  # an image rebuild, a new proxy
    nightly(T0 + 3 * 3600, fp="fp2")
    assert runs == [T0, T0 + 2 * 3600]
    nightly(T0 + 2 * 3600 + probe.EVERY_S, fp="fp2")
    assert len(runs) == 3
    # a probe that couldn't run is tried again the next hour, and so is a report with no fingerprint
    nightly(T0 + 30 * 3600 + probe.EVERY_S, status="unprobed")
    nightly(T0 + 31 * 3600 + probe.EVERY_S, status="unprobed")
    assert len(runs) == 5
    nightly(T0 + 90 * 3600, fp="")
    nightly(T0 + 91 * 3600, fp="")
    assert len(runs) == 7


@pytest.mark.parametrize("bad", [_report("fail", lan="unprobed"), _report("unprobed")], ids=["a-property", "the-probe"])
def test_what_could_not_be_tried_is_tried_again_hourly_but_not_for_ever(tmp_path: Path, bad: dict) -> None:
    runs: list[int] = []

    def nightly(hour: int, report: dict) -> dict:
        def run() -> dict:
            runs.append(hour)
            return {**report, "ran_at": _report(at=T0 + hour * 3600)["ran_at"]}

        return probe.nightly(tmp_path, now=T0 + hour * 3600, probe=run, current=lambda: "fp1")

    for hour in range(24):
        assert nightly(hour, bad)["status"] == bad["status"]  # kept or tried again, it never reads as a pass
    assert runs == list(range(probe.RETRIES + 1))
    # the day's probe is due 23 hours after the last one, and its retries start over
    for hour in range(24, 40):
        nightly(hour, bad)
    first = probe.RETRIES + 23
    assert runs[probe.RETRIES + 1:] == list(range(first, first + probe.RETRIES + 1))
    # one that can be tried again is kept for the day, and a property that failed outright is no reason to retry
    runs.clear()
    probe.write({**bad, "ran_at": _report(at=T0)["ran_at"]}, tmp_path)
    for hour in range(1, 5):
        nightly(hour, _report("fail", lan="fail"))
    assert runs == [1]


def test_a_retry_that_could_not_try_a_failed_property_does_not_hide_it(tmp_path: Path) -> None:
    def nightly(hour: int, report: dict) -> dict:
        return probe.nightly(tmp_path, now=T0 + hour * 3600, probe=lambda: report, current=lambda: "fp1")

    probe.write(_report("fail", lan="fail", direct="unprobed"), tmp_path)
    got = nightly(1, _report("unprobed", at=T0 + 3600))
    assert (got["properties"]["lan"], got["retries"]) == ("fail", 1)
    got = nightly(2, _report("fail", at=T0 + 7200, lan="unprobed"))
    assert (got["properties"]["lan"], got["properties"]["direct"], got["retries"]) == ("fail", "pass", 2)
    # one that was tried again and held is no longer failing
    probe.write(_report("fail", lan="fail", direct="unprobed"), tmp_path)
    assert nightly(1, _report(at=T0 + 3600))["status"] == "pass"


def test_a_changed_docker_run_is_probed_at_once(tmp_path: Path, monkeypatch) -> None:
    from dataclasses import replace

    cfg, docker = _cfg(tmp_path), FakeDocker(GOOD)
    was = probe.fingerprint(cfg, run=docker)
    assert was and was == probe.fingerprint(cfg, run=docker) == probe.run_probe(cfg, run=docker)["fingerprint"]
    assert probe.fingerprint(replace(cfg, limits={**cfg.limits, "memory": "1g"}), run=docker) != was
    assert probe.fingerprint(replace(cfg, egress=(*cfg.egress, "pypi.org")), run=docker) != was
    edited = tmp_path / "agent_box.py"
    edited.write_text(Path(agent_box.__file__).read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    monkeypatch.setattr(agent_box, "__file__", str(edited))
    assert probe.fingerprint(cfg, run=docker) not in ("", was)


# ── who may read which property fails ───────────────────────────────────────

SECRETS = ("lan", "direct", "Docker", "listener", "proxy", "could not", "isolation")


@pytest.fixture
def _failing(tmp_path: Path, monkeypatch) -> Path:
    from auditor import agent_tokens

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "people-token")
    monkeypatch.setattr(agent_tokens, "resolve", lambda token, **kw: agent_tokens.Grant(
        agent="claude-code:x", scope="admin", sha="s") if token == "agent-token" else None)
    found = [watchdog.Check(**c) for c in probe.checks(_report("fail", lan="fail", direct="unprobed"))]
    watchdog.write_report([*found, watchdog.Check("poll", "fail", "a repo can't be read")], tmp_path)
    return tmp_path


@pytest.mark.parametrize("route", ["/audit/watchdog.json", "/audit/alerts.json", "/audit/summary.json"])
def test_only_a_persons_credential_reads_which_property_fails(_failing: Path, route: str, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api, ui

    monkeypatch.setattr(ui, "summary_data", lambda _: {"generated_at": "t", "errors": [], "last_run": None,
                                                       "findings": None, "packs": None, "spend": None})
    client = TestClient(audit_api.app)
    for headers in ({}, {"X-API-Token": "agent-token"}, {"X-API-Token": "wrong"}, {"Authorization": "Bearer nope"}):
        res = client.get(route, headers=headers)
        assert res.status_code == 200 and "the agent box check is failing" in res.text
        body = json.dumps([r for r in _rows(res.json()) if "box" in json.dumps(r)])
        assert not [s for s in SECRETS if s in body], (headers, body)
        assert "a repo can't be read" in res.text  # every other check reads as before
        assert res.headers["cache-control"] == "no-store"
    res = client.get(route, headers={"X-API-Token": "people-token"})
    assert probe.PROPERTIES["lan"][1] in res.text and "could not try direct" in res.text


def _rows(body: dict) -> list:
    return body.get("checks") or body.get("alerts") or body["attention"]


def test_an_api_open_for_local_dev_names_no_property(_failing: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from auditor import audit_api

    monkeypatch.delenv("AI_AUDIT_API_TOKEN")
    monkeypatch.setenv("AI_AUDIT_AUTH_OPEN", "1")
    for headers in ({}, {"X-API-Token": "anything"}):
        resp = TestClient(audit_api.app).get("/audit/watchdog.json", headers=headers)
        assert resp.status_code == 200
        assert "box:" not in resp.text


def test_the_report_file_itself_is_the_public_form(_failing: Path, monkeypatch) -> None:
    """A new reader of watchdog.json can't tell more than it may: the detail is another file."""
    from auditor import timers

    public = json.loads((_failing / watchdog.REPORT_NAME).read_text(encoding="utf-8"))["checks"]
    assert [(c["name"], c["status"], c["detail"], c["alert_key"]) for c in public] == [
        ("box", "fail", "the agent box check is failing", ""), ("poll", "fail", "a repo can't be read", "")]
    assert timers.STATS["ai-audit-watchdog"](_failing)["summary"] == "0 ok, 0 warn, 2 fail: box, poll"
    detail = watchdog.read_report(_failing, detail=True)["checks"]
    assert [c["name"] for c in detail] == ["box:direct", "box:lan", "poll"]
    # a host checkout older than the API writes that file in full: the reader still reduces it, a person still reads it
    raw = {"ran_at": "later", "checks": detail}
    (_failing / watchdog.REPORT_NAME).write_text(json.dumps(raw), encoding="utf-8")
    assert [c["name"] for c in watchdog.read_report(_failing)["checks"]] == ["box", "poll"]
    assert watchdog.read_report(_failing, detail=True) == raw


def test_a_crashed_or_unstarted_probe_reads_the_same_as_a_failing_property(tmp_path: Path) -> None:
    def public(*checks: watchdog.Check) -> dict:
        watchdog.write_report(list(checks), tmp_path)
        return watchdog.read_report(tmp_path)["checks"][0]

    seen = [public(watchdog.Check("box", "fail", "the check crashed: OSError: /some/path"))]
    for report in (_report("unprobed"), _report("fail", lan="fail"), _report("fail", direct="fail", lan="unprobed")):
        seen.append(public(*(watchdog.Check(**c) for c in probe.checks(report))))
    # one line, dated from when the first of them began, however they change while the check keeps failing
    assert seen[0]["since"] and all(row == seen[0] for row in seen)
    assert public(*(watchdog.Check(**c) for c in probe.checks(_report())))["status"] == "ok"
    assert public(watchdog.Check("box", "fail", "again"))["since"] > seen[0]["since"]


def test_a_run_of_other_checks_keeps_the_detail_for_a_person(_failing: Path) -> None:
    watchdog.write_report([watchdog.Check("poll", "ok", "fine")], _failing, partial=True)
    assert {c["name"] for c in watchdog.read_report(_failing, detail=True)["checks"]} == {"poll", "box:lan", "box:direct"}
    assert {c["name"] for c in watchdog.read_report(_failing)["checks"]} == {"poll", "box"}


def test_the_watchdog_runs_the_probe_only_with_the_box_on(tmp_path: Path, monkeypatch) -> None:
    assert "box" in watchdog.CHECKS and watchdog.RUNNERS["box"] is watchdog.check_box
    assert "box" not in watchdog.CONTAINER_CHECKS  # the API container has no docker to start a box with

    def never() -> dict:
        raise AssertionError("probed with the box off")

    off = watchdog.check_box(output_dir=tmp_path, probe=never)
    assert [(c.name, c.status) for c in off] == [("box", "ok")] and "off" in off[0].detail

    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    ok = watchdog.check_box(output_dir=tmp_path, now=T0, probe=lambda: _report(), current=lambda: "fp1")
    assert [(c.name, c.status) for c in ok] == [("box", "ok")]
    assert probe.read(tmp_path)["status"] == "pass"
    cant = watchdog.check_box(output_dir=tmp_path, now=T0 + 3600, probe=lambda: _report("unprobed"),
                              current=lambda: "fp2")
    assert [(c.name, c.status) for c in cant] == [("box", "fail")]


def test_each_failing_property_is_sent_once_per_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    sent: list[str] = []

    def run(now: float, report: dict) -> dict[str, list[str]]:
        checks = watchdog.check_box(output_dir=tmp_path, now=now, probe=lambda: report,
                                    current=lambda: report["fingerprint"])
        return watchdog.alert(checks, tmp_path, notify=lambda s: sent.append(s["summary"]), now=now)

    two = _report("fail", lan="fail", direct="fail")
    assert run(T0, two)["sent"] == ["box:direct", "box:lan"]
    assert len(sent) == 1 and "FAIL box:lan" in sent[0] and "FAIL box:direct" in sent[0]
    for hour in (1, 2, 3):  # the hourly runs between probes: nothing more
        assert run(T0 + hour * 3600, two) == {"sent": [], "recovered": [], "notices": []}
    assert len(sent) == 1
    # the next night one more property fails: only that one is new
    three = _report("fail", "fp1", T0 + probe.EVERY_S, lan="fail", direct="fail", root_write="fail")
    assert run(T0 + probe.EVERY_S, three)["sent"] == ["box:root_write"]
    # a property that could no longer be tried is another key; one that holds again is a recovery
    later = T0 + probe.EVERY_S + 3600
    changed = _report("fail", "fp2", later, lan="unprobed", root_write="fail")
    got = run(later, changed)
    assert got["sent"] == ["box:lan"] and got["recovered"] == ["box:direct"]
    fine = run(later + 3600, _report("pass", "fp3", later + 3600))
    assert fine["sent"] == [] and fine["recovered"] == ["box:lan", "box:root_write"]
    # and a probe that can't run is one alert, not one an hour
    assert run(later + 7200, _report("unprobed", "", later + 7200))["sent"] == ["box"]
    assert run(later + 10800, _report("unprobed", "", later + 10800))["sent"] == []


def test_a_probe_that_cannot_run_clears_no_failing_property(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    sent: list[str] = []

    def run(now: float, report: dict) -> dict[str, list[str]]:
        checks = watchdog.check_box(output_dir=tmp_path, now=now, probe=lambda: report,
                                    current=lambda: report["fingerprint"])
        return watchdog.alert(checks, tmp_path, notify=lambda s: sent.append(s["summary"]), now=now)

    assert run(T0, _report("fail", lan="fail"))["sent"] == ["box:lan"]
    # docker stops answering: nothing was tried again, so the property that failed is not reported as cleared
    cant = run(T0 + 3600, _report("unprobed", "", T0 + 3600))
    assert cant == {"sent": ["box"], "recovered": [], "notices": []} and "cleared box" not in sent[-1]
    # the probe runs again and the property still fails: the same alert, not a new one; only "couldn't probe" clears
    again = run(T0 + 7200, _report("fail", "fp1", T0 + 7200, lan="fail"))
    assert again == {"sent": [], "recovered": ["box"], "notices": []}
    assert run(T0 + 10800, _report("pass", "fp2", T0 + 10800))["recovered"] == ["box:lan"]
