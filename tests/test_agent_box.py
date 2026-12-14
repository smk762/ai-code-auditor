"""The agent box (auditor/agent_box.py): what a boxed pack-loop session can hold and reach."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from auditor import agent_box, merge_app, pack_loop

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


def test_the_agent_app_must_be_set_and_must_not_be_the_merge_app(monkeypatch):
    with pytest.raises(agent_box.BoxRefused, match="isn't set up"):
        agent_box.app_settings({})
    monkeypatch.setenv(merge_app.APP_ID_ENV, "42")
    with pytest.raises(agent_box.BoxRefused, match="merge route"):
        agent_box.app_settings({agent_box.APP_ID_ENV: "42", agent_box.APP_KEY_FILE_ENV: "/k.pem"})
    got = agent_box.app_settings({agent_box.APP_ID_ENV: "7", agent_box.APP_KEY_FILE_ENV: "/k.pem"})
    assert (got.app_id, got.key_file) == ("7", "/k.pem")


def test_egress_is_the_config_and_the_audit_apis_https_host_only():
    assert agent_box.egress_hosts(CFG, {agent_box.BASE_URL_VAR: "https://Audit.Example.dev/x"}) == [
        "api.anthropic.com", "audit.example.dev", "github.com"]
    for base in ("", "http://audit.example.dev"):
        with pytest.raises(agent_box.BoxRefused):
            agent_box.egress_hosts(CFG, {agent_box.BASE_URL_VAR: base})
    bad = agent_box.BoxConfig(egress=("github.com\nAllow 0.0.0.0/0",))
    with pytest.raises(agent_box.BoxRefused, match="host name"):
        agent_box.egress_hosts(bad, {agent_box.BASE_URL_VAR: "https://h.dev"})


class FakeDocker:
    def __init__(self, network=None, proxy=""):
        self.calls: list[list[str]] = []
        self.network, self.proxy = network, proxy

    def __call__(self, argv, **_kw):
        self.calls.append(argv[1:])
        a = argv[1:]
        out, code = "", 0
        if a[:2] == ["network", "inspect"]:
            if self.network is None:
                code = 1
            else:
                out = json.dumps([self.network])
        elif a[:2] == ["network", "create"]:
            self.network = {"Internal": "--internal" in a, "IPAM": {"Config": [{"Subnet": "10.9.0.0/24"}]}}
        elif a[0] == "inspect":
            out, code = (self.proxy, 0) if self.proxy else ("", 1)
        return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")


def test_the_box_network_is_internal_and_the_proxy_gets_its_allowlist():
    d = FakeDocker()
    agent_box.ensure_infra(CFG, ["github.com"], run=d)
    assert ["network", "create", "--internal", "--label", f"{agent_box.LABEL}=1", CFG.network] in d.calls
    (run,) = [c for c in d.calls if c[0] == "run"]
    assert "BOX_EGRESS=github.com" in run and "BOX_ALLOW=10.9.0.0/24" in run
    assert ["network", "connect", CFG.network, CFG.proxy] in d.calls


def test_a_network_with_a_route_out_is_refused_and_a_current_proxy_is_kept():
    with pytest.raises(agent_box.BoxRefused, match="internal"):
        agent_box.ensure_infra(CFG, ["github.com"], run=FakeDocker(network={"Internal": False, "IPAM": {
            "Config": [{"Subnet": "10.9.0.0/24"}]}}))
    net = {"Internal": True, "IPAM": {"Config": [{"Subnet": "10.9.0.0/24"}]}}
    d = FakeDocker(network=net, proxy=f"true {agent_box.egress_digest(['github.com'], '10.9.0.0/24')}")
    agent_box.ensure_infra(CFG, ["github.com"], run=d)
    assert not [c for c in d.calls if c[0] in ("run", "rm")]
    d = FakeDocker(network=net, proxy="true stale")  # the allowlist changed: the proxy is replaced
    agent_box.ensure_infra(CFG, ["github.com"], run=d)
    assert ["rm", "-f", CFG.proxy] in d.calls and [c for c in d.calls if c[0] == "run"]


def test_sweep_removes_old_leftover_boxes_only(tmp_path):
    cfg = agent_box.BoxConfig(root=str(tmp_path))
    for n in ("old", "young", "live"):
        (tmp_path / n).mkdir()
    old = time.time() - agent_box.SWEEP_AGE_S - 60
    os.utime(tmp_path / "old", (old, old))
    os.utime(tmp_path / "live", (old, old))

    def run(argv, **_kw):
        out = "argus-box-live running\n" if argv[1] == "ps" else ""
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

    assert agent_box.sweep(cfg, run=run) == ["old"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["live", "young"]


def test_a_transcript_is_found_in_the_box_state_only_for_an_id_shaped_session(tmp_path):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    (box.state / "projects" / "-work").mkdir(parents=True)
    (box.state / "projects" / "-work" / "abcdef12-3456.jsonl").write_text("{}\n")
    assert agent_box.transcript(box, "abcdef12-3456") is not None
    assert agent_box.transcript(box, "*") is None and agent_box.transcript(box, "../x") is None


def test_wanted_follows_the_env_then_the_config():
    on = agent_box.BoxConfig(enabled=True)
    assert agent_box.wanted(on, {}) and not agent_box.wanted(CFG, {})
    assert not agent_box.wanted(on, {agent_box.ENV_VAR: "0"}) and agent_box.wanted(CFG, {agent_box.ENV_VAR: "1"})
    assert not agent_box.load_config().enabled  # off in the checked-in config until a person turns it on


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
    monkeypatch.setattr(agent_box, "pr_for", lambda slug, branch: f"https://github.com/{slug}/pull/1")
    discarded = []
    monkeypatch.setattr(agent_box, "discard", lambda b: discarded.append(b))
    import auditor.agent_pack as ap
    monkeypatch.setattr(ap, "load_pack", lambda _o, _pid: {"status": "resolved"})
    pick = pack_loop.Pick(id="pack-r-x", repo="r", severity="MEDIUM", score=1, status="open", checkout="/x/r",
                          title="Off-by-one in the page count")
    o = pack_loop.work_one(pick, api=FakeApi(), output_dir=tmp_path, binary="claude", budget_usd=1, stale_days=7)
    assert seen["box"] is box and seen["cwd"] == box.work and "agent box" in seen["prompt"]
    assert (o.box, o.worktree, o.pr_url) == ("n", "", "https://github.com/o/r/pull/1")
    assert discarded == [box]


def test_a_boxed_session_refuses_plan_billing_and_starts_nothing(tmp_path, monkeypatch):
    box = agent_box.Box(name="n", dir=tmp_path, branch="b", slug="o/r")
    monkeypatch.setattr(pack_loop.agent_tokens, "session_token", lambda _agent: "aat_x")

    def started(*_a, **_k):
        raise AssertionError("a plan session started in the box")

    monkeypatch.setattr(pack_loop, "_run_group", started)
    res = pack_loop.run_session("claude", "p", tmp_path, budget_usd=1, billing="plan", box=box)
    assert res["is_error"] and "plan billing" in res["result"]
