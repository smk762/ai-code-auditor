"""The agent box (auditor/agent_box.py): what a boxed pack-loop session can hold and reach."""
from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from auditor import agent_box, error_signatures, merge_app, pack_loop

CFG = agent_box.BoxConfig(egress=("github.com", "api.anthropic.com"), root="")


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def checkout(tmp_path):
    """A checkout whose origin/dev has one commit, as the pack loop's working checkouts do."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "dev", str(origin)], check=True)
    co = tmp_path / "co"
    subprocess.run(["git", "clone", "-q", str(origin), str(co)], check=True, capture_output=True)
    _git(co, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "base")
    _git(co, "push", "-q", "origin", "HEAD:dev")
    _git(co, "fetch", "-q", "origin")
    return co


def _box(tmp_path, checkout):
    cfg = agent_box.BoxConfig(root=str(tmp_path / "boxes"))
    return agent_box.prepare(checkout, "pack-r-abc", "o/r", "fix/pack-loop-r-abc", cfg,
                             identity=("argus-agent[bot]", "argus-agent[bot]@users.noreply.github.com"))


def test_a_box_gets_its_own_clone_never_a_worktree_of_the_checkout(tmp_path, checkout):
    box = _box(tmp_path, checkout)
    git = box.work / ".git"
    assert git.is_dir() and not git.is_file()  # a worktree's .git is a file pointing into the checkout's
    assert not (git / "objects" / "info" / "alternates").exists()  # no objects borrowed from the checkout
    assert _git(box.work, "rev-parse", "--abbrev-ref", "HEAD").strip() == "fix/pack-loop-r-abc"
    assert _git(box.work, "rev-parse", "HEAD") == _git(checkout, "rev-parse", "origin/dev")
    assert _git(box.work, "remote", "get-url", "origin").strip() == "https://github.com/o/r.git"
    config = (git / "config").read_text()
    assert str(checkout) not in config and "ghs_" not in config  # no path back to the checkout, no token
    assert _git(checkout, "worktree", "list").count("\n") == 1  # the checkout gained no worktree
    assert oct(box.dir.stat().st_mode & 0o777) == "0o700"


def test_two_boxes_for_the_same_pack_in_one_second_get_distinct_dirs(tmp_path, checkout, monkeypatch):
    """A CI-fix session and a review session for one pack can both call prepare within the same second."""
    fixed = agent_box.datetime(2026, 1, 2, 3, 4, 5, tzinfo=agent_box.UTC)

    class Frozen(agent_box.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr(agent_box, "datetime", Frozen)
    cfg = agent_box.BoxConfig(root=str(tmp_path / "boxes"))
    ident = ("argus-agent[bot]", "argus-agent[bot]@users.noreply.github.com")
    first = agent_box.prepare(checkout, "pack-r-abc", "o/r", "fix/pack-loop-r-abc", cfg, identity=ident)
    second = agent_box.prepare(checkout, "pack-r-abc", "o/r", "fix/pack-loop-r-abc", cfg, identity=ident)
    assert first.name != second.name and first.dir != second.dir
    assert first.dir.is_dir() and second.dir.is_dir()
    assert "20260102t030405" in first.name and "20260102t030405" in second.name


def test_a_box_whose_clone_fails_is_removed(tmp_path, checkout):
    """pack-ai-code-auditor-79878c2572: a start branch that isn't on origin left a half-made box behind each time."""
    cfg = agent_box.BoxConfig(root=str(tmp_path / "boxes"))
    with pytest.raises(Exception, match="no-such-branch"):
        agent_box.prepare(checkout, "pack-r-abc", "o/r", "b", cfg, identity=("n", "e"), start="no-such-branch")
    assert list((tmp_path / "boxes").iterdir()) == []


def test_a_slug_that_isnt_owner_name_is_refused(tmp_path, checkout):
    cfg = agent_box.BoxConfig(root=str(tmp_path / "boxes"))
    with pytest.raises(agent_box.BoxRefused):
        agent_box.prepare(checkout, "pack-x", "o/r;rm -rf /", "b", cfg, identity=("n", "e"))


def test_the_docker_command_holds_no_secret_and_mounts_only_the_box(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path / "n", branch="b", slug="o/r")
    env = agent_box.box_env(CFG, gh_token="ghs_SECRET1", agent_token="aat_SECRET2", api_key="sk-ant-SECRET3",
                            base_url="https://audit.example.dev")
    argv = agent_box.command(box, CFG, ["-p", "x"], sorted(env), claude_bin="/bin/sh", uid=1000, gid=1000)
    flat = " ".join(argv)
    assert "SECRET" not in flat  # values reach docker through its env, by name
    assert {"--cap-drop", "--read-only", "--rm"} <= set(argv) and "no-new-privileges" in argv
    assert argv[argv.index("--network") + 1] == CFG.network
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert [m.split(":", 1)[1] for m in mounts] == ["/work", "/state", "/box-cfg:ro", "/usr/local/bin/claude:ro"]
    assert all(m.startswith(str(tmp_path)) for m in mounts[:3])
    assert str(Path.home()) + ":" not in flat and "docker.sock" not in flat


def test_the_box_env_inherits_nothing_from_the_host(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "owner-login")
    env = agent_box.box_env(CFG, gh_token="t", agent_token="a", api_key="k", base_url="https://h")
    assert "shared-secret" not in env.values() and "owner-login" not in env.values()
    assert env["HOME"] == agent_box.BOX_HOME and env["HTTPS_PROXY"].endswith(f":{agent_box.PROXY_PORT}")
    assert set(env) <= {*agent_box.FIXED_ENV, "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY",
                        "no_proxy", "GH_TOKEN", "AI_AUDIT_AGENT_TOKEN", agent_box.BASE_URL_VAR, "ANTHROPIC_API_KEY"}


def test_the_session_files_put_the_agent_token_in_the_mcp_header(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    box.cfg.mkdir()
    agent_box.write_session_files(box, agent_token="aat_x", base_url="https://h/", blank=("AI_AUDIT_API_TOKEN",))
    mcp = json.loads((box.cfg / "mcp.json").read_text())["mcpServers"]["ai-audit"]
    assert mcp == {"type": "http", "url": "https://h/mcp", "headers": {"X-API-Token": "aat_x"}}
    env = json.loads((box.cfg / "settings.json").read_text())["env"]
    assert env == {"AI_AUDIT_AGENT_TOKEN": "aat_x", "AI_AUDIT_API_TOKEN": ""}
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in box.cfg.iterdir())


def test_the_agent_app_can_push_and_open_prs_but_never_administer_or_touch_workflows():
    assert agent_box.PERMISSIONS["contents"] == "write" and agent_box.PERMISSIONS["pull_requests"] == "write"
    assert not set(agent_box.FORBIDDEN_PERMISSIONS) & set(agent_box.PERMISSIONS)
    # the negative half, stated: the forbidden list names administration and workflows, and neither is granted
    assert {"administration", "workflows"} <= set(agent_box.FORBIDDEN_PERMISSIONS)
    assert "administration" not in agent_box.PERMISSIONS and "workflows" not in agent_box.PERMISSIONS


def test_the_agent_app_must_be_set_and_must_not_be_the_merge_app(monkeypatch):
    monkeypatch.delenv(merge_app.APP_ID_ENV, raising=False)
    agent = {agent_box.APP_ID_ENV: "7", agent_box.APP_KEY_FILE_ENV: "/k.pem"}

    def ids(_settings):  # GitHub's GET /app for the agent App: numeric id 7, client ID Iv23agent
        return {"7", "Iv23agent"}

    with pytest.raises(agent_box.BoxRefused, match="isn't set up"):
        agent_box.app_settings({}, resolve=ids)
    with pytest.raises(agent_box.BoxRefused, match="unset here"):  # nothing to compare with: refused, not passed
        agent_box.app_settings(agent, resolve=ids)
    for merge_id in ("7", "Iv23agent"):  # the same App, by either of its IDs
        with pytest.raises(agent_box.BoxRefused, match="merge route"):
            agent_box.app_settings({**agent, merge_app.APP_ID_ENV: merge_id}, resolve=ids)
    monkeypatch.setenv(merge_app.APP_ID_ENV, "7")  # the host env isn't consulted when an env is given
    got = agent_box.app_settings({**agent, merge_app.APP_ID_ENV: "42"}, resolve=ids)
    assert (got.app_id, got.key_file) == ("7", "/k.pem")


class FakeHub:
    def __init__(self):
        self.mints = 0

    def request(self, method, path, *, bearer, body=None):
        if path == "/app":
            return 200, {"id": 7, "client_id": "Iv23agent", "slug": "argus-agent"}, None
        if path.endswith("/installation"):
            return 200, {"id": 99}, None
        if path.endswith("/access_tokens"):
            self.mints += 1
            return 201, {"token": f"ghs_{self.mints}", "expires_at": "2099-01-01T00:00:00Z"}, None
        if path == "/users/argus-agent%5Bbot%5D":
            return 200, {"id": 123456}, None
        return 404, {}, None


@pytest.fixture
def agent_tokens(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    monkeypatch.setenv("AI_AUDIT_VALIDATE_FS", "isolate")  # conftest's `allow` would refuse every key file
    key = tmp_path / "agent-app.pem"
    key.write_bytes(rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    key.chmod(0o600)
    settings = merge_app.AppSettings("7", str(key))
    tokens = merge_app.AppTokens(settings, hub=FakeHub())
    monkeypatch.setattr(merge_app, "tokens_for", lambda _s: tokens)
    return settings, tokens


def test_the_agent_apps_ids_are_what_github_answers(agent_tokens):
    _settings, tokens = agent_tokens
    assert tokens.ids() == {"7", "Iv23agent"}


def test_every_session_gets_a_newly_minted_push_token(agent_tokens):
    settings, tokens = agent_tokens
    first = agent_box.push_token("o/r", settings)
    assert agent_box.push_token("o/r", settings) != first  # never the rest of an earlier session's hour
    assert tokens.hub.mints == 2


def test_box_commits_use_the_noreply_address_github_links_to_the_bot(agent_tokens):
    settings, _ = agent_tokens
    assert agent_box.bot_identity("o/r", settings) == (
        "argus-agent[bot]", "123456+argus-agent[bot]@users.noreply.github.com")


def test_egress_is_the_config_and_the_audit_apis_https_host_only():
    assert agent_box.egress_hosts(CFG, {agent_box.BASE_URL_VAR: "https://Audit.Example.dev/x"}) == [
        "api.anthropic.com", "audit.example.dev", "github.com"]
    for base in ("", "http://audit.example.dev"):
        with pytest.raises(agent_box.BoxRefused):
            agent_box.egress_hosts(CFG, {agent_box.BASE_URL_VAR: base})
    bad = agent_box.BoxConfig(egress=("github.com\nAllow 0.0.0.0/0",))
    with pytest.raises(agent_box.BoxRefused, match="host name"):
        agent_box.egress_hosts(bad, {agent_box.BASE_URL_VAR: "https://h.dev"})


NET = {"Internal": True, "Options": dict(agent_box.ISOLATED), "IPAM": {"Config": [{"Subnet": "10.9.0.0/24"}]}}


class FakeDocker:
    def __init__(self, network=None, proxy="", src=None, sessions="", api="1.48"):
        self.api = api
        self.calls: list[list[str]] = []
        self.network, self.proxy, self.sessions = network, proxy, sessions
        self.src = agent_box.image_source() if src is None else src  # the images' source label; "" = none
        self.proxy_networks = ["bridge", CFG.network]
        self.connect_fails = False

    def __call__(self, argv, check=False, **_kw):
        self.calls.append(argv[1:])
        a = argv[1:]
        out, code = "", 0
        if a[:2] == ["network", "inspect"]:
            if self.network is None:
                code = 1
            else:
                out = json.dumps([self.network])
        elif a[:2] == ["network", "create"]:
            self.network = {"Internal": "--internal" in a, "IPAM": {"Config": [{"Subnet": "10.9.0.0/24"}]},
                            "Options": dict(a[i + 1].split("=", 1) for i, o in enumerate(a) if o == "-o")}
        elif a[0] == "version":
            out = self.api + "\n"
        elif a[:2] == ["image", "inspect"]:
            out = self.src
        elif a[0] == "ps":
            out = self.sessions
        elif a[0] == "inspect":
            out, code = (self.proxy, 0) if self.proxy else ("", 1)
            if self.proxy and ".NetworkSettings.Networks" in a[a.index("-f") + 1]:
                # Running, restarting, the egress label (an empty field when it is missing), then the networks:
                # whitespace between the fields, as docker prints whatever separator the template asks for.
                out = "\n".join([*out.split(" ", 2), *self.proxy_networks])
        elif a[0] == "rm":
            self.proxy = ""
        elif a[0] == "run":  # the proxy: up, with the digest it was labelled with, on its --network only
            digest = next(v.split("=", 1)[1] for v in a if v.startswith(f"{agent_box.LABEL}.egress="))
            self.proxy, self.proxy_networks = f"true false {digest}", [a[a.index("--network") + 1]]
        elif a[:2] == ["network", "connect"]:
            if self.connect_fails:
                code = 1
            else:
                self.proxy_networks.append(a[2])
        if check and code:
            raise subprocess.CalledProcessError(code, argv, output=out, stderr="docker failed")
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")


def test_the_box_network_is_internal_and_the_proxy_gets_its_allowlist(tmp_path):
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker()
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    mode = "com.docker.network.bridge.gateway_mode_"
    assert ["network", "create", "--internal", "-o", f"{mode}ipv4=isolated", "-o", f"{mode}ipv6=isolated",
            "--label", f"{agent_box.LABEL}=1", CFG.network] in d.calls
    (run,) = [c for c in d.calls if c[0] == "run"]
    assert "BOX_EGRESS=github.com" in run and "BOX_ALLOW=10.9.0.0/24" in run
    assert ["network", "connect", CFG.network, CFG.proxy] in d.calls


def test_a_network_with_a_route_out_is_refused_and_a_current_proxy_is_kept(tmp_path):
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    with pytest.raises(agent_box.BoxRefused, match="internal"):
        agent_box.ensure_infra(cfg, ["github.com"], run=FakeDocker(network={**NET, "Internal": False}))
    d = FakeDocker(network=NET, proxy="true false " + agent_box.egress_digest(["github.com"], "10.9.0.0/24",
                                                                        agent_box.image_source()))
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert not [c for c in d.calls if c[0] in ("run", "rm", "build")]
    d = FakeDocker(network=NET, proxy="true false stale")  # the allowlist changed: the proxy is replaced
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert ["rm", "-f", CFG.proxy] in d.calls and [c for c in d.calls if c[0] == "run"]


@pytest.mark.parametrize("options", [None, {}, *({k: v} for k, v in agent_box.ISOLATED.items()),
                                     {**agent_box.ISOLATED, "com.docker.network.bridge.gateway_mode_ipv6": "nat"}])
def test_a_network_with_a_host_address_is_refused_and_a_session_on_it_is_left_alone(tmp_path, options):
    """Either IP version without the mode is refused, with how to recreate it, before anything on it is touched."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker(network={**NET, "Options": options}, proxy="true false stale", src="old", sessions="c1\n")
    with pytest.raises(agent_box.BoxRefused, match="gives the host an address") as exc:
        agent_box.ensure_infra(cfg, ["github.com"], run=d)
    for step in (f"label={agent_box.LABEL}.session", f"docker rm -f {CFG.proxy}", f"docker network rm {CFG.network}",
                 "ai-audit agent-box setup"):
        assert step in str(exc.value)
    assert "`ai-audit agent-box setup`" in error_signatures.signature(f"BoxRefused: {exc.value}")  # a notice is cut
    assert [c[:2] for c in d.calls] == [["version", "-f"], ["network", "inspect"], ["network", "inspect"]]


@pytest.mark.parametrize("api", ["1.47", "1.9"])
@pytest.mark.parametrize("network", [None, NET])
def test_an_engine_too_old_to_keep_the_host_off_the_network_is_refused(tmp_path, api, network):
    """An engine older than the mode can ignore the option and still show it, so NET's options prove nothing there."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker(network=network, api=api)
    with pytest.raises(agent_box.BoxRefused, match="Docker Engine 28.0 or newer"):
        agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert [c[0] for c in d.calls] == ["version"]


@pytest.mark.parametrize("network", [
    {"Internal": True, "IPAM": {"Config": []}},
    {"Internal": True, "IPAM": {"Config": [{}]}},
    {"Internal": True, "IPAM": {"Config": [{"Subnet": ""}]}},
    {"Internal": True, "IPAM": {}},
    {"Internal": True},
])
def test_a_network_without_a_subnet_is_refused(tmp_path, network):
    """Docker network inspect can omit the subnet. ensure_infra must refuse that cleanly, not crash on
    Config[0], and must not hand an empty subnet to the proxy's BOX_ALLOW rule."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker(network={"Options": NET["Options"], **network})
    with pytest.raises(agent_box.BoxRefused, match="recreate it with an explicit subnet") as exc:
        agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert all(f"-o {k}={v}" in str(exc.value) for k, v in agent_box.ISOLATED.items())  # else the next run refuses it
    assert not [c for c in d.calls if c[0] == "run"]


def test_a_proxy_in_a_restart_loop_is_replaced_with_a_tmpfs_that_survives_a_restart(tmp_path):
    """After a reboot docker restarted the proxy with its tmpfs 755 root: it failed to start every time and still
    read Running true. ensure_infra replaces it, and the new one's tmpfs mode is said outright."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    digest = agent_box.egress_digest(["github.com"], "10.9.0.0/24", agent_box.image_source())
    d = FakeDocker(network=NET, proxy="true true " + digest)
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert ["rm", "-f", CFG.proxy] in d.calls
    (run,) = [c for c in d.calls if c[0] == "run"]
    assert run[run.index("--tmpfs") + 1] == f"{agent_box.BOX_TMP}:mode=1777"


def test_a_proxy_that_never_joined_the_box_network_is_replaced_by_the_next_run(tmp_path):
    """`docker network connect` failed after the proxy started: it runs with the right digest, on the bridge only."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker(network=NET)
    d.connect_fails = True
    with pytest.raises(agent_box.BoxRefused, match="docker failed"):
        agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert d.proxy.startswith("true false ") and d.proxy_networks == ["bridge"]
    d.connect_fails = False
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    assert d.proxy_networks == ["bridge", CFG.network]
    d.calls.clear()
    agent_box.ensure_infra(cfg, ["github.com"], run=d)  # and once it is on the network, it is kept
    assert not [c for c in d.calls if c[0] in ("run", "rm")]


@pytest.mark.parametrize("unattended", [True, False])
def test_an_image_built_from_older_box_files_is_rebuilt_unless_that_cuts_off_a_session(tmp_path, unattended):
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    with pytest.raises(agent_box.BoxRefused, match="older docker/agent-box files"):
        agent_box.ensure_infra(cfg, ["github.com"], run=FakeDocker(network=NET, src="old", sessions="c1\n"),
                               unattended=True)
    d = FakeDocker(network=NET, src="old")
    agent_box.ensure_infra(cfg, ["github.com"], run=d, unattended=unattended)
    builds = [c for c in d.calls if c[0] == "build"]
    assert len(builds) == 2 and all(f"{agent_box.LABEL}.src={agent_box.image_source()}" in b for b in builds)
    assert ["rm", "-f", cfg.proxy] in d.calls  # a proxy from the old image is replaced too


def test_a_proxy_a_running_session_uses_is_not_replaced_by_an_unattended_caller(tmp_path, monkeypatch):
    """The allowlist changed while a box session runs: the pack loop's next session is refused, the proxy kept."""
    d = FakeDocker(network=NET, proxy="true false stale", sessions="c1\n")
    _old_network(tmp_path, monkeypatch, d)
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    r, p = _red(tmp_path)
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert "would cut off the box session running now" in r.error and r.box_refused and r.untried
    assert d.proxy == "true false stale" and not [c for c in d.calls if c[0] in ("rm", "run")]


@pytest.mark.parametrize("proxy, networks, sessions, unattended", [
    ("true false stale", ["bridge", CFG.network], "", True),  # no session to cut off
    ("true false stale", ["bridge", CFG.network], "c1\n", False),  # a person's `ai-audit agent-box setup`
    ("true true stale", ["bridge", CFG.network], "c1\n", True),  # a restart loop: it serves no session
    ("false false stale", ["bridge", CFG.network], "c1\n", True),  # stopped
    ("true false stale", ["bridge"], "c1\n", True),  # never joined the box network
    ("", [], "c1\n", True),  # gone
])
def test_a_proxy_no_session_can_be_using_is_still_replaced(tmp_path, proxy, networks, sessions, unattended):
    d = FakeDocker(network=NET, proxy=proxy, sessions=sessions)
    d.proxy_networks = networks
    agent_box.ensure_infra(dataclasses.replace(CFG, root=str(tmp_path)), ["github.com"], run=d, unattended=unattended)
    assert d.proxy.startswith("true false ") and "stale" not in d.proxy
    assert d.proxy_networks == ["bridge", CFG.network]


def test_a_proxy_missing_its_egress_label_is_still_on_the_box_network(tmp_path):
    """`docker inspect` prints the egress label as an empty field: it must not shift the network names up and hide
    the box network, or a healthy proxy used by a running session would be removed under it."""
    cfg = dataclasses.replace(CFG, root=str(tmp_path))
    d = FakeDocker(network=NET, proxy="true false ", sessions="c1\n")  # an older proxy: no egress label
    d.proxy_networks = [CFG.network, "bridge"]  # docker lists a container's networks in no fixed order
    with pytest.raises(agent_box.BoxRefused, match="older allowlist"):
        agent_box.ensure_infra(cfg, ["github.com"], run=d, unattended=True)
    assert not [c for c in d.calls if c[0] in ("rm", "run")]  # the proxy the session uses is left alone


def test_editing_a_nested_box_file_marks_images_stale(tmp_path, monkeypatch):
    docker_dir = tmp_path / "docker"
    nested = docker_dir / "scripts" / "helper.sh"
    nested.parent.mkdir(parents=True)
    (docker_dir / "Dockerfile").write_text("FROM scratch\n")
    nested.write_text("echo v1\n")
    monkeypatch.setattr(agent_box, "DOCKER_DIR", docker_dir)

    before = agent_box.image_source()
    nested.write_text("echo v2\n")
    after = agent_box.image_source()
    assert after != before

    cfg = dataclasses.replace(CFG, root=str(tmp_path / "box"))
    with pytest.raises(agent_box.BoxRefused, match="older docker/agent-box files"):
        agent_box.ensure_infra(cfg, ["github.com"], run=FakeDocker(network=NET, src=before, sessions="c1\n"),
                               unattended=True)
    d = FakeDocker(network=NET, src=before)
    agent_box.ensure_infra(cfg, ["github.com"], run=d)
    builds = [c for c in d.calls if c[0] == "build"]
    assert len(builds) == 2 and all(f"{agent_box.LABEL}.src={after}" in b for b in builds)

    moved = docker_dir / "other" / "helper.sh"
    moved.parent.mkdir()
    nested.rename(moved)
    assert agent_box.image_source() != after


def test_nul_in_box_file_content_cannot_hash_as_another_file_set(tmp_path, monkeypatch):
    """A file whose bytes embed another path must not hash as that other set.

    ``image_source`` labels the images ``_ensure_infra`` treats as current. NUL framing hashed
    ``a.txt`` containing ``hi\0b.txt\0zz`` the same as ``a.txt=hi`` plus ``b.txt=zz``, so a changed
    ``docker/agent-box`` tree could pass the staleness check.
    """
    original = tmp_path / "original"
    original.mkdir()
    (original / "a.txt").write_bytes(b"hi")
    (original / "b.txt").write_bytes(b"zz")
    spliced = tmp_path / "spliced"
    spliced.mkdir()
    (spliced / "a.txt").write_bytes(b"hi\0b.txt\0zz")

    monkeypatch.setattr(agent_box, "DOCKER_DIR", original)
    labelled = agent_box.image_source()
    monkeypatch.setattr(agent_box, "DOCKER_DIR", spliced)
    assert agent_box.image_source() != labelled

    cfg = dataclasses.replace(CFG, root=str(tmp_path / "box"))
    with pytest.raises(agent_box.BoxRefused, match="older docker/agent-box files"):
        agent_box.ensure_infra(cfg, ["github.com"], run=FakeDocker(network=NET, src=labelled, sessions="c1\n"),
                               unattended=True)


def test_the_box_writes_temp_files_to_its_scratch_tmpfs_not_tmp(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path / "n", branch="b", slug="o/r")
    env = agent_box.box_env(CFG, gh_token="t", agent_token="a", api_key="k", base_url="https://h")
    argv = agent_box.command(box, CFG, ["-p", "x"], sorted(env), claude_bin="/bin/sh", uid=1000, gid=1000)
    tmpfs = [argv[i + 1].split(":", 1)[0] for i, a in enumerate(argv) if a == "--tmpfs"]
    assert env["TMPDIR"] == agent_box.BOX_TMP and agent_box.BOX_TMP in tmpfs and "/tmp" not in tmpfs


def test_sweep_removes_old_leftover_boxes_only(tmp_path):
    cfg = agent_box.BoxConfig(root=str(tmp_path))
    for n in ("old", "young", "live"):
        (tmp_path / n).mkdir()
    old = time.time() - agent_box.SWEEP_AGE_S - 60
    os.utime(tmp_path / "old", (old, old))
    os.utime(tmp_path / "live", (old, old))

    (tmp_path / "paused").mkdir()
    os.utime(tmp_path / "paused", (old, old))

    def run(argv, **_kw):
        out = "argus-box-live running\nargus-box-paused paused\n" if argv[1] == "ps" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    assert agent_box.sweep(cfg, run=run) == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live", "paused", "young"]


def test_sweep_removes_nothing_when_docker_ps_fails(tmp_path):
    cfg = agent_box.BoxConfig(root=str(tmp_path))
    (tmp_path / "live").mkdir()
    old = time.time() - agent_box.SWEEP_AGE_S - 60
    os.utime(tmp_path / "live", (old, old))
    calls = []

    def run(argv, **kw):
        calls.append(argv[1])
        if argv[1] == "ps":  # daemon down: non-zero exit, no listing
            if kw.get("check"):
                raise subprocess.CalledProcessError(1, argv, "", "Cannot connect to the Docker daemon")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Cannot connect to the Docker daemon")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assert agent_box.sweep(cfg, run=run) == []  # an unknown running set deletes nothing
    assert (tmp_path / "live").is_dir() and "rm" not in calls


def test_sweep_leaves_a_kept_box_for_a_person_and_survives_a_hung_docker(tmp_path):
    cfg = agent_box.BoxConfig(root=str(tmp_path))
    old = time.time() - agent_box.SWEEP_AGE_S - 60
    for n in ("kept", "stuck"):
        (tmp_path / n).mkdir()
    (tmp_path / "kept" / agent_box.KEPT).write_text("no PR\n")
    for p in (tmp_path / "kept" / agent_box.KEPT, tmp_path / "kept", tmp_path / "stuck"):
        os.utime(p, (old, old))

    def run(argv, **kw):
        if argv[1] == "rm":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout", 0))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    assert agent_box.sweep(cfg, run=run) == []  # the hung rm is skipped, not raised into the loop
    assert sorted(p.name for p in tmp_path.iterdir()) == ["kept", "stuck"]


def test_a_transcript_is_found_in_the_box_state_only_for_an_id_shaped_session(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    (box.state / "projects" / "-work").mkdir(parents=True)
    (box.state / "projects" / "-work" / "abcdef12-3456.jsonl").write_text("{}\n")
    assert agent_box.transcript(box, "abcdef12-3456") is not None
    assert agent_box.transcript(box, "*") is None and agent_box.transcript(box, "../x") is None


def test_a_transcript_outside_the_box_state_is_never_read(tmp_path):
    host = tmp_path / "host-projects" / "-home-x"
    host.mkdir(parents=True)
    (host / "abcdef12-9999.jsonl").write_text("{}\n")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="b", slug="o/r")
    (box.state / "projects").mkdir(parents=True)
    (box.state / "projects" / "-work").symlink_to(host)  # a session pointing its project dir at a host one
    assert agent_box.transcript(box, "abcdef12-9999") is None


def test_wanted_follows_the_env_then_the_config():
    on = agent_box.BoxConfig(enabled=True)
    assert agent_box.wanted(on, {}) and not agent_box.wanted(CFG, {})
    assert not agent_box.wanted(on, {agent_box.ENV_VAR: "0"}) and agent_box.wanted(CFG, {agent_box.ENV_VAR: "1"})
    assert agent_box.wanted(on, {agent_box.ENV_VAR: "ture"})  # a typo never runs a session as the owner
    assert agent_box.load_config().enabled  # a person turned it on (2026-12-16); turning it off is a person's commit too


def test_a_quoted_false_does_not_enable_the_box(tmp_path):
    """The box config is operator YAML. A quoted enabled value stays a string; bool("false") is True."""
    path = tmp_path / "agent_box.yaml"
    path.write_text('enabled: "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        agent_box.load_config(path)
    path.write_text('enabled: "no"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="enabled must be a boolean"):
        agent_box.load_config(path)
    path.write_text("enabled: false\n", encoding="utf-8")
    assert agent_box.load_config(path).enabled is False
    path.write_text("enabled: true\n", encoding="utf-8")
    assert agent_box.load_config(path).enabled is True


def test_load_config_requires_egress_hosts_to_be_a_nonblank_sequence(tmp_path):
    path = tmp_path / "agent_box.yaml"
    path.write_text("egress: pypi.org\n", encoding="utf-8")
    with pytest.raises(ValueError, match="egress must be a list or tuple"):
        agent_box.load_config(path)
    path.write_text("egress: [\" pypi.org \", \"  \"]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="egress must not contain empty or blank hosts"):
        agent_box.load_config(path)
    path.write_text("egress: [\" PyPI.org \"]\n", encoding="utf-8")
    assert agent_box.load_config(path).egress == ("pypi.org",)


# ── the pack loop's boxed session ────────────────────────────────────────────

def test_a_boxed_session_never_makes_a_worktree_or_runs_git_in_the_clone(tmp_path, monkeypatch):
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-x", slug="o/r")
    seen: dict = {}

    class FakeApi:
        base = "http://x"

        def handoff(self, _repo, pid):
            return {"ids": [pid], "prompt": "do it"}

    def session(_bin, prompt, cwd, *, budget_usd, model, note="", billing="api", box=None):
        seen.update(prompt=prompt, cwd=cwd, box=box)
        return {"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: resolved", "session_id": "abcdef12"}

    def no(*_a, **_k):
        raise AssertionError("host git on a boxed session")

    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setattr(pack_loop, "make_box", lambda _p: box)
    monkeypatch.setattr(pack_loop, "make_worktree", no)
    monkeypatch.setattr(pack_loop, "pr_for", no)
    monkeypatch.setattr(pack_loop, "remove_if_empty", no)
    monkeypatch.setattr(pack_loop, "run_session", session)
    monkeypatch.setattr(agent_box, "pr_for", lambda slug, branch, **_k: f"https://github.com/{slug}/pull/1")
    discarded = []
    monkeypatch.setattr(agent_box, "discard", lambda b: discarded.append(b))
    import auditor.agent_pack as ap
    monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "resolved"})
    pick = pack_loop.Pick(id="pack-r-x", repo="r", severity="MEDIUM", score=1, status="open", checkout="/x/r",
                          title="Off-by-one in the page count")
    o = pack_loop.work_one(pick, api=FakeApi(), output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7)
    assert seen["box"] is box and seen["cwd"] == box.work and "agent box" in seen["prompt"]
    assert "need torch or another Python version" in seen["prompt"]
    assert (o.box, o.worktree, o.pr_url) == ("n", "", "https://github.com/o/r/pull/1")
    assert discarded == [box]


def _boxed_pick(tmp_path, monkeypatch, *, pr_url="", billing="api", session=None, handoff=None):
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-x", slug="o/r")
    box.dir.mkdir()
    calls: dict = {"discard": [], "keep": [], "worktree": []}

    class FakeApi:
        base = "http://x"

        def handoff(self, _repo, pid):
            return {"ids": [pid], "prompt": "do it"}

        def release(self, *_a, **_k):
            return {}

    def default_session(_bin, _prompt, _cwd, *, budget_usd, model, note="", billing="api", box=None):
        return {"total_cost_usd": 0.1, "num_turns": 2, "result": "RESULT: blocked", "session_id": "abcdef12"}

    def worktree(checkout, pid):
        calls["worktree"].append(pid)
        return tmp_path / "wt", "fix/pack-loop-x"

    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setattr(pack_loop, "billing_for", lambda _pid: billing)
    monkeypatch.setattr(pack_loop, "make_box", lambda _p: box)
    monkeypatch.setattr(pack_loop, "make_worktree", worktree)
    monkeypatch.setattr(pack_loop, "pr_for", lambda *_a, **_k: "")
    monkeypatch.setattr(pack_loop, "remove_if_empty", lambda *_a, **_k: None)
    monkeypatch.setattr(pack_loop, "run_session", session or default_session)
    monkeypatch.setattr(agent_box, "pr_for", lambda slug, branch, **_k: pr_url)
    monkeypatch.setattr(agent_box, "discard", lambda b: calls["discard"].append(b))
    monkeypatch.setattr(agent_box, "stop", lambda b, **_k: None)
    import auditor.agent_pack as ap
    monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "open"})
    pick = pack_loop.Pick(id="pack-r-x", repo="r", severity="MEDIUM", score=1, status="open", checkout="/x/r",
                          title="Off-by-one in the page count")
    api = FakeApi()
    if handoff is not None:
        monkeypatch.setattr(api, "handoff", handoff)
    o = pack_loop.work_one(pick, api=api, output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7)
    return o, box, calls


def _old_network(tmp_path, monkeypatch, docker=None):
    """The real ensure_infra, over *docker*: by default one whose box network gives the host an address."""
    real, docker = agent_box.ensure_infra, docker or FakeDocker(network={**NET, "Options": {}})
    monkeypatch.setattr(agent_box, "load_config", lambda: dataclasses.replace(CFG, root=str(tmp_path / "boxes")))
    monkeypatch.setattr(agent_box, "ensure_infra", lambda *a, **k: real(*a, **{**k, "run": docker}))
    monkeypatch.setenv(agent_box.BASE_URL_VAR, "https://audit.example.dev")
    monkeypatch.setenv(agent_box.ENV_VAR, "1")

    def no(*_a, **_k):
        raise AssertionError("a session or a host worktree")

    for name in ("run_session", "make_worktree", "branch_worktree"):
        monkeypatch.setattr(pack_loop, name, no)


def test_a_pack_that_meets_an_old_network_is_released_and_never_worked_on_the_host(tmp_path, monkeypatch):
    _old_network(tmp_path, monkeypatch)
    released = []

    class FakeApi:
        base = "http://x"

        def handoff(self, _repo, pid):
            return {"ids": [pid], "prompt": "do it"}

        def release(self, pid, *_a, **_k):
            released.append(pid)

    monkeypatch.setattr(pack_loop, "billing_for", lambda _pid: "api")
    import auditor.agent_pack as ap
    monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "claimed"})
    pick = pack_loop.Pick(id="pack-r-x", repo="r", severity="MEDIUM", score=1, status="open", checkout="/x/r",
                          title="Off-by-one in the page count")
    o = pack_loop.work_one(pick, api=FakeApi(), output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7,
                           model=pack_loop.SONNET)
    assert "gives the host an address" in o.error and "agent-box setup" in o.error
    assert o.box_refused and released == ["pack-r-x"] and (o.box, o.worktree, o.cost_usd) == ("", "", 0)


def test_a_pr_that_meets_an_old_network_gets_no_session_on_the_host(tmp_path, monkeypatch):
    _old_network(tmp_path, monkeypatch)
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    r, p = _red(tmp_path)
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert "gives the host an address" in r.error and r.box_refused and r.untried


def test_a_boxed_session_that_opened_no_pr_keeps_its_clone(tmp_path, monkeypatch):
    o, box, calls = _boxed_pick(tmp_path, monkeypatch)
    assert calls["discard"] == [] and box.dir.is_dir() and (box.dir / agent_box.KEPT).is_file()
    assert "kept" in o.error and str(box.dir) in o.error


def test_a_boxed_session_that_raises_keeps_its_clone(tmp_path, monkeypatch):
    """A raise after the session starts (the client dies once it has committed) must not discard the clone."""
    def boom(*_a, **_k):
        raise OSError("docker died")

    o, box, calls = _boxed_pick(tmp_path, monkeypatch, session=boom)
    assert calls["discard"] == [] and (box.dir / agent_box.KEPT).is_file()
    assert "OSError" in o.error and "kept" in o.error


def _no_docker(*_a, **_k):
    return subprocess.CompletedProcess([], 0, "", "")


def test_a_kept_box_moves_the_sessions_git_dir_out_of_the_work_tree(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="b", slug="o/r")
    box.work.mkdir(parents=True)
    (box.work / ".git").mkdir()
    (box.work / ".git" / "config").write_text("[core]\n\tfsmonitor = planted\n")
    agent_box.keep(box, "no PR", run=_no_docker)
    assert not (box.work / ".git").exists()
    assert (box.dir / agent_box.UNTRUSTED_GIT / "config").read_text().endswith("planted\n")
    assert agent_box.UNTRUSTED_GIT in (box.dir / agent_box.KEPT).read_text()


def test_a_kept_box_moves_a_symlinked_git_dir_without_following_it(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="b", slug="o/r")
    box.work.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (box.work / ".git").symlink_to(target)
    agent_box.keep(box, "no PR", run=_no_docker)
    assert not (box.work / ".git").is_symlink() and (box.dir / agent_box.UNTRUSTED_GIT).is_symlink()
    assert target.is_dir()


def test_a_boxed_sessions_pr_is_one_it_opened_from_the_repo_itself(monkeypatch):
    from datetime import UTC, datetime

    rows = [{"url": "https://github.com/o/r/pull/9", "createdAt": "2026-12-15T10:00:00Z", "isCrossRepository": True},
            {"url": "https://github.com/o/r/pull/3", "createdAt": "2026-11-01T10:00:00Z", "isCrossRepository": False}]
    monkeypatch.setattr(agent_box.subprocess, "run",
                        lambda *_a, **_k: subprocess.CompletedProcess([], 0, json.dumps(rows), ""))
    start = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
    assert agent_box.pr_for("o/r", "fix/pack-loop-x", since=start) == ""  # a fork's PR, and an earlier attempt's
    rows.append({"url": "https://github.com/o/r/pull/12", "createdAt": "2026-12-15T09:30:00Z",
                 "isCrossRepository": False})
    assert agent_box.pr_for("o/r", "fix/pack-loop-x", since=start) == "https://github.com/o/r/pull/12"


def test_a_plan_billed_pack_is_refused_before_its_claim_while_the_box_is_on(tmp_path, monkeypatch):
    """#1143: it used to run on the host, as the owner, with the box switched on."""
    def no(*_a, **_k):
        raise AssertionError("a plan session ran on the host")

    with pytest.raises(pack_loop.NotStarted) as no_start:
        _boxed_pick(tmp_path, monkeypatch, billing="plan", session=no, handoff=no)
    assert no_start.value.code == "plan_unboxed" and pack_loop.BILLING_VAR in no_start.value.why


def test_a_plan_billed_fix_of_a_host_prs_ci_is_refused_while_the_box_is_on(tmp_path, monkeypatch):
    """The host's setting is at fault, not the PR: it isn't handed to a person and keeps its attempt."""
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "plan")
    monkeypatch.setattr(pack_loop, "run_session", lambda *_a, **_k: pytest.fail("a session ran"))
    r, p = _red(tmp_path, box="")
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert r.box_refused and r.untried and "plan billing" in r.error and not r.result_line and r.cost_usd == 0


def test_the_boxed_docker_client_keeps_the_hosts_docker_config(tmp_path, monkeypatch):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    box.cfg.mkdir()
    monkeypatch.delenv("DOCKER_CONFIG", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    monkeypatch.setenv(agent_box.BASE_URL_VAR, "https://h.dev")
    monkeypatch.setattr(agent_box, "push_token", lambda _slug: "ghs_x")
    _argv, env = agent_box.session_command(box, "sh", ["-p", "x"], token="aat_x", billing="api", settings="s.json",
                                           host_env={}, cache_ttl="1h")
    assert env["HOME"] == agent_box.BOX_HOME  # the box's, passed on by name
    assert env["DOCKER_CONFIG"] == str(Path.home() / ".docker")  # the client still finds the host's context


def test_a_boxed_session_refuses_plan_billing_and_starts_nothing(tmp_path, monkeypatch):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    monkeypatch.setattr(pack_loop.agent_tokens, "session_token", lambda _agent: "aat_x")

    def started(*_a, **_k):
        raise AssertionError("a plan session started in the box")

    monkeypatch.setattr(pack_loop, "_run_group", started)
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, billing="plan", box=box)
    assert res["is_error"] and "plan billing" in res["result"]


# ── CI-fix and review sessions on a box-opened PR (#954) ─────────────────────

def test_a_pr_box_clones_the_pr_branch_and_pushes_back_to_it(tmp_path, checkout):
    _git(checkout, "checkout", "-q", "-b", "fix/pack-loop-r-abc")
    _git(checkout, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "the fix")
    _git(checkout, "push", "-q", "origin", "fix/pack-loop-r-abc")
    cfg = agent_box.BoxConfig(root=str(tmp_path / "boxes"))
    box = agent_box.prepare(checkout, "pack-r-abc", "o/r", "fix/pack-loop-r-abc", cfg, identity=("n", "e"),
                            start="fix/pack-loop-r-abc")
    assert _git(box.work, "log", "-1", "--format=%s").strip() == "the fix"
    assert _git(box.work, "rev-parse", "refs/remotes/origin/dev") == _git(checkout, "rev-parse", "origin/dev")
    assert _git(box.work, "rev-parse", "--abbrev-ref", "@{upstream}").strip() == "origin/fix/pack-loop-r-abc"
    for bad in ("-x", "a..b", "../etc"):
        with pytest.raises(agent_box.BoxRefused):
            agent_box.prepare(checkout, "pack-r-abc", "o/r", "b", cfg, identity=("n", "e"), start=bad)


def _no_host(monkeypatch):
    def no(*_a, **_k):
        raise AssertionError("a host worktree for a box-opened PR")

    monkeypatch.setattr(pack_loop, "branch_worktree", no)
    monkeypatch.setattr(pack_loop, "_git", no)


def _red(tmp_path, *, box="b1", state="red"):
    r = pack_loop.CiResult(url="https://github.com/o/r/pull/1", pack_id="pack-r-x", repo="r", state=state)
    p = {"branch": "fix/pack-loop-r-x", "checkout": str(tmp_path / "co"), "fixes": 1, "reviews": 1, "box": box}
    return r, p


def test_a_box_opened_prs_ci_fix_runs_in_a_box_on_its_branch(tmp_path, monkeypatch):
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-r-x", slug="o/r")
    made, seen, gone = [], {}, []

    def git(*args):
        return subprocess.run(["git", "-C", str(box.work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    box.work.mkdir(parents=True)
    git("init", "-q", "-b", box.branch)
    git("commit", "-q", "--allow-empty", "-m", "opened")
    start = git("rev-parse", "HEAD")
    monkeypatch.setattr(pack_loop, "make_pr_box", lambda repo, co, pid, branch: made.append(branch) or box)
    monkeypatch.setattr(pack_loop, "failure_detail", lambda _v, cwd: seen.setdefault("logs_cwd", cwd) and "")

    def session(_bin, prompt, cwd, *, box=None, **_kw):
        seen.update(prompt=prompt, cwd=cwd, box=box)
        git("commit", "-q", "--allow-empty", "-m", "fix")
        return {"total_cost_usd": 0.1, "num_turns": 1, "result": "RESULT: pushed", "session_id": "abcdef12"}

    monkeypatch.setattr(pack_loop, "run_session", session)
    monkeypatch.setattr(agent_box, "discard", lambda b: gone.append(b))
    r, p = _red(tmp_path)
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert made == ["fix/pack-loop-r-x"] and seen["box"] is box and seen["cwd"] == box.work
    assert seen["logs_cwd"] == tmp_path / "co"  # CI logs are read on the host, never from the clone
    assert "agent box" in seen["prompt"] and (r.box, r.error) == ("n", "") and gone == [box]
    assert (r.start_head, r.left_head) == (start, git("rev-parse", "HEAD")) and start != r.left_head


@pytest.mark.parametrize("why, env, model, state", [
    ("box is off", {agent_box.ENV_VAR: "0"}, pack_loop.SONNET, "red"),
    ("plan billing", {pack_loop.BILLING_VAR: "plan"}, pack_loop.SONNET, "red"),
    ("fix loop", {}, "grok-4-2", "red"),
])
def test_a_box_opened_pr_never_gets_a_host_session(tmp_path, monkeypatch, why, env, model, state):
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    def no(*_a, **_k):
        raise AssertionError("a session ran")

    monkeypatch.setattr(pack_loop, "run_session", no)
    monkeypatch.setattr(pack_loop, "make_pr_box", no)
    import auditor.fix_loop as fl
    monkeypatch.setattr(fl, "run_ci_fix", no)
    r, p = _red(tmp_path, state=state)
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=model, max_fixes=3)
    assert r.result_line.startswith("RESULT: cant_fix") and why in r.result_line and r.cost_usd == 0


def test_a_failed_box_session_keeps_its_box_and_a_refused_one_does_not(tmp_path, monkeypatch):
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-r-x", slug="o/r")
    monkeypatch.setattr(pack_loop, "make_pr_box", lambda *_a: box)
    monkeypatch.setattr(pack_loop, "failure_detail", lambda *_a: "")
    fate: list = []
    monkeypatch.setattr(agent_box, "keep", lambda b, why: fate.append("keep"))
    monkeypatch.setattr(agent_box, "discard", lambda b: fate.append("discard"))
    # a refused session gives its attempt back, so it is retried without end: kept, its boxes would fill the disk
    no_credit = {"is_error": True, "result": "no credit", "api_error_status": 402}
    for res, want in (({"is_error": True, "result": "push failed"}, "keep"),
                      ({"is_error": True, "result": "agent box: no key", "box_refused": True, "box_fault": True}, "discard"),
                      (no_credit, "discard"), ({**no_credit, "total_cost_usd": 0.2}, "keep")):
        monkeypatch.setattr(pack_loop, "run_session", lambda *_a, res=res, **_k: res)
        r, p = _red(tmp_path)
        pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
        assert fate.pop() == want
        assert r.box_refused is bool(res.get("box_fault"))


def test_a_ci_box_session_that_raises_keeps_its_clone(tmp_path, monkeypatch):
    """fix_pr used to set ran only after run_session returned, so a raise discarded unpushed commits."""
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-r-x", slug="o/r")
    box.dir.mkdir()
    monkeypatch.setattr(pack_loop, "make_pr_box", lambda *_a: box)
    monkeypatch.setattr(pack_loop, "failure_detail", lambda *_a: "")

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="claude", timeout=1)

    monkeypatch.setattr(pack_loop, "run_session", boom)
    fate: list = []
    monkeypatch.setattr(agent_box, "keep", lambda b, why: fate.append("keep"))
    monkeypatch.setattr(agent_box, "discard", lambda b: fate.append("discard"))
    r, p = _red(tmp_path)
    r = pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert fate == ["keep"] and "TimeoutExpired" in r.error and "kept" in r.error


def test_an_interrupted_ci_box_session_keeps_its_clone(tmp_path, monkeypatch):
    """An exception fix_pr doesn't handle (Ctrl-C) leaves no error on the result: the clone is kept all the same."""
    _no_host(monkeypatch)
    monkeypatch.setenv(agent_box.ENV_VAR, "1")
    monkeypatch.setenv(pack_loop.BILLING_VAR, "api")
    box = agent_box.Box(name="n", dir=tmp_path / "box", branch="fix/pack-loop-r-x", slug="o/r")
    monkeypatch.setattr(pack_loop, "make_pr_box", lambda *_a: box)
    monkeypatch.setattr(pack_loop, "failure_detail", lambda *_a: "")

    def stopped(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(pack_loop, "run_session", stopped)
    fate: list = []
    monkeypatch.setattr(agent_box, "keep", lambda b, why: fate.append("keep"))
    monkeypatch.setattr(agent_box, "discard", lambda b: fate.append("discard"))
    r, p = _red(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        pack_loop.fix_pr(r, p, {}, binary="claude", budget_usd=1.0, model=pack_loop.SONNET, max_fixes=3)
    assert fate == ["keep"] and "interrupted" in r.error


def test_a_box_session_that_fails_before_it_starts_is_refused(tmp_path, monkeypatch):
    """No container ran, so there is nothing to keep: the caller reads box_refused and discards the clone."""
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    monkeypatch.setattr(pack_loop, "session_settings", lambda _agent: ("aat_x", tmp_path / "s.json"))

    def no(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(agent_box, "session_command", no)
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, box=box)
    assert res["box_refused"] and res["box_fault"] and res["is_error"] and "disk full" in res["result"]
    monkeypatch.setattr(pack_loop, "session_settings", no)
    assert pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, box=box)["box_refused"]


def test_the_ci_pass_knows_which_prs_a_box_opened(tmp_path):
    out = tmp_path / "out"
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "2026-12-15.jsonl").write_text(json.dumps(
        {"pick": {"id": "p1", "repo": "r", "checkout": "/x/r"}, "branch": "b", "pr_url": "u/9", "box": "p1-box"}) + "\n")
    got = {}

    def fixer(r, p, v, **_kw):
        got.update(p)
        return r

    red = {"state": "OPEN", "statusCheckRollup": [{"__typename": "CheckRun", "name": "pytest", "status": "COMPLETED",
                                                   "conclusion": "FAILURE", "detailsUrl": "x"}]}
    pack_loop.ci_pass(out, binary="c", per_pack_usd=1, budget_left=lambda *_a: 10, view=lambda _u: red, fixer=fixer,
                      sync=lambda _r: "ok")
    assert got["box"] == "p1-box"


def _smoke_run(failure, *, allow_github: bool = False):
    """A docker stand-in: *failure* is ``oserror``, ``timeout`` or a curl/docker exit code."""
    def run(argv, **_kw):
        url = argv[-1]
        via_proxy = any(a.startswith("HTTPS_PROXY=") for a in argv)
        if allow_github and via_proxy and url == "https://github.com/":
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if failure == "oserror":
            raise OSError("docker not found")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 60)
        return subprocess.CompletedProcess(argv, failure, stdout="", stderr="")
    return run


@pytest.mark.parametrize("failure", ["oserror", "timeout", 125, 126, 127])
def test_a_smoke_probe_that_did_not_run_is_not_a_pass(failure):
    """A run that raised, or docker's own exit 125/126/127, is an error, not a refusal.

    False used to mean both "curl was blocked" and "docker never ran". A refused probe's False counted as
    blocked, so ``ok`` was True when every refused probe failed to run — including when an allowed host did
    answer, which hid a broken probe behind a real reach.
    """
    # only api.anthropic.com: reach skips it, so nothing is probed as reachable
    empty = agent_box.smoke(CFG, ["api.anthropic.com"], run=_smoke_run(failure))
    assert empty["reach"] == {}
    assert empty["ok"] is False
    assert set(empty["refused"].values()) == {"error"}

    answered = agent_box.smoke(CFG, ["github.com", "api.anthropic.com"], run=_smoke_run(failure, allow_github=True))
    assert answered["reach"] == {"github.com": "reached"}
    assert answered["ok"] is False
    assert set(answered["refused"].values()) == {"error"}

    missed = agent_box.smoke(CFG, ["github.com"], run=_smoke_run(failure))
    assert missed["reach"] == {"github.com": "error"}
    assert missed["ok"] is False


def test_smoke_is_not_ok_when_nothing_was_proven_reachable():
    """Curl really ran and was blocked, but no allowed host was probed: ``all([])`` must not count as reached."""
    blocked = agent_box.smoke(CFG, [], run=_smoke_run(7))
    assert blocked["reach"] == {}
    assert set(blocked["refused"].values()) == {"refused"}  # curl's own exit, not docker's 125/126/127
    assert blocked["ok"] is False
    only_api = agent_box.smoke(CFG, ["api.anthropic.com"], run=_smoke_run(22))
    assert only_api["reach"] == {} and only_api["ok"] is False


def test_a_lan_host_reached_with_a_certificate_curl_refuses_is_not_a_refusal():
    """A router's own certificate made curl exit 60, which read as "refused" though the proxy had let the box through."""
    def run(argv, **_kw):
        url, via_proxy = argv[-1], any(a.startswith("HTTPS_PROXY=") for a in argv)
        if url == "https://192.168.1.1/":
            code = 0 if "-k" in argv else 60
        else:
            code = 0 if via_proxy and url == "https://github.com/" and "-k" not in argv else 7
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

    got = agent_box.smoke(CFG, ["github.com"], run=run)
    assert got["reach"] == {"github.com": "reached"}
    assert got["refused"]["LAN gateway via proxy"] == "reached" and got["ok"] is False


def test_a_container_or_box_dir_that_could_not_be_removed_is_said(tmp_path, monkeypatch, caplog):
    box = agent_box.Box(name="b", dir=tmp_path / "b", branch="", slug="")
    box.dir.mkdir()

    def docker(argv, *, check=True, **_kw):
        got = subprocess.CompletedProcess(argv, 1, stdout="", stderr="removal is already in progress")
        if check:
            raise subprocess.CalledProcessError(1, argv, "", got.stderr)
        return got

    monkeypatch.setattr(agent_box.shutil, "rmtree", lambda *_a, **_k: None)
    agent_box.discard(box, run=docker)
    assert "couldn't remove container argus-box-b" in caplog.text and "already in progress" in caplog.text
    assert f"couldn't remove all of {box.dir}" in caplog.text


def test_a_kept_box_whose_git_could_not_be_moved_says_so(tmp_path, monkeypatch):
    box = agent_box.Box(name="b", dir=tmp_path / "b", branch="", slug="")
    (box.work / ".git").mkdir(parents=True)
    (box.dir / agent_box.UNTRUSTED_GIT / "from-before").mkdir(parents=True)  # the rename fails: the target isn't empty
    agent_box.keep(box, "no PR", run=_no_docker)
    said = (box.dir / agent_box.KEPT).read_text()
    assert (box.work / ".git").is_dir() and "could not be moved" in said and "git clone" not in said


def test_the_sessions_token_is_never_configured_for_a_plain_http_address(tmp_path, monkeypatch):
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    box = agent_box.Box(name="b", dir=tmp_path / "b", branch="", slug="")
    box.cfg.mkdir(parents=True)
    with pytest.raises(ValueError, match="plain http"):
        agent_box.write_session_files(box, agent_token="aat_x", base_url="http://audit.example", blank=())
    assert not list(box.cfg.iterdir())


def test_smoke_is_ok_when_an_allowed_host_answers_and_the_rest_are_refused():
    def run(argv, **_kw):
        url = argv[-1]
        via_proxy = any(a.startswith("HTTPS_PROXY=") for a in argv)
        if via_proxy and url == "https://github.com/":
            code = 0
        elif via_proxy and url == "http://github.com/":
            code = 22  # curl -f on the proxy's HTTP 403, not a docker failure
        else:
            code = 7
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

    got = agent_box.smoke(CFG, ["github.com", "api.anthropic.com"], run=run)
    assert got["reach"] == {"github.com": "reached"}  # api.anthropic.com is not a reach probe
    assert set(got["refused"]) == {"example.com via proxy", "github.com direct",
                                   "plain http to an allowed host via proxy", "LAN gateway via proxy"}
    assert set(got["refused"].values()) == {"refused"}
    assert got["ok"] is True
