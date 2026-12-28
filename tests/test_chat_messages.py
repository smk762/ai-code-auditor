"""The hunter tool loop on an outside model (#1636): the loop is the one Claude runs, its turns translated."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from auditor.spend_ledger import get_ledger
from conductor import hunter_loop
from conductor.chat_messages import ChatMessages
from conductor.hunter_loop import LoopBudget, run_tool_loop
from tests.test_model_outage import DEAD, _http, _sdk
from tests.fake_sdk import FakeSDK
from tests.test_hunter_loop import CALC, _task, make_repo

ANSWER = json.dumps({"task_id": "demo-bughunt-001", "status": "COMPLETED", "summary": "one bug",
                     "findings": [{"title": "off by one", "severity": "LOW", "file": "calc.py", "line": 5}]})


class _Provider:
    """A chat endpoint that answers with *turns*, one per request."""

    def __init__(self, *turns: dict[str, Any]) -> None:
        self.turns, self.requests, self.urls = list(turns), [], []

    def __call__(self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> Any:
        self.urls.append(url)
        self.requests.append(json)
        body = self.turns.pop(0)
        return type("R", (), {"status_code": 200, "raise_for_status": lambda s: None, "json": lambda s: body})()


def _call(name: str, args: str, cid: str = "c1") -> dict[str, Any]:
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": args},
            "extra_content": {"google": {"thought_signature": "sig"}}}


def _turn(content: str | None = None, calls: list[dict[str, Any]] | None = None, finish: str = "stop") -> dict[str, Any]:
    msg = {"role": "assistant", "content": content, **({"tool_calls": calls} if calls else {})}
    return {"choices": [{"message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1300,
                      "prompt_tokens_details": {"cached_tokens": 400}}}


@pytest.fixture(autouse=True)
def _open(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    config = tmp_path_factory.mktemp("config") / "ecosystem.yaml"
    config.write_text("repos:\n  - {name: demo, path: /x, allow_outside_models: true}\n  - {name: shut, path: /y}\n",
                      encoding="utf-8")
    monkeypatch.setattr("auditor.config.config_path", lambda name, *a, **kw: config)
    monkeypatch.setenv("AI_AUDIT_XAI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_GEMINI_API_KEY", "k")
    monkeypatch.setenv("AI_AUDIT_FREE_TIER_PROVIDERS", "")


def _run(tmp_path: Path, provider: _Provider, model: str = "gemini-4-neon", **kw: Any) -> Any:
    return run_tool_loop(_task(make_repo(tmp_path, {"calc.py": CALC})), model=model, effort="medium",
                         client=ChatMessages(model, post=provider), budget=LoopBudget(), lane="hunter_weekly", **kw)


@pytest.mark.parametrize(("model", "host"), [("gemini-4-neon", "googleapis.com"), ("grok-4.7", "x.ai")])
def test_a_hunt_reads_a_file_and_reports_what_it_found(tmp_path: Path, model: str, host: str) -> None:
    call = _call("read_file", '{"path": "calc.py"}')
    p = _Provider(_turn(calls=[call], finish="tool_calls"), _turn(ANSWER))
    res = _run(tmp_path, p, model)
    assert res.status == "COMPLETED" and [f["title"] for f in res.findings] == ["off by one"]
    assert all(host in u for u in p.urls)
    first, second = p.requests
    assert first["reasoning_effort"] == "medium" and first["tool_choice"] == "auto"
    assert [t["function"]["name"] for t in first["tools"]] == ["read_file", "grep", "list_dir"]
    assert [m["role"] for m in second["messages"]] == ["system", "user", "assistant", "tool"]
    assert second["messages"][2]["tool_calls"] == [call]  # as sent, signature included
    assert second["messages"][3]["tool_call_id"] == "c1" and "return age >= 18" in second["messages"][3]["content"]
    assert (res.trace["model"], res.trace["effort"], res.trace["turns_used"]) == (model, "medium", 2)
    rows = get_ledger().rows_since(0)
    assert [(r[1], r[2], r[4], r[5]) for r in rows] == [("hunter_weekly", model, 600, 300)] * 2
    assert res.trace["cost_usd"] == pytest.approx(sum(r[7] for r in rows), abs=1e-5)


def test_tool_arguments_already_parsed_do_not_abort_the_turn(tmp_path: Path) -> None:
    """A chat backend may return function.arguments as a dict, or as a non-string that is not JSON text."""
    parsed = {"id": "c1", "type": "function",
              "function": {"name": "read_file", "arguments": {"path": "calc.py"}},
              "extra_content": {"google": {"thought_signature": "sig"}}}
    not_text = {"id": "c2", "type": "function", "function": {"name": "grep", "arguments": ["pattern", "adult"]}}
    p = _Provider(_turn(calls=[parsed], finish="tool_calls"), _turn(calls=[not_text], finish="tool_calls"),
                  _turn(ANSWER))
    res = _run(tmp_path, p, "grok-4.7")
    assert res.status == "COMPLETED" and [f["title"] for f in res.findings] == ["off by one"]
    ran, refused = res.trace["calls"]
    assert ran["tool"] == "read_file" and ran["args"] == {"path": "calc.py"} and not ran["error"]
    assert refused["tool"] == "grep" and refused["error"]  # refused, not a TypeError out of the turn
    assert p.requests[1]["messages"][2]["tool_calls"] == [parsed]  # as sent, dict arguments included
    assert "return age >= 18" in p.requests[1]["messages"][3]["content"]


@pytest.mark.parametrize("arguments", ["[1]", "\"text\"", "5", "null", "{not json"])
def test_json_tool_arguments_must_be_an_object(arguments: str) -> None:
    provider = _Provider(_turn(calls=[_call("read_file", arguments)], finish="tool_calls"))
    result = ChatMessages("grok-4.7", post=provider).create(
        model="grok-4.7", max_tokens=100, system="", messages=[], tools=[], tool_choice={"type": "auto"})
    assert result.content[-1]["type"] == "tool_use"
    assert result.content[-1]["input"] is None


@pytest.mark.parametrize("arguments", ["{truncated", "[1]", "null", "0"])
def test_malformed_or_non_object_arguments_never_run_an_optional_arg_tool(tmp_path: Path, arguments: str) -> None:
    """pack-ai-code-auditor-2cfa32f3df: list_dir has no required parameters, so turning failed parses into ``{}``
    silently ran list_dir on the repo root instead of refusing the malformed call."""
    p = _Provider(
        _turn(calls=[_call("list_dir", arguments, "c1")], finish="tool_calls"),
        _turn(ANSWER),
    )
    repo = make_repo(tmp_path, {"calc.py": CALC})
    res = run_tool_loop(_task(repo), model="grok-4.7", client=ChatMessages("grok-4.7", post=p), lane="hunter_weekly")
    assert res.trace["calls"][0]["tool"] == "list_dir"
    assert res.trace["calls"][0]["args"] is None
    assert "must be an object" in res.trace["calls"][0]["error"]
    tool_msg = next(m for m in p.requests[1]["messages"] if m["role"] == "tool")
    assert "must be an object" in tool_msg["content"]


@pytest.mark.parametrize(("output_config", "sent"), [
    (None, None),
    ({"format": {"type": "json_schema", "schema": {}}}, None),  # e.g. auditor/issues_audit.py's output_config
    ({"effort": "low", "format": {"type": "json_schema", "schema": {}}}, "low"),
])
def test_output_config_without_an_effort_does_not_abort_the_turn(
        output_config: dict[str, Any] | None, sent: str | None) -> None:
    """``create`` takes the whole output_config, so any caller that passes one for another purpose must not crash."""
    p = _Provider(_turn("ok"))
    result = ChatMessages("grok-4.7", post=p).create(
        model="grok-4.7", max_tokens=100, system="sys", messages=[{"role": "user", "content": "hi"}],
        tools=[], tool_choice={"type": "auto"}, output_config=output_config)
    assert result.content[0]["type"] == "chat_message" and p.requests[0].get("reasoning_effort") == sent


def test_a_bad_tool_call_is_answered_and_the_turn_budget_asks_for_the_final_answer(tmp_path: Path) -> None:
    p = _Provider(_turn(calls=[_call("read_file", "{not json")], finish="tool_calls"), _turn(ANSWER))
    p.turns.insert(1, _turn(calls=[_call("grep", '{"pattern": "adult"}', "c2")], finish="tool_calls"))
    repo = make_repo(tmp_path, {"calc.py": CALC})
    res = run_tool_loop(_task(repo), model="grok-4.7", client=ChatMessages("grok-4.7", post=p),
                        budget=LoopBudget(max_turns=2), lane="hunter_weekly")
    assert res.status == "PARTIAL" and len(res.findings) == 1 and res.trace["budget_hit"] == "turns"
    assert res.trace["calls"][0]["error"]
    last = p.requests[-1]
    assert last["tool_choice"] == "none" and [m["role"] for m in last["messages"]][-2:] == ["tool", "user"]


def test_a_repo_that_has_not_opted_in_is_never_sent(tmp_path: Path) -> None:
    p = _Provider()
    task = _task(make_repo(tmp_path, {"calc.py": CALC}))
    task.repo = "shut"
    res = run_tool_loop(task, model="grok-4.7", client=ChatMessages("grok-4.7", post=p), lane="hunter_weekly")
    assert res.status == "FAILED" and "not opted in" in res.summary and p.requests == []


def test_a_model_out_of_budget_fails_its_task_before_any_call(tmp_path: Path, set_limits) -> None:
    set_limits({"spend.providers.gemini_usd": 0})
    p = _Provider()
    res = _run(tmp_path, p)
    assert res.status == "FAILED" and "budget" in res.summary and p.requests == []
    assert not res.trace.get("out") and "budget" in res.trace["over_limit"]  # ours, so no other model takes the task


def test_a_turn_that_times_out_after_it_was_sent_is_charged_as_held(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("auditor.outside_models.with_retries", lambda f, **kw: f())

    def slow(*a: Any, **kw: Any) -> Any:
        raise requests.ReadTimeout("slow")

    res = run_tool_loop(_task(make_repo(tmp_path, {"calc.py": CALC})), model="grok-4.7",
                        client=ChatMessages("grok-4.7", post=slow), lane="hunter_weekly")
    [row] = get_ledger().rows_since(0)
    assert res.status == "FAILED" and row[1:3] == ("hunter_weekly", "grok-4.7") and row[4] > 0
    assert row[7] > row[5] * 6 / 1e6 > 0.05 and get_ledger().reserved("hunter_weekly") == 0
    assert res.trace["cost_usd"] == pytest.approx(row[7], abs=1e-6)  # and the hunt's own figure has it


@pytest.mark.parametrize(("answers", "exc", "out"), [
    (0, requests.ConnectTimeout("no route"), "offline"),
    (0, _http(400, DEAD[0]), "offline"), (0, _http(400, DEAD[1]), "offline"),  # a dead key
    (0, _http(400, '{"error": "Messages cannot be empty"}'), ""),
    (0, requests.ReadTimeout("slow"), ""),  # it may have been taken
    (1, requests.ConnectTimeout("no route"), ""),  # it answered a turn: the task is its own
])
def test_a_hunt_says_its_model_is_out_only_when_it_answered_nothing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: int, exc: Exception, out: str) -> None:
    monkeypatch.setattr("auditor.outside_models.with_retries", lambda f, **kw: f())
    p = _Provider(*[_turn(calls=[_call("grep", '{"pattern": "adult"}')], finish="tool_calls")] * answers)

    def post(*a: Any, **kw: Any) -> Any:
        if not p.turns:
            raise exc
        return p(*a, **kw)

    res = run_tool_loop(_task(make_repo(tmp_path, {"calc.py": CALC})), model="grok-4.7",
                        client=ChatMessages("grok-4.7", post=post), lane="hunter_weekly")
    assert res.status == "FAILED" and res.trace.get("out", "") == out and len(p.requests) == answers


def test_an_outside_model_never_goes_to_the_anthropic_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hunter_loop, "anthropic_client", lambda: pytest.fail("the Anthropic client"))
    from conductor.llm import tool_turn

    with pytest.raises(ValueError, match="chat_messages only"):
        tool_turn(object(), model="grok-4.7", system="s", messages=[], tools=[], lane="hunter_weekly")
    with pytest.raises(ValueError, match="no chat endpoint"):
        ChatMessages("claude-opus-5-5")


@pytest.mark.parametrize(("status", "body", "out", "summary"), [
    (503, "", "offline", ""), (529, "", "offline", ""), (500, "", "", ""),
    (401, "sk-ant-secret", "offline", "the provider refused its API key (HTTP 401)")])
def test_a_claude_that_turns_a_hunts_first_turn_away_passes_it_on(
        tmp_path: Path, monkeypatch, status: int, body: str, out: str, summary: str) -> None:
    """A message has no batch behind it that a 503 could hide."""
    monkeypatch.setattr("auditor.model_outage.pause", lambda s: None)
    asked: list[Any] = []

    def create(**kw: Any) -> Any:
        asked.append(kw)
        raise _sdk(status, body)

    client = FakeSDK(SimpleNamespace(create=create))
    res = run_tool_loop(_task(make_repo(tmp_path, {"calc.py": CALC})), model="claude-opus-5-6", client=client,
                        lane="hunter_weekly")
    assert res.status == "FAILED" and res.trace["out"] == out
    assert summary in res.summary and (not summary or body not in res.summary)
    # again only while it was certainly not taken, and never by the SDK, which would hide a lost answer
    assert client.options == [{"max_retries": 0}] and len(asked) == (4 if status in (503, 529) else 1)


@pytest.mark.parametrize(("assistant_content", "expected"), [
    ([{"type": "text", "text": "one"}, {"type": "text", "text": "two"}],
     [{"role": "assistant", "content": "one\n\ntwo"}]),
    ([], []),
    ([{"type": "tool_use", "id": "c1", "name": "read_file", "input": {"path": "calc.py"}}],
     [{"role": "assistant", "content": None,
       "tool_calls": [{"id": "c1", "type": "function",
                       "function": {"name": "read_file", "arguments": '{"path": "calc.py"}'}}]}]),
    ([{"type": "text", "text": "reading"},
      {"type": "tool_use", "id": "c1", "name": "read_file", "input": {"path": "calc.py"}}],
     [{"role": "assistant", "content": "reading",
       "tool_calls": [{"id": "c1", "type": "function",
                       "function": {"name": "read_file", "arguments": '{"path": "calc.py"}'}}]}]),
])
def test_assistant_turn_without_chat_message_does_not_crash(
        assistant_content: list[dict[str, Any]], expected: list[dict[str, Any]]) -> None:
    p = _Provider(_turn("ok"))
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "check calc.py"},
        {"role": "assistant", "content": assistant_content},
    ]
    ChatMessages("grok-4.7", post=p).create(
        model="grok-4.7", max_tokens=100, system="sys", messages=messages,
        tools=[], tool_choice={"type": "auto"},
    )
    assert p.requests[0]["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "check calc.py"},
        *expected,
    ]


@pytest.mark.parametrize("bad_content", [
    123,
    ["not a block"],
    [{"type": "chat_message"}],
    [{"type": "chat_message", "message": "not a dict"}],
])
def test_malformed_assistant_content_raises_value_error(bad_content: Any) -> None:
    p = _Provider()
    with pytest.raises(ValueError):
        ChatMessages("grok-4.7", post=p).create(
            model="grok-4.7", max_tokens=100, system="sys",
            messages=[{"role": "assistant", "content": bad_content}],
            tools=[], tool_choice={"type": "auto"},
        )
    assert p.requests == []


@pytest.mark.parametrize(("anthropic_tc", "openai_tc"), [
    ({"type": "auto"}, "auto"),
    ({"type": "none"}, "none"),
    ({"type": "any"}, "required"),
    ({"type": "tool", "name": "read_file"}, {"type": "function", "function": {"name": "read_file"}}),
])
def test_tool_choice_is_translated_to_openai_format(anthropic_tc: dict[str, Any], openai_tc: Any) -> None:
    p = _Provider(_turn("ok"))
    ChatMessages("grok-4.7", post=p).create(
        model="grok-4.7", max_tokens=100, system="sys",
        messages=[{"role": "user", "content": "hi"}],
        tools=[], tool_choice=anthropic_tc,
    )
    assert p.requests[0]["tool_choice"] == openai_tc


@pytest.mark.parametrize("bad_tc", [
    {"type": "bogus"},
    {"type": "tool"},
    {"type": "tool", "name": ""},
    {},
])
def test_invalid_tool_choice_is_rejected_before_posting(bad_tc: dict[str, Any]) -> None:
    p = _Provider()
    with pytest.raises(ValueError):
        ChatMessages("grok-4.7", post=p).create(
            model="grok-4.7", max_tokens=100, system="sys",
            messages=[{"role": "user", "content": "hi"}],
            tools=[], tool_choice=bad_tc,
        )
    assert p.requests == []
