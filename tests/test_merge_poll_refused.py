"""``merge-poll`` says so, and exits 1, when the API's address keeps the token back from every merge it found
(``auditor/http_credential.py``: plain http to another host), as an address kept from v0.3.0's ``.env.example`` does.
systemd then marks the job failed and the watchdog's jobs check reports it."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli
from auditor import http_credential, http_open, merge_poll

HOST = "192.0.2.10:8765"


@pytest.fixture
def poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Runs the timer's command: ``run()`` answers (exit code, JSON printed, stderr). Every request sent is in
    ``sent``; ``tips`` holds each repo's tip on GitHub."""
    for var in ("AI_AUDIT_API_TOKEN", "AI_AUDIT_AGENT_TOKEN", "ARGUS_PLAIN_HTTP_KEY_HOSTS", "AI_AUDIT_AUTH_TOKEN",
                "AI_AUDIT_AUTH_CODE_INPUT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("ARGUS_ENV_FILE", "off")
    monkeypatch.setenv("AI_AUDIT_JOB_TOKEN", "job-token-value")
    monkeypatch.setenv("AI_AUDIT_PUBLIC_BASE_URL", f"http://{HOST}")
    monkeypatch.setenv("AI_AUDIT_MERGE_POLL_ENABLED", "1")
    mirrors = tmp_path / "mirrors.yaml"
    mirrors.write_text("mirrors:\n" + "".join(
        f"  - {{name: argus-{n}, url: 'https://github.com/o/argus-{n}.git', path: /tmp/unused}}\n" for n in "ab"),
        encoding="utf-8")
    state = tmp_path / "state.json"
    tips = {"o/argus-a": "a1", "o/argus-b": "b1"}
    monkeypatch.setattr(merge_poll.time, "sleep", lambda _s: None)
    monkeypatch.setattr(merge_poll, "fetch_branch_tip", lambda slug, br, **_k: tips[slug])
    real = merge_poll.poll_dev_tips
    real(mirrors_path=mirrors, state_path=state, baseline_only=True)
    monkeypatch.setattr(merge_poll, "poll_dev_tips", lambda **k: real(mirrors_path=mirrors, state_path=state, **k))
    monkeypatch.setattr(cli, "load_ecosystem_config",
                        lambda: SimpleNamespace(auth_mode=False, auth_code_env="X", repos=[], output_dir=str(tmp_path)))
    monkeypatch.setattr(cli, "require_auth", lambda *a, **k: None)
    monkeypatch.setattr(cli, "_enforce_cli_role", lambda *a, **k: None)
    sent: list = []

    def urlopen(req, *, timeout):
        sent.append(json.loads(req.data)["repo"])
        return io.BytesIO(b'{"accepted": true}')

    monkeypatch.setattr(http_open, "urlopen", urlopen)
    monkeypatch.setattr(sys, "argv", ["ai-audit", "merge-poll", "--schedule", "--no-pr-intel"])

    def run(captured) -> tuple[object, dict, str]:
        code: object = 0
        try:
            cli.main()
        except SystemExit as exc:
            code = exc.code
        out = captured.readouterr()
        return code, json.loads(out.out), out.err

    return SimpleNamespace(run=run, sent=sent, tips=tips, state=state)


def test_a_poll_that_could_queue_nothing_exits_1_naming_both_ways_out(poll, capsys) -> None:
    poll.tips.update({"o/argus-a": "a2", "o/argus-b": "b2"})
    code, out, _ = poll.run(capsys)
    assert isinstance(code, str)  # SystemExit with a message: printed to stderr, exit status 1
    assert "argus-a" in code and "argus-b" in code and "https" in code and HOST in code
    assert "ARGUS_PLAIN_HTTP_KEY_HOSTS" in code and "job-token-value" not in code
    assert poll.sent == [] and sorted(r["repo"] for r in out["refused"]) == ["argus-a", "argus-b"]
    # the old tips are kept: the next poll after the fix queues both
    assert {e["sha"] for e in json.loads(poll.state.read_text())["repos"].values()} == {"a1", "b1"}


def test_a_retry_that_is_refused_exits_1_too(poll, capsys) -> None:
    state = json.loads(poll.state.read_text())
    state["pending"] = {"argus-a": {"before": "a0", "after": "a1", "attempts": 1}}
    poll.state.write_text(json.dumps(state))
    code, out, _ = poll.run(capsys)
    assert isinstance(code, str) and "argus-a" in code
    assert [r["repo"] for r in out["refused"]] == ["argus-a"] and out["retried"] == []


def test_a_partial_refusal_is_a_warning(poll, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    poll.tips.update({"o/argus-a": "a2", "o/argus-b": "b2"})
    real = cli._post_merge_refresh

    def one_listed(base, payload, **kw):
        return {"accepted": True} if payload["repo"] == "argus-a" else real(base, payload, **kw)

    monkeypatch.setattr(cli, "_post_merge_refresh", one_listed)
    code, out, err = poll.run(capsys)
    assert code == 0 and [r["repo"] for r in out["refused"]] == ["argus-b"] and len(out["queued"]) == 1
    assert "1 merge refresh(es) not sent (argus-b)" in err and "ARGUS_PLAIN_HTTP_KEY_HOSTS" in err


def test_a_quiet_poll_and_a_listed_host_exit_0(poll, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    assert poll.run(capsys)[0] == 0  # nothing merged: nothing was refused
    monkeypatch.setenv(http_credential.PLAIN_HTTP_KEY_HOSTS_VAR, HOST)
    poll.tips["o/argus-a"] = "a2"
    code, out, _ = poll.run(capsys)
    assert code == 0 and poll.sent == ["argus-a"] and out["refused"] == []


def test_another_dispatch_failure_is_not_a_refusal(poll, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    """An API that is down for an hour is retried by the next poll, as before."""
    monkeypatch.setenv(http_credential.PLAIN_HTTP_KEY_HOSTS_VAR, HOST)
    poll.tips["o/argus-a"] = "a2"

    def down(req, *, timeout):
        raise OSError("connection reset")

    monkeypatch.setattr(http_open, "urlopen", down)
    code, out, _ = poll.run(capsys)
    assert code == 0 and out["errors"] and out["refused"] == []
