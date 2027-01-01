"""``ai-audit agent-user check`` (#1143): each way an agent's account can still reach the owner's is a failure."""
from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from auditor import agent_user

SLUG = "o/r"


@pytest.fixture
def host(tmp_path, monkeypatch):
    """An agent user that is cut off, and what each test opens. Files are closed by not being there: the tests may run
    as root, whom no mode keeps out."""
    owner = SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_dir=str(tmp_path / "closed"))
    names = {1001: "agent", 989: "docker", 27: "sudo", 100: "users", 1000: "owner"}
    monkeypatch.setattr(agent_user.pwd, "getpwnam", lambda n: {"owner": owner}[n])
    monkeypatch.setattr(agent_user.grp, "getgrgid", lambda g: SimpleNamespace(gr_name=names[g]))
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    return SimpleNamespace(tmp=tmp_path, owner=owner, home=tmp_path / "home", env={}, gids=[1001, 100], uid=1001,
                           sudo=1, may={"admin": False, "maintain": False, "push": True}, gh=0)


def _check(h):
    def run(cmd, **kw):
        assert kw["timeout"]
        if cmd[0] == "sudo":
            if isinstance(h.sudo, Exception):
                raise h.sudo
            return subprocess.CompletedProcess(cmd, h.sudo, "", "")
        if isinstance(h.gh, Exception):
            raise h.gh
        return subprocess.CompletedProcess(cmd, h.gh, json.dumps(h.may), "")

    got = agent_user.check("owner", [SLUG], environ=h.env, home=h.home, run=run, uid=h.uid, gids=h.gids,
                           socket=h.tmp / "docker.sock", suite_file=h.tmp / "suite.env")
    return got, [r.name for r in got if not r.ok]


def test_an_account_that_is_cut_off_passes(host):
    got, failed = _check(host)
    assert failed == [] and len(got) == 8 and "cut off" in agent_user.render(got)


@pytest.mark.parametrize("gid", [989, 27, 1000, 4242])
def test_a_group_that_amounts_to_root_or_is_the_owners_or_unknown_fails(host, gid):
    host.gids.append(gid)
    assert _check(host)[1] == ["groups"]


def test_passwordless_sudo_fails_and_no_sudo_at_all_passes(host):
    host.sudo = 0
    assert _check(host)[1] == ["sudo"]
    host.sudo = FileNotFoundError()
    assert _check(host)[1] == []
    host.sudo = subprocess.TimeoutExpired("sudo", 1)
    assert _check(host)[1] == ["sudo"]


def test_a_reachable_docker_daemon_fails(host):
    host.env["DOCKER_HOST"] = "tcp://x"
    assert _check(host)[1] == ["docker"]
    del host.env["DOCKER_HOST"]
    (host.tmp / "docker.sock").touch()
    assert _check(host)[1] == ["docker"]


def test_an_open_owner_home_or_suite_file_fails(host, monkeypatch):
    home = host.tmp / "closed"
    home.mkdir()
    (host.tmp / "suite.env").touch()
    assert _check(host)[1] == ["owner's home", "host suite file"]
    # entered but not listed: a file in it can still be read by name
    monkeypatch.setattr(agent_user.os, "access", lambda p, mode: str(p) == str(home) and mode == os.X_OK)
    assert _check(host)[1] == ["owner's home"]


@pytest.mark.parametrize("var", agent_user.LENT_VARS)
def test_a_credential_the_editor_lends_fails(host, var):
    host.env[var] = "/x"
    assert _check(host)[1] == ["lent credentials"]


@pytest.mark.parametrize("var", ["AI_AUDIT_API_TOKEN", "AI_AUDIT_JOB_TOKEN", "ANTHROPIC_API_KEY", "XAI_API_KEY", "DATABASE_URL"])
def test_a_secret_in_the_environment_or_claudes_settings_fails_and_is_never_shown(host, var):
    host.env[var] = "s3cret-value"
    got, failed = _check(host)
    assert failed == ["secrets"] and var in agent_user.render(got) and "s3cret-value" not in agent_user.render(got)
    host.env.clear()
    (host.home / ".claude" / "settings.json").write_text(json.dumps({"env": {var: "s3cret-value"}}))
    got, failed = _check(host)
    assert failed == ["secrets"] and "settings.json" in agent_user.render(got) and "s3cret-value" not in agent_user.render(got)


def test_its_own_work_token_is_no_secret_and_settings_that_cant_be_read_fail(host):
    host.env.update(AI_AUDIT_AGENT_TOKEN="aat_x", AUDIT_WORK_OPUS_5_6="aat_x")
    file = host.home / ".claude" / "settings.json"
    file.write_text(json.dumps({"env": {"AI_AUDIT_AGENT_TOKEN": "aat_x", "AI_AUDIT_API_TOKEN": ""}}))
    assert _check(host)[1] == []
    file.write_text("{")
    assert _check(host)[1] == ["secrets"]


@pytest.mark.parametrize("may, gh", [
    ({"admin": True, "push": True}, 0), ({"admin": False, "maintain": True, "push": True}, 0),
    ({"admin": False, "push": False}, 0), ({}, 0), (None, 0), ({"admin": False, "push": True}, 1),
    ({}, FileNotFoundError()), ({}, subprocess.TimeoutExpired("gh", 1))])
def test_a_github_login_that_administers_cant_push_or_cant_be_read_fails(host, may, gh):
    host.may, host.gh = may, gh
    assert _check(host)[1] == [f"github {SLUG}"]


@pytest.mark.parametrize("uid", [0, 1000])
def test_the_owner_and_root_are_refused_rather_than_answered(host, uid):
    host.uid = uid
    with pytest.raises(agent_user.NotTheAgentUser):
        _check(host)


def test_deployment_doc_states_merge_key_same_user_access_boundary() -> None:
    """pack-ai-code-auditor-2d417e18c1: the merge-app.pem setup instructions must state that any process
    running as the same Unix user can read a 0600 file under home and link the separate-user boundary."""
    from pathlib import Path

    doc = (Path(__file__).resolve().parents[1] / "docs" / "deployment.md").read_text(encoding="utf-8")
    step = doc.split("  2. Generate a private key", 1)[1].split("  3. Install the App", 1)[0]
    text = " ".join(step.split())
    assert "merge-app.pem" in text
    assert "Any process running as your Unix user can still read a `0600` file under your home" in text
    assert "(#a-separate-user-for-interactive-agents)" in text and "\n## A separate user for interactive agents\n" in doc


def test_a_probes_keyerror_is_never_reported_as_a_missing_user(host):
    """``cli._run_agent_user`` reads a KeyError from ``agent_user.check`` as "no user ... on this host", so only the
    account lookup may raise one: a probe's own missing key (a config key, a malformed repo record) must surface as
    its own fault, with its traceback, not as a missing account."""
    host.gh = KeyError("malformed repo record")  # what a repo probe gets from a record it can't parse
    try:
        _check(host)
    except KeyError:
        pytest.fail("a probe's KeyError is printed as 'no user ... on this host': the real fault and its traceback go")
    except RuntimeError as exc:
        assert isinstance(exc.__cause__, KeyError)  # the fault is kept, and the CLI's handler no longer sees it
    else:
        pytest.fail("the probe's fault was swallowed")
    # the lookup still says so, in the type the CLI's own handler catches
    with pytest.raises(KeyError):
        agent_user.check("nobody", [], environ={}, home=host.home, uid=host.uid)
