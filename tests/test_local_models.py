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

pytestmark = pytest.mark.usefixtures("crew_since_2026_12_19")

MODEL = "ollama/qwen3.6:35b-a3b"
URL = "http://10.0.0.5:11434"
PR = "https://github.com/o/r/pull/9"
RED = {"state": "OPEN", "headRefName": "fix/p1", "headRefOid": "a" * 40,
       "statusCheckRollup": [{"name": "ci", "status": "COMPLETED", "conclusion": "FAILURE"}]}
checkout = test_openrouter_packs.checkout  # the fixture
TOOLS = [{"type": "function", "function": {"name": "look", "description": "", "parameters": {"type": "object"}}}]


CUT = "cut off while thinking"  # a turn that hit the output cap with nothing but thinking


class Ollama:
    """Answers each turn with the next of *turns*: tool calls ({name: arguments}), text, a status or an exception."""

    def __init__(self, *turns: Any, prompt: int = 900):
        self.turns, self.prompt, self.sent = list(turns), prompt, []

    def __call__(self, url, *, json, headers, timeout, allow_redirects, proxies):
        assert allow_redirects is False
        assert proxies == local_models.NO_PROXY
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
            cut = turn is CUT
            if cut:
                said["content"] = ""
            resp.json = lambda **_: {"model": "qwen3.6:35b-a3b", "message": said, "done_reason": "length" if cut else "stop",
                                     "prompt_eval_count": self.prompt, "eval_count": 8000 if cut else 40}
        return resp


@pytest.fixture(autouse=True)
def configured(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv(local_models.URL_VAR, URL)
    monkeypatch.delenv("ARGUS_OLLAMA_URL", raising=False)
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


def _thinks(server: Ollama) -> list[bool]:
    return ["think" not in s["body"] for s in server.sent]


def test_a_reply_cut_off_while_thinking_is_asked_again_without_thinking():
    server = Ollama(CUT, {"look": {"at": "m.py"}}, {"done": {}})
    chat = _chat(server)
    assert _run(chat).outcome == "done"
    first, again, after = (s["body"] for s in server.sent)
    assert again == {**first, "think": False}  # the same turn: no nudge, nothing of the lost reply
    assert "think" not in after  # one runaway doesn't stop the session's thinking
    assert (chat.turns, chat.tokens_out) == (2, 8080)  # one turn, both replies counted
    assert [r.get("runaway") for r in chat.trace if "out" in r] == [1, None, None]


def test_after_a_second_runaway_the_session_stops_thinking():
    server = Ollama(CUT, {"look": {"at": "a"}}, CUT, {"look": {"at": "b"}}, {"look": {"at": "c"}}, {"done": {}})
    assert _run(_chat(server)).outcome == "done"
    assert _thinks(server) == [True, False, True, False, False, False]


def test_a_model_cut_off_without_thinking_still_ends_silent():
    server = Ollama(*[CUT] * 9)
    assert _run(_chat(server)).outcome == "silent"
    # two turns sent twice, then one without thinking: no turn is sent a third time
    assert _thinks(server) == [True, False, True, False, False]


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


def test_a_refused_gpu_lease_ends_the_session_without_naming_the_node(monkeypatch):
    @contextlib.contextmanager
    def lease(*_a, **_k):
        raise gpu_lease.GpuLeaseUnavailable("unusable node URL 'http://10.0.0.9:11434/x'")
        yield

    monkeypatch.setattr(gpu_lease, "ollama_lease", lease)
    end = _run(_chat(Ollama()))
    assert end.outcome == "error" and "GPU lease" in end.detail and "10.0.0.9" not in end.detail


def test_a_token_that_would_cross_plain_http_runs_nothing_and_does_not_name_the_host(monkeypatch):
    monkeypatch.delenv("ARGUS_PLAIN_HTTP_KEY_HOSTS", raising=False)
    monkeypatch.setenv(local_models.TOKEN_VAR, "tok-1")
    why, server = local_models.unavailable(), Ollama({"done": {}})
    end = _run(_chat(server))
    assert local_models.TOKEN_VAR in why and why in end.detail and not server.sent
    assert "10.0.0.5" not in end.detail and "tok-1" not in end.detail


def test_a_claude_session_never_gets_the_local_models_token(monkeypatch, tmp_path):
    env = pack_loop.session_env({local_models.TOKEN_VAR: "tok-1", "PATH": "/bin"})
    assert local_models.TOKEN_VAR not in env and env["PATH"] == "/bin"
    monkeypatch.setattr(pack_loop.agent_tokens, "session_token", lambda _a: "t")
    monkeypatch.setattr(pack_loop.agent_tokens, "session_store_path", lambda: tmp_path / "store.yaml")
    _, path = pack_loop.session_settings("claude-code:claude-opus-5.6")
    assert json.loads(path.read_text())["env"][local_models.TOKEN_VAR] == ""


def _retries(monkeypatch) -> None:
    """The real retry rule, without its waits."""
    from auditor import retry

    monkeypatch.setattr(retry.time, "sleep", lambda _s: None)
    monkeypatch.setattr(fix_loop, "with_retries", retry.with_retries)


def test_a_turn_that_timed_out_is_not_sent_again(monkeypatch):
    """Three of them at the end of a session would outlast its PR's lease (pr_lease.LEASE_S)."""
    from auditor import pr_lease

    _retries(monkeypatch)
    server = Ollama(requests.Timeout(), {"done": {}})
    assert _run(_chat(server)).outcome == "error" and len(server.sent) == 1
    assert fix_loop.MAX_SESSION_S + local_models.TIMEOUT_S < pr_lease.LEASE_S
    server = Ollama(requests.ConnectionError(), {"done": {}})
    assert _run(_chat(server)).outcome == "done" and len(server.sent) == 2


def test_only_a_session_that_tried_nothing_gives_its_attempt_back(monkeypatch):
    _retries(monkeypatch)

    def untried(chat: fix_loop.Chat) -> bool:
        assert _run(chat).outcome == "error"
        return pack_loop.CiResult(url=PR, pack_id="p1", repo="r", state="red", refused=chat.refused,
                                  cost_usd=chat.spent).untried

    with local_models.session(MODEL):
        assert untried(_chat(Ollama()))  # another session has the model
    off = [requests.ConnectionError()] * 3
    assert untried(_chat(Ollama(*off)))
    assert not untried(_chat(Ollama({"look": {"at": "m.py"}}, *off)))  # it had begun
    assert not untried(_chat(Ollama(requests.Timeout())))


def test_a_local_server_that_is_down_is_not_reported_as_anthropic(tmp_path):
    from auditor import watchdog

    (tmp_path / "pack_loop").mkdir()
    log = tmp_path / "pack_loop" / "ci-2026-12-20.jsonl"
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)

    def add(hour: int, **kw: Any) -> list[watchdog.Check]:
        with log.open("a") as fh:
            fh.write(json.dumps({"started_at": f"2026-12-20T{hour:02}:00:00+00:00", "repo": "r", "model": MODEL,
                                 "cost_usd": 0.0, "url": PR, **kw}) + "\n")
        return [c for c in watchdog.check_refusals(output_dir=tmp_path, now=now) if c.status == "fail"]

    down = {"outage": "no_answer", "error": "session ended on error: ConnectionError"}
    assert add(1, refused=True, **down) == []
    [got] = add(2, ended_night="provider_failing", **down)
    assert got.name == "refusals:local" and "Anthropic" not in got.detail and "Ollama" in got.next_step
    assert add(3, tokens={"in": 900, "out": 40}) == []  # it answered, for nothing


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
    monkeypatch.setattr(pack_loop, "pr_for", lambda _wt, branch, **_k: prs.get(branch, ""))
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
        monkeypatch.delenv(local_models.URL_VAR, raising=False)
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
    monkeypatch.delenv(local_models.URL_VAR, raising=False)
    with pytest.raises(SystemExit, match=local_models.URL_VAR):
        cli._assigned(args, {})


def test_the_suites_ollama_is_used_when_the_fix_loop_has_none_and_is_vetted_the_same(monkeypatch):
    monkeypatch.delenv(local_models.URL_VAR, raising=False)
    monkeypatch.setenv("ARGUS_OLLAMA_URL", "http://10.0.0.7:11434")
    server = Ollama({"done": {}})
    assert _run(_chat(server)).outcome == "done" and server.sent[0]["url"] == "http://10.0.0.7:11434/api/chat"
    for bad in ("http://8.8.8.8:11434", "http://u:pw@10.0.0.7:11434", "10.0.0.7:11434"):
        monkeypatch.setenv("ARGUS_OLLAMA_URL", bad)
        assert (why := local_models.unavailable()) and "10.0.0.7" not in why and "8.8.8.8" not in why
        assert _run(_chat(server)).outcome == "error"


def test_a_turn_does_not_go_through_the_environments_proxy(monkeypatch):
    for name in ("http_proxy", "all_proxy", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128")
    used = []

    def send(_self, request, **kw):
        used.append(dict(kw["proxies"]))
        raise requests.ConnectionError

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    with pytest.raises(requests.ConnectionError):
        local_models.Server(URL).chat(MODEL, [], [], prompt_tokens=1, max_tokens=10)
    assert len(used) == 1 and not any(used[0].values())


def test_parallel_tool_calls_without_ids_keep_each_result_matched_to_its_call():
    server = Ollama({"done": {}})
    messages = [
        {"role": "user", "content": "check both"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "look", "arguments": {"at": "a.py"}}},
            {"id": "", "function": {"name": "grep", "arguments": {"pattern": "x"}}},
            {"id": "c3", "function": {"name": "edit", "arguments": {"path": "b.py"}}},
        ]},
        {"role": "tool", "content": "contents of a.py"},
        {"role": "tool", "tool_call_id": "c3", "content": "edited b.py"},
        {"role": "tool", "tool_call_id": "", "content": "grep hits"},
        {"role": "tool", "content": "stray"},
    ]
    local_models.Server(URL).chat(MODEL, messages, TOOLS, prompt_tokens=100, max_tokens=100, post=server)
    sent_tools = [m for m in server.sent[0]["body"]["messages"] if m["role"] == "tool"]
    assert [(m["tool_name"], m["content"]) for m in sent_tools] == [
        ("look", "contents of a.py"),
        ("edit", "edited b.py"),
        ("grep", "grep hits"),
        ("", "stray"),
    ]

