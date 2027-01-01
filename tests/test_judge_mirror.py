"""The eval judge reading the repo (#634 follow-up): model_eval --judge-mirror, judge_eval --mirror. Fakes only."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conductor.hunter_tools import ToolError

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
    assert [t["tool"] for t in r["trajectory"]] == ["read_file", "read_file"] and "error" in r["trajectory"][1]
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
    assert plain.startswith(me.JUDGE_INSTRUCTIONS + "\n") and "read_file" not in plain
    mirror = me.judge_prompt("CODE", [], mirror=True)
    assert mirror.startswith(me.MIRROR_INSTRUCTIONS + "\n") and "evidence" in mirror
    assert not re.search(r"\b(dev|main|master)\b", json.dumps(me.judge_tools()), re.IGNORECASE)
    item = me.JUDGE_MIRROR_SCHEMA["properties"]["findings"]["items"]
    assert {"evidence", "reason"} <= set(item["required"]) and "evidence" not in str(me.JUDGE_SCHEMA)


_BAR = re.compile(r'^- "(?P<verdict>[a-z_]+)":(?P<bar>.*)$', re.M)
_VERDICTS = ("real", "latent", "false_positive", "unclear")


def _bars(text: str) -> dict[str, str]:
    """The text after each verdict's label: its bar, as the prompt states it."""
    return {m["verdict"]: m["bar"].strip() for m in _BAR.finditer(text)}


def test_the_mirror_prompt_states_the_bar_for_both_verdicts_alike(monkeypatch) -> None:
    """A tool-using judge follows cues in its prompt (arXiv:2611.05662): the first mirror note listed only ways a
    finding could be refuted, and 14 of 40 proven bugs were dismissed. Each verdict's bar is stated, and named
    together with its opposite."""
    me = _load(monkeypatch)
    text = me.MIRROR_INSTRUCTIONS
    bars = _bars(text)
    assert set(bars) == set(_VERDICTS)
    for verdict in _VERDICTS:
        assert len(bars[verdict].split()) >= 12, f"the {verdict} bar is empty or a placeholder: {bars[verdict]!r}"
    assert len(set(bars.values())) == len(_VERDICTS)  # four bars of their own, not one copied four times
    assert "A guard you did not trace is not a refutation, and a scenario you did" in text
    assert "not trace is not a confirmation" in text


def test_a_one_sided_or_empty_bar_is_caught(monkeypatch) -> None:
    """_bars reports an emptied bar as empty, so the bar check above fails on a prompt that drops one verdict's side."""
    me = _load(monkeypatch)
    text = me.MIRROR_INSTRUCTIONS
    for verdict in _VERDICTS:
        emptied = re.sub(rf'^- "{verdict}":.*$', f'- "{verdict}":', text, flags=re.M)
        assert _bars(emptied)[verdict] == "" and emptied != text
        assert len(_bars(emptied)[verdict].split()) < 12


def _finding(verdict: str, *evidence: str) -> dict:
    return {"findings": [{"id": "F1", "verdict": verdict, "evidence": list(evidence), "reason": "r",
                          "issue_key": "k", "true_severity": "LOW"}], "missed_issues": []}


def test_a_verdict_needs_a_citation_of_a_file_at_the_commit(tmp_path) -> None:
    """The rule is enforced in code: an uncited, or wrongly cited, real or false_positive becomes unclear."""
    import importlib.util as iu

    spec = iu.spec_from_file_location("model_eval_g", ROOT / "scripts" / "model_eval.py")
    me = iu.module_from_spec(spec)
    sys.modules[spec.name] = me
    spec.loader.exec_module(me)
    repo, reviewed = _repo(tmp_path)
    reader = me.mirror_reader(repo, ref=reviewed)
    latent = me.ground(_finding("latent", "guard.py:1: no check here", "guard.py:2: caller raises"), reader)
    assert latent["findings"][0]["verdict"] == "latent"
    assert me.ground(_finding("latent"), reader)["findings"][0]["verdict"] == "unclear"
    assert "latent" in me.JUDGE_MIRROR_SCHEMA["properties"]["findings"]["items"]["properties"]["verdict"]["enum"]
    kept = me.ground(_finding("false_positive", "guard.py:2-3: raises on None"), reader)["findings"][0]
    assert kept["verdict"] == "false_positive" and "verdict_raw" not in kept
    absolute = me.ground(_finding("real", f"{repo}/guard.py:1: no check"), reader)["findings"][0]
    assert absolute["verdict"] == "real"  # an absolute path inside the repo is the same file
    for ev in ([], ["no path here"], ["missing.py:3: invented"], ["../etc/passwd:1: outside"]):
        f = me.ground(_finding("real", *ev), reader)["findings"][0]
        assert (f["verdict"], f["verdict_raw"]) == ("unclear", "real"), ev
    assert me.ground(_finding("unclear"), reader)["findings"][0]["verdict"] == "unclear"
    assert me.ground(None, reader) is None


def test_model_eval_pins_the_judges_commit_when_it_samples_not_after_the_reviews(tmp_path, monkeypatch) -> None:
    """The units are read from the mirror's checkout when sampled; a sync during the reviews must not move the
    judge onto a later commit than the one the reviewers saw."""
    from auditor.contracts import CodeUnit

    me = _load(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "dev")
    (repo / "guard.py").write_text("def check(x):\n    if x is None:\n        raise ValueError\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "one")
    reviewed = _git(repo, "rev-parse", "HEAD")
    unit = CodeUnit(id="r:guard.py:check", repo="r", file_path=str(repo / "guard.py"), symbol="check",
                    kind="function", language="python", start_line=1, end_line=3,
                    raw_text=(repo / "guard.py").read_text())
    monkeypatch.setattr(me, "ROOT", tmp_path)
    monkeypatch.setattr(me, "sample_units", lambda *a, **k: [(unit, str(repo), "")])
    monkeypatch.setattr(me.anthropic, "Anthropic", lambda **k: object())

    def review(*a, **k):  # the mirror syncs while the arms review
        (repo / "guard.py").write_text("def check(x):\n    pass\n")
        _git(repo, "commit", "-qam", "two")
        return {"text": "[]", "cost": 0.0}

    pinned = []

    def judge(client, arm, content, reader, **k):
        pinned.append(reader.sha)
        return {"text": ANSWER, "cost": 0.0}

    monkeypatch.setattr(me, "call", review)
    monkeypatch.setattr(me, "call_with_mirror", judge)
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--sync", "--n", "1", "--arms", "opus-medium", "--judge-mirror"])
    me.main()
    assert pinned == [reviewed]


def test_a_latent_verdict_is_a_finding_that_counts_against_precision(monkeypatch) -> None:
    """#661: "latent" took the guarded cases that were "false_positive"; the gate's precision must not rise for it."""
    me = _load(monkeypatch)
    got = me.arm_precision({"real": 2, "false_positive": 1, "latent": 1, "unclear": 3})
    assert got == {"findings": 7, "latent": 1, "precision": 0.5}
    assert me.arm_precision({})["precision"] == 0.0


def _producer(tmp_path: Path, when: str) -> Path:
    """A sibling repo that clamps the value at *when*, and stops clamping in a later commit."""
    p = tmp_path / "producer"
    p.mkdir()
    _git(p, "init", "-q", "-b", "dev")
    (p / "compare.py").write_text("excess = max(0.0, share - baseline)\n")
    _git(p, "add", ".")
    from datetime import datetime, timedelta

    at = datetime.fromisoformat(when)
    for message, moment in (("clamp", at - timedelta(days=1)), ("unclamped, later", at + timedelta(days=1))):
        if message != "clamp":
            (p / "compare.py").write_text("excess = share - baseline\n")
            _git(p, "add", ".")
        stamp = moment.isoformat()
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", message], cwd=p,
                       env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}, check=True)
    return p


def test_the_judge_follows_an_input_into_the_suite_repo_that_produces_it(tmp_path, monkeypatch) -> None:
    """Case 1 of the labelled set (argus-proof close_excess) was "unclear" because the clamp lives in argus-puppet:
    the judge reads the producing repo, at its dev as of the reviewed commit, not stopping at the boundary."""
    from auditor import profile

    me = _load(monkeypatch)
    repo, reviewed = _repo(tmp_path)
    when = _git(repo, "show", "-s", "--format=%cI", reviewed)
    producer = _producer(tmp_path, when)
    monkeypatch.setattr(profile, "suite_repo_names", lambda: {"consumer", "producer"})
    monkeypatch.delenv(profile.PROFILE_ENV, raising=False)
    reader = me.suite_reader("consumer", {"consumer": repo, "producer": producer, "other": tmp_path}, ref=reviewed)

    assert reader.sibling_names == ["producer"] and reader.sha == reviewed  # "other" is no suite repo
    assert "max(0.0" in reader.call("read_file", {"path": "compare.py", "repo": "producer"}).text  # as of then
    assert "raise ValueError" in reader.call("read_file", {"path": "guard.py"}).text  # the reviewed repo by default
    with pytest.raises(ToolError):
        reader.call("read_file", {"path": "compare.py", "repo": "other"})
    tools = me.judge_tools(reader.sibling_names)
    assert all(t["input_schema"]["properties"]["repo"]["enum"] == ["producer"] for t in tools)
    assert all("repo" not in t["input_schema"]["properties"] for t in me.judge_tools())

    cited = me.ground(_finding("latent", "guard.py:1: no check", "producer/compare.py:1: clamps to 0"), reader)
    assert cited["findings"][0]["verdict"] == "latent"
    upstream_only = me.ground(_finding("false_positive", "producer/compare.py:1: clamps to 0"), reader)
    assert upstream_only["findings"][0]["verdict"] == "false_positive"
    for ev in ("producer/missing.py:1: invented", "other/x:1: not offered", "producer/../guard.py:1: escape"):
        assert me.ground(_finding("real", ev), reader)["findings"][0]["verdict"] == "unclear", ev


def test_a_suite_repo_without_mirrored_siblings_still_uses_suite_reader(tmp_path, monkeypatch) -> None:
    from auditor import profile

    me = _load(monkeypatch)
    repo, reviewed = _repo(tmp_path)
    monkeypatch.setattr(profile, "suite_repo_names", lambda: {"consumer"})
    monkeypatch.delenv(profile.PROFILE_ENV, raising=False)

    reader = me.suite_reader("consumer", {"consumer": repo}, ref=reviewed)

    assert isinstance(reader, me.SuiteReader)
    assert reader.sibling_names == []
    assert reader.sha == reviewed
    with pytest.raises(ToolError, match="no other suite repo is offered here"):  # refused, not read from this repo
        reader.call("read_file", {"path": "guard.py", "repo": "producer"})


def test_a_repo_outside_the_suite_reads_only_itself(tmp_path, monkeypatch) -> None:
    from auditor import profile

    me = _load(monkeypatch)
    repo, reviewed = _repo(tmp_path)
    monkeypatch.setattr(profile, "suite_repo_names", lambda: {"producer"})
    reader = me.suite_reader("consumer", {"consumer": repo, "producer": tmp_path}, ref=reviewed)
    assert not hasattr(reader, "sibling_names") and reader.sha == reviewed


def test_another_defect_that_fails_the_same_way_is_not_a_guard(monkeypatch) -> None:
    """Case 16 of the labelled set: the judge dismissed a crash because a second bug on the same line crashes too."""
    text = _load(monkeypatch).MIRROR_INSTRUCTIONS
    assert "another defect that fails first or the same way" in text and "would happen anyway" in text
    assert "Follow the input back to where it is produced" in text and "repo argument" in text
    assert "anything its wire format carries" in text and "none of those is contrived" in text  # case 19


def test_call_with_mirror_handles_unexpected_reader_exceptions_as_tool_errors(tmp_path, monkeypatch, set_limits) -> None:
    """pack-ai-code-auditor-1902f3ad10: a non-ToolError exception from reader.call must produce an is_error
    tool_result and preserve trajectory/spend rather than aborting call_with_mirror."""
    monkeypatch.setenv("AI_AUDIT_SPEND_DB", str(tmp_path / "spend.db"))
    set_limits({"spend.total_usd": 100})
    me = _load(monkeypatch)

    class _ExplodingReader:
        sibling_names: tuple[str, ...] = ()

        def call(self, name, inp):
            raise OSError("disk read failed")

    client, calls = _client([_tool_turn(("read_file", {"path": "guard.py"})), _answer()])
    r = me.call_with_mirror(client, me.JUDGE, "judge this", _ExplodingReader(), 16000, me.JUDGE_SCHEMA)
    assert r["text"] == ANSWER and r["turns"] == 2 and r["tool_calls"] == 1
    assert "OSError: disk read failed" in r["trajectory"][0]["error"]
    results = calls[1]["messages"][-1]["content"]
    assert results[0]["is_error"] is True and "OSError: disk read failed" in results[0]["content"]
