"""Prompt promotion gate (#224): a candidate prompt passes only if, item by item, it gains more than it loses and
loses no MEDIUM+ issue the incumbent finds; disagreements are rerun once; a thin sample is never a pass."""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from auditor import prompt_gate as pg
from auditor import trust_eval
from auditor.contracts import CodeUnit
from auditor.llm_client import PROMPTS

ROOT = Path(__file__).resolve().parents[1]
WHY = "a reviewer read it: the finding was a duplicate of another"


def _issue(unit: str, key: str, sev: str, *found: str) -> dict:
    return {"unit": unit, "issue_key": key, "severity": sev, "found_by": sorted(found)}


def _fps(inc: int, cand: int) -> list[dict]:
    return [{"unit": "u", "arm": "v2", "false_positives": inc}, {"unit": "u", "arm": "v3", "false_positives": cand}]


def _medium(n: int, *found: str) -> list[dict]:
    return [_issue(f"m{i}", "k", "MEDIUM", *found) for i in range(n)]


def test_item_outcomes_take_the_worst_severity_and_count_false_positives() -> None:
    judgements = {"u1": {"judgement": {
        "findings": [{"id": "F1", "verdict": "real", "issue_key": "sqli", "true_severity": "MEDIUM"},
                     {"id": "F2", "verdict": "real", "issue_key": "sqli", "true_severity": "HIGH"},
                     {"id": "F3", "verdict": "false_positive", "issue_key": "fp", "true_severity": "NONE"},
                     {"id": "F9", "verdict": "real", "issue_key": "ghost", "true_severity": "HIGH"}],  # unlabelled
        "missed_issues": [{"issue_key": "race", "title": "t", "severity": "HIGH"}]}},
        "u2": {"judgement": None}}
    labels = {"u1": {"F1": "v2", "F2": "v3", "F3": "v3"}}
    issues, fps = pg.item_outcomes(judgements, labels, ["v2", "v3"])
    assert issues == [_issue("u1", "race", "HIGH"), _issue("u1", "sqli", "HIGH", "v2", "v3")]
    assert {r["arm"]: r["false_positives"] for r in fps} == {"v2": 0, "v3": 1}


def test_item_outcomes_normalise_a_missed_issues_severity_as_a_findings() -> None:
    """A missed issue graded ``NONE`` or outside the scale used to keep that grade, so it weighed nothing (or
    an unknown amount) while a found issue graded the same counted as LOW."""
    judgements = {"u1": {"judgement": {
        "findings": [{"id": "F1", "verdict": "real", "issue_key": "a", "true_severity": "NONE"}],
        "missed_issues": [{"issue_key": "b", "title": "t", "severity": "NONE"},
                          {"issue_key": "c", "title": "t", "severity": "SEVERE"}]}}}
    issues, _ = pg.item_outcomes(judgements, {"u1": {"F1": "v2"}}, ["v2", "v3"])
    assert issues == [_issue("u1", "a", "LOW", "v2"), _issue("u1", "b", "LOW"), _issue("u1", "c", "LOW")]


def test_item_outcomes_skip_an_entry_without_an_issue_key() -> None:
    """One finding or missed issue with no ``issue_key`` used to raise KeyError and lose every unit's outcomes."""
    judgements = {"u1": {"judgement": {
        "findings": [{"id": "F1", "verdict": "real", "true_severity": "HIGH"},
                     {"id": "F2", "verdict": "real", "issue_key": "sqli", "true_severity": "MEDIUM"}],
        "missed_issues": [{"title": "no key", "severity": "HIGH"}]}},
        "u2": {"judgement": {"findings": [], "missed_issues": [{"issue_key": "race", "severity": "HIGH"}]}}}
    issues, fps = pg.item_outcomes(judgements, {"u1": {"F1": "v2", "F2": "v3"}}, ["v2", "v3"])
    assert issues == [_issue("u1", "sqli", "MEDIUM", "v3"), _issue("u2", "race", "HIGH")]
    assert len(fps) == 4


def test_a_lost_medium_issue_fails_however_much_is_gained() -> None:
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "MEDIUM", "v2"),
              *(_issue(f"g{i}", "won", "CRITICAL", "v3") for i in range(5))]
    r = pg.decide(issues, _fps(0, 0), "v2", "v3")
    assert r["status"] == "fail" and r["blocking"] == ["a::lost"] and r["gain"] > r["loss"]
    waived = pg.decide(issues, _fps(0, 0), "v2", "v3", {"a::lost": WHY})
    assert waived["status"] == "pass" and waived["blocking"] == []


def test_gains_must_outweigh_losses_false_positives_included() -> None:
    base = _medium(20, "v2", "v3")
    lows = [_issue("l1", "x", "LOW", "v3"), _issue("l2", "y", "LOW", "v2")]
    assert pg.decide(base + lows, _fps(5, 5), "v2", "v3")["status"] == "fail"  # 1 against 1: no better
    assert pg.decide(base + lows, _fps(5, 3), "v2", "v3")["status"] == "pass"  # two fewer false positives
    assert pg.decide(base + lows[:1], _fps(5, 7), "v2", "v3")["status"] == "fail"  # one LOW, two more FPs


def test_below_the_minimum_sample_is_insufficient_never_a_pass() -> None:
    r = pg.decide([*_medium(18, "v3"), _issue("g", "won", "HIGH", "v3")], _fps(9, 0), "v2", "v3")
    assert r["status"] == "insufficient" and r["medium_known"] == 19 and "below 20" in r["reason"]
    assert pg.decide([*_medium(19, "v3"), _issue("g", "won", "HIGH", "v3")], _fps(9, 0), "v2", "v3")["status"] == "pass"


@pytest.mark.parametrize("waivers, err", [
    ({"a::nope": WHY}, "not an issue the candidate lost"),
    ({"a::lost": "dup"}, "20 characters"),
])
def test_a_waiver_names_a_lost_issue_and_says_why(waivers, err) -> None:
    with pytest.raises(pg.PromptGateError, match=err):
        pg.decide([_issue("a", "lost", "HIGH", "v2")], _fps(0, 0), "v2", "v3", waivers)


def test_only_medium_disagreements_are_rerun() -> None:
    issues = [_issue("u1", "a", "HIGH", "v2", "v3"), _issue("u2", "b", "MEDIUM", "v2"),
              _issue("u3", "c", "LOW", "v3"), _issue("u4", "d", "HIGH", "v3"), _issue("u5", "e", "HIGH")]
    assert pg.disagreements(issues, "v2", "v3") == ["u2", "u4"]


def test_the_cli_decides_again_with_waivers(tmp_path: Path) -> None:
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "HIGH", "v2"), _issue("b", "won", "CRITICAL", "v3")]
    pg.write(tmp_path, issues, _fps(0, 0), pg.decide(issues, _fps(0, 0), "v2", "v3"),
             extra={"first_run_medium_recall": {"v3": 0.9}})
    assert pg.main([str(tmp_path)]) == 1
    assert pg.main([str(tmp_path), "--waive", "a::lost=short"]) == 2  # refused: nothing rewritten
    assert json.loads((tmp_path / pg.GATE_NAME).read_text())["status"] == "fail"
    assert pg.main([str(tmp_path), "--waive", f"a::lost={WHY}"]) == 0
    rep = json.loads((tmp_path / pg.GATE_NAME).read_text())
    assert rep["status"] == "pass" and rep["waivers"] == {"a::lost": WHY}
    assert rep["first_run_medium_recall"] == {"v3": 0.9}  # what the harness change was told stays


def test_a_waiver_kept_in_the_gate_file_is_dropped_and_named(tmp_path: Path, capsys) -> None:
    """pack-ai-code-auditor-07c4cabdf4: nothing tells who wrote a waiver into the file, so only one given on this run
    counts. The run names what it dropped, so a reviewer can give it again."""
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "HIGH", "v2"), _issue("b", "won", "CRITICAL", "v3")]
    pg.write(tmp_path, issues, _fps(0, 0), pg.decide(issues, _fps(0, 0), "v2", "v3"))
    path = tmp_path / pg.GATE_NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "waivers": {"a::lost": WHY}}))
    assert pg.main([str(tmp_path)]) == 1
    said = capsys.readouterr()
    out = json.loads(said.out)
    assert out["status"] == "fail" and out["waivers"] == {} and out["waivers_dropped"] == ["a::lost"]
    assert "dropped a waiver kept in" in said.err and "a::lost" in said.err and WHY in said.err
    assert json.loads(path.read_text())["waivers"] == {}
    assert pg.main([str(tmp_path), "--waive", f"a::lost={WHY}"]) == 0  # given on this run, it counts
    said = capsys.readouterr()
    assert json.loads(said.out)["waivers_dropped"] == [] and "dropped" not in said.err


def test_an_agent_session_gets_no_verdict_from_deciding_a_gate_again(tmp_path: Path, monkeypatch) -> None:
    """Nothing tells what a session wrote into the gate file or the outcomes from the run's own, so it decides neither."""
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "HIGH", "v2"), _issue("b", "won", "CRITICAL", "v3")]
    pg.write(tmp_path, issues, _fps(0, 0), pg.decide(issues, _fps(0, 0), "v2", "v3"))
    path = tmp_path / pg.GATE_NAME
    plain = path.read_text()
    kept = json.dumps({**json.loads(plain), "waivers": {"a::lost": WHY}})
    monkeypatch.setenv("AI_AUDIT_AGENT_TOKEN", "an-agent-session")
    for text in (plain, kept):  # with no waiver kept, and with one
        path.write_text(text)
        with pytest.raises(SystemExit, match="prompt-gate: an agent session"):
            pg.main([str(tmp_path)])
        assert path.read_text() == text  # refused before a verdict is written: the file still says fail
    monkeypatch.delenv("AI_AUDIT_AGENT_TOKEN")
    # a person's shell decides; the waiver kept in the file is still there and must not count, so the gate fails
    assert pg.main([str(tmp_path)]) == 1


def test_the_trust_gate_is_informational_and_insufficient_without_a_run(tmp_path: Path) -> None:
    assert "prompts.promotion" in trust_eval.INFORMATIONAL
    none = {g.id: g for g in trust_eval.build_gates({}, None)}["prompts.promotion"]
    assert none.status == "insufficient" and "no prompt gate run" in none.note
    for status, want in (("pass", "pass"), ("fail", "fail"), ("insufficient", "insufficient")):
        rep = {"status": status, "medium_known": 25, "candidate": "haiku-v3", "incumbent": "haiku-v2",
               "eval": "x", "reason": "r"}
        assert {g.id: g for g in trust_eval.build_gates({}, None, prompt_promotion=rep)}[
            "prompts.promotion"].status == want
    older, newer = tmp_path / "model_eval" / "a", tmp_path / "model_eval" / "b"
    for d, at in ((older, "2026-12-01"), (newer, "2026-12-02")):
        d.mkdir(parents=True)
        (d / pg.GATE_NAME).write_text(json.dumps({"at": at, "status": "pass"}))
    assert pg.latest(tmp_path)["at"] == "2026-12-02"


def test_a_gate_report_without_a_time_never_outranks_a_dated_one(tmp_path: Path) -> None:
    # pack-ai-code-auditor-7c4a88c968: str(None) == "None" sorted after every ISO date, so an undated
    # report hid every dated one.
    for name, body in (("a", {"status": "fail"}), ("b", {"at": "2026-12-02", "status": "pass"})):
        d = tmp_path / "model_eval" / name
        d.mkdir(parents=True)
        (d / pg.GATE_NAME).write_text(json.dumps(body))
    assert pg.latest(tmp_path)["at"] == "2026-12-02"


# ── model_eval.py --compare, end to end with a fake model ─────────────────────────────────────────

def _load_eval(monkeypatch):
    spec = importlib.util.spec_from_file_location("model_eval_script", ROOT / "scripts" / "model_eval.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


# What each arm reports per unit, by run: v3 misses "b" once but finds it on the rerun; it never finds "c".
REPORTS = {
    ("haiku-v2", "u1"): [["a"], ["a"]], ("haiku-v3", "u1"): [["a"], ["a"]],
    ("haiku-v2", "u2"): [["b"], ["b"]], ("haiku-v3", "u2"): [[], ["b"]],
    ("haiku-v2", "u3"): [["c"], ["c"]], ("haiku-v3", "u3"): [[], []],
    ("haiku-v2", "u4"): [[], []], ("haiku-v3", "u4"): [["d", "fp-noise"], ["d"]],
}
SEVERITY = {"a": "HIGH", "b": "MEDIUM", "c": "HIGH", "d": "MEDIUM"}


@pytest.mark.parametrize("mode", ["sync", "batch"])
def test_compare_reruns_disagreements_and_judges_blind_to_the_prompts(tmp_path: Path, monkeypatch, mode) -> None:
    """The same run sent one call at a time (``--sync``) and as Message Batches (the default) reaches the same
    verdict; batched, each phase is one batch and every reply is in the eval lane at the batch rate."""
    mod = _load_eval(monkeypatch)
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(pg, "MIN_MEDIUM", 2)
    monkeypatch.delenv(mod.EVAL_SYNC_ENV, raising=False)
    units = [CodeUnit(id=u, repo="r", file_path=f"{u}.py", symbol="f", kind="function", language="python",
                      start_line=1, end_line=3, raw_text="def f(x):\n    return run(x)\n") for u in ("u1", "u2", "u3", "u4")]
    monkeypatch.setattr(mod, "sample_units", lambda *a, **k: [(u, str(tmp_path), "briefing") for u in units])
    monkeypatch.setattr(mod.anthropic, "Anthropic", lambda **k: object())
    runs: dict = {}
    judge_prompts: list[str] = []

    def fake_call(client, arm, content, max_tokens, schema=None):
        if arm.name == "judge":
            judge_prompts.append(content)
            found = re.findall(r"\[(F\d+)\][^\n]*\ntitle: (\S+)", content)
            return {"cost": 0.05, "text": json.dumps({"missed_issues": [], "findings": [
                {"id": fid, "verdict": "false_positive" if t.startswith("fp") else "real",
                 "issue_key": "fp" if t.startswith("fp") else t, "true_severity": SEVERITY.get(t, "NONE")}
                for fid, t in found]})}
        uid = next(u.id for u in units if f"{u.id}.py" in content)
        assert PROMPTS[arm.prompt][:200] in content  # each arm is sent its own prompt
        n = runs[(arm.name, uid)] = runs.get((arm.name, uid), 0) + 1
        keys = REPORTS[(arm.name, uid)][n - 1]
        return {"cost": 0.001, "text": json.dumps([{"title": k, "severity": SEVERITY.get(k, "LOW"), "line": 2}
                                                   for k in keys])}

    client = None
    if mode == "sync":
        monkeypatch.setattr(mod, "call", fake_call)
    else:
        from tests.test_wiki import FakeClient

        arms = {a.name: a for a in mod.ARMS}

        def reply(params):
            content = params["messages"][0]["content"]
            schema = (params["output_config"].get("format") or {}).get("schema")
            arm = mod.JUDGE if schema == mod.JUDGE_SCHEMA else next(
                arms[n] for n in ("haiku-v2", "haiku-v3") if PROMPTS[arms[n].prompt] in content)
            return fake_call(None, arm, content, params["max_tokens"], schema)["text"]

        client = FakeClient(reply=reply)
        monkeypatch.setattr(mod.anthropic, "Anthropic", lambda **k: client)
        monkeypatch.setattr(mod, "call", lambda *a, **k: pytest.fail("a batched run sends nothing one by one"))
    from auditor import harness_changes as hc
    change = hc.add(tmp_path / "reports", component="scan_prompt", change="v3", rationale=WHY,
                    metric="manual:model_eval.medium_recall", better="up",
                    before={"value": 0.5, "n": 4, "min_n": 2})
    monkeypatch.setattr(sys, "argv", ["model_eval.py", *(["--sync"] if mode == "sync" else []), "--n", "4",
                                      "--arms", "haiku-v2,haiku-v3",
                                      "--compare", "haiku-v2:haiku-v3", "--harness-change", change["id"]])
    assert mod.main() == 0

    # u1 agreed; the rest disagreed on a MEDIUM+ issue and were reviewed once more by both arms
    assert {k: v for k, v in runs.items()} == {(a, u): 1 if u == "u1" else 2 for a, u in REPORTS}
    for text in judge_prompts:  # the judge never sees which instructions an arm had
        assert PROMPTS["v2"][:200] not in text and PROMPTS["v3"][:200] not in text
    [run_dir] = list((tmp_path / "reports" / "model_eval").iterdir())
    rep = json.loads((run_dir / pg.GATE_NAME).read_text())
    assert rep["status"] == "fail" and rep["blocking"] == ["u3::c"]  # "b" came back on the rerun: not lost
    assert [item_id for item_id in map(pg.item_id, rep["gained"])] == ["u4::d"]
    assert rep["reruns"] == 3 and rep["first_run_medium_recall"]["haiku-v3"] == 0.5  # a, d of a, b, c, d
    # every verdict can be read against the finding it judged, reruns included
    rerun = [json.loads(ln) for ln in (run_dir / "judgements_rerun.jsonl").read_text().splitlines()]
    shown = {(r["unit"], f["id"]): f for r in rerun for f in r["shown"]}
    u3 = next(r for r in rerun if r["unit"] == "u3")
    assert {shown[("u3", j["id"])]["title"] for j in u3["judgement"]["findings"]} == {"c"}
    again = [json.loads(ln) for ln in (run_dir / "raw_rerun.jsonl").read_text().splitlines()]
    assert {(r["arm"], r["unit"]) for r in again} == {(a, u) for a in ("haiku-v2", "haiku-v3") for u in ("u2", "u3", "u4")}
    issues, _ = pg.read_outcomes(run_dir)
    assert {pg.item_id(i) for i in issues} == {"u1::a", "u2::b", "u3::c", "u4::d"}
    assert "Prompt gate: haiku-v3 against haiku-v2: **fail**" in (run_dir / "summary.md").read_text()
    [obs] = hc.load(tmp_path / "reports")[0]["observations"]
    assert obs["after"] == {"value": 0.5, "n": 4, "min_n": 2} and obs["source"] == f"model_eval:{run_dir.name}"
    if mode == "batch":
        from auditor import spend_ledger

        # review, judge, the disagreements' rerun and their judge: one batch each
        assert len(client.batches_created) == 4
        rows = spend_ledger.get_ledger().rows_since(0)
        assert len(rows) == 8 + 4 + 6 + 3 and all(r[1] == "eval" and r[6] == 1 for r in rows)
        assert {r[7] for r in rows if r[2] == "claude-haiku-5-5"} == {
            spend_ledger.cost_usd("claude-haiku-5-5", 2000, 500, batch=True)}
        assert not list((tmp_path / "reports" / mod.BATCH_SUBDIR).glob("*/_results/*.json"))  # forgotten once written


def test_a_missing_outcomes_file_is_refused_not_read_as_nothing_lost(tmp_path: Path, capsys) -> None:
    """Deciding again without outcomes.jsonl used to weigh no issues at all: a recorded ``fail`` became
    ``insufficient`` and an empty outcomes file was written over the evidence. Now the gate refuses (exit 2) and
    rewrites nothing."""
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "HIGH", "v2")]
    pg.write(tmp_path, issues, _fps(0, 0), pg.decide(issues, _fps(0, 0), "v2", "v3"))
    (tmp_path / pg.OUTCOMES_NAME).unlink()
    before = (tmp_path / pg.GATE_NAME).read_text()
    assert json.loads(before)["status"] == "fail"
    assert pg.main([str(tmp_path)]) == 2
    assert "outcomes" in capsys.readouterr().err
    assert (tmp_path / pg.GATE_NAME).read_text() == before and not (tmp_path / pg.OUTCOMES_NAME).exists()


def test_a_failed_rerun_keeps_the_verdict_insufficient_when_decided_again(tmp_path: Path) -> None:
    issues = [*_medium(20, "v2", "v3"), _issue("b", "won", "CRITICAL", "v3")]
    result = pg.decide(issues, _fps(0, 0), "v2", "v3", rerun_failures=["b::v2"])
    assert result["status"] == "insufficient" and result["rerun_failures"] == ["b::v2"]
    assert pg.decide(issues, _fps(0, 0), "v2", "v3")["status"] == "pass"
    pg.write(tmp_path, issues, _fps(0, 0), result)
    assert pg.main([str(tmp_path)]) == 1
    assert json.loads((tmp_path / pg.GATE_NAME).read_text())["rerun_failures"] == ["b::v2"]


def test_an_issue_lost_in_both_the_sample_and_the_retention_set_blocks_once() -> None:
    # pack-ai-code-auditor-122227c1d0: blocking took the sample's MEDIUM+ losses, then every retention loss, so an
    # issue in both was listed twice and the reason said "loses 2" for one issue.
    issues = [_issue("u", "k", "HIGH", "v2")]
    retention = [{"unit": f"r{i}", "issue_key": "p", "severity": "MEDIUM", "found_by": ["v2", "v3"], "judged": True}
                 for i in range(20)] + [{"unit": "u", "issue_key": "k", "severity": "HIGH", "found_by": ["v2"],
                                        "judged": True}]
    r = pg.decide(issues, _fps(0, 0), "v2", "v3", retention=retention)
    assert r["status"] == "fail" and r["blocking"] == ["u::k"] and r["reason"].startswith("loses 1 ")


def test_outcomes_skip_a_blank_line_and_refuse_a_row_that_is_not_an_object(tmp_path: Path, capsys) -> None:
    # pack-ai-code-auditor-f64e602b22: a blank line raised JSONDecodeError and nothing was read.
    # pack-ai-code-auditor-9a9da8ca78: a JSON list row raised AttributeError on row.pop, a traceback past exit 2.
    issues = [*_medium(20, "v2", "v3"), _issue("a", "lost", "HIGH", "v2")]
    pg.write(tmp_path, issues, _fps(0, 0), pg.decide(issues, _fps(0, 0), "v2", "v3"))
    out = tmp_path / pg.OUTCOMES_NAME
    out.write_text("\n" + out.read_text() + "\n\n")
    assert pg.read_outcomes(tmp_path) == (issues, _fps(0, 0))
    out.write_text(out.read_text() + "[1, 2]\n")
    assert pg.main([str(tmp_path)]) == 2
    assert "not a JSON object" in capsys.readouterr().err


def test_a_rows_own_type_does_not_replace_the_outcome_kind(tmp_path: Path) -> None:
    pg.write(tmp_path, [{"id": "i", "type": "noise", "title": "t"}], [{"id": "f", "type": "issue"}],
             {"status": "pass"})
    issues, fps = pg.read_outcomes(tmp_path)
    assert issues == [{"id": "i", "title": "t"}]
    assert fps == [{"id": "f"}]


# ── an arm judged by its own model (#1145) ────────────────────────────────────────────────────────

def _run_eval(mod, tmp_path: Path, monkeypatch, arms: str, compare: str, *flags: str) -> None:
    unit = CodeUnit(id="u1", repo="r", file_path="u1.py", symbol="f", kind="function", language="python",
                    start_line=1, end_line=3, raw_text="def f(x):\n    return run(x)\n")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "sample_units", lambda *a, **k: [(unit, str(tmp_path), "briefing")])
    monkeypatch.setattr(mod.anthropic, "Anthropic", lambda **k: object())
    nothing = {"judge": {"missed_issues": [], "findings": []}}
    monkeypatch.setattr(mod, "call", lambda client, arm, *a, **k: {
        "cost": 0.0, "text": json.dumps(nothing.get(arm.name, []))})
    monkeypatch.setattr(sys, "argv", ["model_eval.py", "--sync", "--n", "1", "--arms", arms, "--compare", compare, *flags])
    assert mod.main() == 0


def test_a_run_that_judges_its_own_model_says_so_before_spending_and_in_its_results(tmp_path: Path, monkeypatch,
                                                                                    capsys) -> None:
    """pack-ai-code-auditor-0d77fa5798: Opus judges and matches, and ``opus-medium`` is an arm. Only runs where that
    happens are marked, so the mark means something."""
    mod = _load_eval(monkeypatch)
    _run_eval(mod, tmp_path, monkeypatch, "haiku-v2,opus-medium", "opus-medium:haiku-v2", "--dry-run")
    err = capsys.readouterr().err
    assert "SELF-JUDGED: opus-medium" in err and "the verdict may favour it" in err and "matcher" not in err

    _run_eval(mod, tmp_path / "compared", monkeypatch, "haiku-v2,opus-medium", "opus-medium:haiku-v2")
    [run_dir] = (tmp_path / "compared" / "reports" / "model_eval").iterdir()
    assert "**SELF-JUDGED: opus-medium" in (run_dir / "summary.md").read_text()
    [line] = json.loads((run_dir / pg.GATE_NAME).read_text())["self_judged"]
    assert "the verdict may favour it" in line
    assert pg.main([str(run_dir)]) in (0, 1)  # deciding again keeps the mark
    assert json.loads((run_dir / pg.GATE_NAME).read_text())["self_judged"] == [line]

    _run_eval(mod, tmp_path / "pooled", monkeypatch, "haiku-v2,haiku-v3,opus-medium", "haiku-v2:haiku-v3")
    [run_dir] = (tmp_path / "pooled" / "reports" / "model_eval").iterdir()
    [line] = json.loads((run_dir / pg.GATE_NAME).read_text())["self_judged"]
    assert "pool" in line and "verdict" not in line

    capsys.readouterr()
    _run_eval(mod, tmp_path / "clean", monkeypatch, "haiku-v2,haiku-v3", "haiku-v2:haiku-v3")
    [run_dir] = (tmp_path / "clean" / "reports" / "model_eval").iterdir()
    assert "SELF-JUDGED" not in capsys.readouterr().err + (run_dir / "summary.md").read_text()
    assert json.loads((run_dir / pg.GATE_NAME).read_text())["self_judged"] == []
