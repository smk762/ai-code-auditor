"""The eval judge reading the repo (#634 follow-up): model_eval --judge-mirror, judge_eval --mirror. Fakes only."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
ANSWER = '{"findings": [{"id": "F1", "verdict": "false_positive", "issue_key": "fp", "true_severity": "NONE"}], ' \
         '"missed_issues": []}'


def _load(monkeypatch):
    spec = importlib.util.spec_from_file_location("model_eval_script", ROOT / "scripts" / "model_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, str]:
    """A repo whose guard is in the reviewed commit and gone from the next one."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "dev")
    (r / "guard.py").write_text("def check(x):\n    if x is None:\n        raise ValueError\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "one")
    reviewed = _git(r, "rev-parse", "HEAD")
    (r / "guard.py").write_text("def check(x):\n    pass\n")
    _git(r, "commit", "-qam", "two")
    return r, reviewed


def _usage():
    return SimpleNamespace(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0, cache_creation=None)


def _client(replies: list):
    calls = []

    def create(**kw):
        calls.append(kw)
        return replies[len(calls) - 1]

    return SimpleNamespace(messages=SimpleNamespace(create=create)), calls


def _tool_turn(*uses):
    return SimpleNamespace(stop_reason="tool_use", usage=_usage(),
                           content=[SimpleNamespace(type="tool_use", id=f"t{i}", name=n, input=a)
                                    for i, (n, a) in enumerate(uses)])


def _answer():
    return SimpleNamespace(stop_reason="end_turn", usage=_usage(), content=[SimpleNamespace(type="text", text=ANSWER)])


def test_the_judge_reads_the_reviewed_commit_and_every_turn_is_in_the_eval_lane(tmp_path, monkeypatch,
                                                                                 set_limits) -> None:
    from auditor import spend_ledger

    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    set_limits({"spend.total_usd": 100})
    me = _load(monkeypatch)
    repo, reviewed = _repo(tmp_path)
    client, calls = _client([_tool_turn(("read_file", {"path": "guard.py"}), ("read_file", {"path": "../x"})),
                             _answer()])
    r = me.call_with_mirror(client, me.JUDGE, "judge this", me.mirror_reader(repo, ref=reviewed), 16000,
                            me.JUDGE_SCHEMA)
    assert r["text"] == ANSWER and (r["turns"], r["tool_calls"]) == (2, 2)
    results = calls[1]["messages"][-1]["content"]
    assert "raise ValueError" in results[0]["content"]  # the reviewed commit, not the mirror's later one
    assert results[1].get("is_error") is True  # a path outside the repo is refused, not read
    assert calls[1]["messages"][1]["content"] is not None and calls[1]["messages"][1]["role"] == "assistant"
    assert all(c["output_config"]["format"]["schema"] == me.JUDGE_SCHEMA for c in calls)
    one = spend_ledger.cost_usd(me.JUDGE.model, 1000, 200)
    assert abs(r["cost"] - 2 * one) < 1e-9 and abs(spend_ledger.get_ledger().spent("eval") - 2 * one) < 1e-9


def test_the_last_turn_offers_no_tools_and_a_spent_budget_calls_nothing(tmp_path, monkeypatch, set_limits) -> None:
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    set_limits({"spend.total_usd": 100})
    me = _load(monkeypatch)
    repo, reviewed = _repo(tmp_path)
    reader = me.mirror_reader(repo, ref=reviewed)
    client, calls = _client([_tool_turn(("list_dir", {})), _tool_turn(("list_dir", {})), _answer()])
    r = me.call_with_mirror(client, me.JUDGE, "judge this", reader, 16000, me.JUDGE_SCHEMA, max_turns=3)
    assert [c["tool_choice"]["type"] for c in calls] == ["auto", "auto", "none"] and r["text"] == ANSWER

    set_limits({"spend.total_usd": 0.000001})
    client, calls = _client([_answer()])
    r = me.call_with_mirror(client, me.JUDGE, "judge this", reader, 16000, me.JUDGE_SCHEMA)
    assert "BudgetExceeded" in r["error"] and not calls


def test_the_default_judge_prompt_is_unchanged_and_tools_name_no_branch(monkeypatch) -> None:
    """Without the flag the judge is the one past gates were decided with."""
    me = _load(monkeypatch)
    plain = me.judge_prompt("CODE", [])
    assert me.MIRROR_NOTE not in plain and plain.startswith(me.JUDGE_INSTRUCTIONS + "\n")
    assert me.MIRROR_NOTE in me.judge_prompt("CODE", [], mirror=True)
    assert all("dev branch" not in t["description"] for t in me.judge_tools())
