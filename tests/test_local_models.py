"""A fix-loop session on a model we host (auditor/local_models.py, #2551), against a scripted Ollama server."""
from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import requests

from auditor import (
    fix_loop,
    gpu_lease,
    local_models,
    pack_loop,
    pr_scanner,
    providers,
    trailers,
)
from auditor.spend_ledger import get_ledger
from tests import test_openrouter_packs
from tests.test_fix_loop import RESOLVED, _git
from tests.test_fix_loop import Api as AuditApi
from tests.test_pack_loop import _e, _index
from tests.test_pack_loop_hand_over import PLAIN, Night

MODEL = "ollama/qwen3.6:35b-a3b"
URL = "http://10.0.0.5:11434"
PR = "https://github.com/o/r/pull/9"
RED = {"state": "OPEN", "headRefName": "fix/p1", "headRefOid": "a" * 40,
       "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]}
checkout = test_openrouter_packs.checkout  # the fixture
TOOLS = [{"type": "function", "function": {"name": "look", "description": "", "parameters": {"type": "object"}}}]


class Ollama:
    """Answers each turn with the next of *turns*: tool calls ({name: arguments}), text, a status or an exception."""

    def __init__(self, *turns: Any, prompt: int = 900):
        self.turns, self.prompt, self.sent = list(turns), prompt, []

    def __call__(self, url, *, json, headers, timeout, allow_redirects):
        assert allow_redirects is False
        self.sent.append({"url": url, "body": json, "headers": headers, "timeout": timeout})
        turn = self.turns.pop(0) if self.turns else "nothing more"
        if isinstance(turn, Exception):
            raise turn
        resp = requests.Response()
        resp.status_code, text = turn if isinstance(turn, tuple) else (200, "")
        resp._content = text.encode()
        if resp.status_code == 200:
            said = {"role": "assistant", "content": turn if isinstance(turn, str) else "", "thinking": "hmm " * 50}
            if isinstance(turn, dict):
                said["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in turn.items()]
            resp.json = lambda **_: {"model": "qwen3.6:35b-a3b", "message": said, "done_reason": "stop",
                                     "prompt_eval_count": self.prompt, "eval_count": 40}
        return resp


@pytest.fixture(autouse=True)
def configured(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(local_models.URL_VAR, URL)
    monkeypatch.delenv(local_models.TOKEN_VAR, raising=False)
    monkeypatch.delenv(local_models.CONTEXT_VAR, raising=False)
    monkeypatch.setattr(local_models, "LOCK_PATH", tmp_path / "lock")
    monkeypatch.setattr(fix_loop, "with_retries", lambda fn, **_: fn())


def _chat(post: Ollama, **kw: Any) -> fix_loop.Chat:
    return fix_loop.Chat(model=MODEL, agent="fix-loop:qwen3.6-35b-a3b", session="s", budget_usd=0.0, lane="pack_loop",
                         note="t", post=post, messages=[{"role": "user", "content": "fix it"}], **kw)


def _run(chat: fix_loop.Chat, **handlers: Any) -> fix_loop.End:
    return fix_loop.converse(chat, TOOLS, {"look": lambda a: f"saw {a['at']}", "done": lambda a: fix_loop.End("done"),
                                           **handlers})


def test_a_local_model_runs_in_the_fix_loop_and_is_not_an_outside_model():
    for m in (MODEL, "ollama_chat/qwen3:8b"):
        assert trailers.harness_for(m) == trailers.harness_for("xai/grok-4.7") == providers.OUTSIDE_TOOL
        assert not providers.is_outside(m)
    assert trailers.session_agent(MODEL) == "fix-loop:qwen3.6-35b-a3b"
    assert trailers.harness_for("claude-opus-5-6") == trailers.CLAUDE_CODE_TOOL


def test_a_session_talks_to_ollama_with_its_context_set_and_costs_nothing(monkeypatch):
    monkeypatch.setenv(local_models.CONTEXT_VAR, "16384")
    server = Ollama({"look": {"at": "m.py"}}, {"done": {}})
    chat = _chat(server)
    assert _run(chat).outcome == "done"
    first, second = (s["body"] for s in server.sent)
    assert {s["url"] for s in server.sent} == {f"{URL}/api/chat"}
    assert "Authorization" not in server.sent[0]["headers"]
    assert first["model"] == "qwen3.6:35b-a3b" and first["options"]["num_ctx"] == 16384
    assert (first["truncate"], first["shift"], first["stream"]) == (False, False, False)
    call, answer = second["messages"][-2:]
    assert call["tool_calls"] == [{"function": {"name": "look", "arguments": {"at": "m.py"}}}]
    assert (answer["role"], answer["tool_name"]) == ("tool", "look") and answer["content"].startswith("saw m.py")
    assert "hmm" not in json.dumps(second)  # its thinking isn't sent back
    assert (chat.spent, chat.tokens_in, chat.tokens_out) == (0.0, 1800, 80)
    assert get_ledger().spent("pack_loop") == 0


def test_a_spent_month_does_not_stop_a_free_model(monkeypatch):
    monkeypatch.setattr(type(get_ledger()), "remaining", lambda *_a, **_k: 0.0)
    assert _run(_chat(Ollama({"done": {}}))).outcome == "done"


def test_the_token_goes_to_a_gateway(monkeypatch):
    monkeypatch.setenv(local_models.URL_VAR, "https://10.0.0.5")
    monkeypatch.setenv(local_models.TOKEN_VAR, "tok-1")
    server = Ollama({"done": {}})
    _run(_chat(server))
    assert server.sent[0]["headers"]["Authorization"] == "Bearer tok-1"


def test_a_conversation_past_the_context_is_not_sent():
    server = Ollama({"look": {"at": "m.py"}}, {"done": {}}, prompt=31_800)
    end = _run(_chat(server))
    assert end.outcome == "context" and len(server.sent) == 1


def test_the_reply_is_kept_inside_the_context():
    server = Ollama({"look": {"at": "m.py"}}, {"done": {}}, prompt=28_000)
    assert _run(_chat(server)).outcome == "done"
    body = server.sent[1]["body"]
    assert local_models.MIN_REPLY_TOKENS <= body["options"]["num_predict"] <= local_models.DEFAULT_CONTEXT - 28_000


def test_the_servers_own_refusal_of_a_long_conversation_ends_the_session():
    server = Ollama((400, '{"error":"request (48019 tokens) exceeds the available context size (32768 tokens)"}'))
    assert _run(_chat(server)).outcome == "context"


@pytest.mark.parametrize("answer", [requests.ConnectionError(f"to {URL}"), requests.Timeout(f"to {URL}"),
                                    (500, URL), (302, URL)])
def test_a_server_that_fails_or_redirects_ends_the_session_without_naming_it(answer):
    end = _run(_chat(Ollama(answer)))
    assert end.outcome == "error" and "local model server" in end.detail and "10.0.0.5" not in end.detail


@pytest.mark.parametrize("url", ["", "http://8.8.8.8:11434", "https://ollama.com", "http://10.0.0.5:11434/v1",
                                 "http://[2001:4860:4860::8888]:11434", "ftp://10.0.0.5", "http://mixed.example"])
def test_no_address_or_one_off_the_network_runs_nothing(monkeypatch, url):
    def resolve(host, *_a, **_k):
        ips = {"ollama.com": ["34.36.133.15"], "mixed.example": ["10.0.0.5", "34.36.133.15"]}.get(host, [host])
        return [(socket.AF_INET, 1, 6, "", (ip, 0)) for ip in ips]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setenv(local_models.URL_VAR, url)
    server = Ollama({"done": {}})
    assert _run(_chat(server)).outcome == "error" and not server.sent
    assert local_models.unavailable()
    assert pack_loop.unfunded(MODEL, "pack_loop") == local_models.unavailable()


def test_a_name_on_the_private_network_is_taken_and_one_that_does_not_resolve_is_not(monkeypatch):
    monkeypatch.setenv(local_models.URL_VAR, "http://gpu-box:11434")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [(socket.AF_INET, 1, 6, "", ("192.168.0.9", 0))])
    assert local_models.unavailable() == ""

    def gone(*_a, **_k):
        raise socket.gaierror

    monkeypatch.setattr(socket, "getaddrinfo", gone)
    assert "private network" in local_models.unavailable()


@pytest.mark.parametrize("size", ["lots", "0", "4096"])
def test_a_context_size_that_makes_no_sense_is_refused(monkeypatch, size):
    monkeypatch.setenv(local_models.CONTEXT_VAR, size)
    assert local_models.CONTEXT_VAR in local_models.unavailable()


def test_a_second_session_on_this_host_is_refused():
    server = Ollama({"done": {}})
    with local_models.session(MODEL):
        end = _run(_chat(server))
    assert end.outcome == "error" and "another session" in end.detail and not server.sent
    assert _run(_chat(server)).outcome == "done"  # and freed


@pytest.mark.parametrize(("node", "outcome"), [("http://10.0.0.9:11434", "done"), ("http://8.8.8.8:11434", "error")])
def test_the_gpu_lease_covers_the_session_and_its_node_is_checked_too(monkeypatch, node, outcome):
    asked, held = [], []

    @contextlib.contextmanager
    def lease(model, *, kind, caller, endpoint):
        asked.append((model, kind, endpoint))
        held.append(True)
        yield gpu_lease.LeaseGrant(state="granted", endpoint=node)
        held.pop()

    monkeypatch.setattr(gpu_lease, "ollama_lease", lease)
    server = Ollama({"done": {}})
    end = _run(_chat(server), done=lambda _a: fix_loop.End("done", str(held)))
    assert end.outcome == outcome and asked == [("qwen3.6:35b-a3b", gpu_lease.KIND_FIX, URL)]
    assert [s["url"] for s in server.sent] == ([f"{node}/api/chat"] if outcome == "done" else [])
    if outcome == "done":
        assert end.detail == "[True]" and not held


def test_a_refused_gpu_lease_ends_the_session(monkeypatch):
    @contextlib.contextmanager
    def lease(*_a, **_k):
        raise gpu_lease.GpuLeaseUnavailable("no room")
        yield

    monkeypatch.setattr(gpu_lease, "ollama_lease", lease)
    assert _run(_chat(Ollama())).detail == "GpuLeaseUnavailable: no room"


def test_a_pack_named_for_a_local_model_goes_from_the_brief_to_its_pr(tmp_path, checkout, monkeypatch):
    out, prs = tmp_path / "out", {}

    class Hand:
        base = "http://audit.invalid"

        def handoff(self, _repo, pid):
            return {"ids": [pid], "prompt": ""}

    def worktree(_repo, pid):
        _git(checkout, "checkout", "-q", "-b", f"fix/{pid}", "origin/dev")
        return checkout, f"fix/{pid}"

    real = fix_loop.run_pack
    monkeypatch.setattr(fix_loop, "run_pack", lambda **kw: real(
        **kw, pr=lambda _wt, branch, *_a, **_k: prs.setdefault(branch, "https://github.com/o/r/pull/1")))
    monkeypatch.setattr(fix_loop, "AgentApi", lambda *_a: AuditApi(RESOLVED))
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": checkout})
    monkeypatch.setattr(pack_loop, "make_worktree", worktree)
    monkeypatch.setattr(pack_loop, "pr_for", lambda _wt, branch: prs.get(branch, ""))
    monkeypatch.setattr(pack_loop, "run_session", lambda *_a, **_k: pytest.fail("Claude Code ran a local model"))
    server = Ollama({"replace_in_file": {"path": "pkg/m.py", "old": "n // size", "new": "-(-n // size)"}},
                    {"validate": {"summary": "Round up.", "pack_tests": ["tests/test_m.py::t"]}})
    monkeypatch.setattr(requests, "post", server)
    _index(out, [_e("p1", severity="LOW", title=PLAIN, file_path="pkg/m.py")])
    rep = pack_loop.run(out, api=Hand(), binary="claude", limit=1, budget_usd=0, per_pack_usd=1, model=MODEL,
                        ids=["p1"], holds=lambda *_a: "", sync=lambda _r: "", recover_map={}, ci=lambda *_a, **_k: [])
    [o] = rep.outcomes
    assert (o.agent, o.pr_url, o.cost_usd) == ("fix-loop:qwen3.6-35b-a3b", "https://github.com/o/r/pull/1", 0.0), o.error
    assert o.tokens["in"] == 1800 and {s["url"] for s in server.sent} == {f"{URL}/api/chat"}
    assert trailers.agents(_git(checkout, "log", "-1", "--format=%B", "origin/fix/p1")) == [o.agent]


def test_local_sessions_run_one_at_a_time_beside_the_others(tmp_path, monkeypatch, set_limits):
    night = Night(tmp_path, monkeypatch)
    running, most, lock = [], [], threading.Lock()

    def session(*, pack_id, **_k):
        with lock:
            running.append(pack_id)
            most.append(len(running))
        time.sleep(0.05)
        with lock:
            running.remove(pack_id)
        return {"total_cost_usd": 0, "num_turns": 2, "result": "RESULT: blocked"}

    monkeypatch.setattr(fix_loop, "run_pack", session)
    packs = [_e(f"p{i}", severity="LOW", title=PLAIN, file_path=f"f{i}.py") for i in range(3)]
    rep = night.run(packs, assign={f"p{i}": MODEL for i in range(3)}, parallel=3, per_provider=3)
    assert len(rep.outcomes) == 3 and max(most) == 1


def test_no_share_deals_to_a_local_model():
    pick = pack_loop.Pick(id="p", repo="r", severity="LOW", score=1.0, title=PLAIN, status="open", checkout="/x")
    assert pack_loop.arm_hold_code(MODEL, pick)[0] == "budget"


@pytest.mark.parametrize("on", [True, False])
def test_its_red_pr_gets_a_session_with_no_budget_left_anywhere_but_not_with_no_address(tmp_path, monkeypatch, on):
    if not on:
        monkeypatch.delenv(local_models.URL_VAR)
    out, sent = tmp_path / "out", []
    (out / "pack_loop").mkdir(parents=True)
    (out / "pack_loop" / "prs.json").write_text(json.dumps({
        PR: {"pack_id": "p1", "repo": "r", "checkout": str(tmp_path), "branch": "fix/p1", "model": MODEL,
             "fixes": 0, "state": "", "needs_human": False}}))
    monkeypatch.setattr(pack_loop, "checkouts", lambda: {"r": tmp_path})
    rep = pr_scanner.scan(out, pr_scanner.Bot("red_ci_bot", "red"), binary="claude", day_usd=10, per_session_usd=3,
                          view=lambda _u: RED, now=datetime(2026, 12, 20, 12, tzinfo=UTC), dry_run=True)
    assert (local_models.URL_VAR in rep.left.get(PR, "")) is not on

    def fixer(r, _p, _v, *, model, budget_usd, **_k):
        sent.append((model, budget_usd))
        return r

    [r] = pack_loop.ci_pass(out, binary="claude", per_pack_usd=1, view=lambda _u: RED, fixer=fixer,
                            budget_left=lambda *_a: 0.0, sync=lambda _r: "")
    assert sent == ([(MODEL, 1)] if on else [])
    assert on or local_models.URL_VAR in r.error


def test_the_cli_says_when_no_local_model_can_run(monkeypatch):
    import argparse

    import cli

    args = argparse.Namespace(assign=[("p", MODEL)], model=None, ids=None, nightly=False, ci_only=False, claude_only=False)
    assert cli._assigned(args, {}) == {"p": MODEL}
    monkeypatch.delenv(local_models.URL_VAR)
    with pytest.raises(SystemExit, match=local_models.URL_VAR):
        cli._assigned(args, {})
