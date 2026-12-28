"""The fixer eval's numbers (#167): paired interval or insufficient, noise floor, price, report-only."""
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from auditor import fixer_eval_stats as st

SRC = Path(__file__).resolve().parents[1]


def rows(n, *, a1, a0=lambda i, r: False, fixer="f:m"):
    out = []
    for i in range(n):
        for rep in (0, 1):
            out.append({"pack_id": f"pack-r-{i}", "arm": "A0", "rep": rep, "fixer": fixer, "correct": a0(i, rep)})
            out.append({"pack_id": f"pack-r-{i}", "arm": "A1", "rep": rep, "fixer": fixer, "correct": a1(i, rep)})
    return out


def test_below_the_minimum_sample_is_insufficient_and_has_no_interval():
    res = st.analyze(rows(st.MIN_TASKS - 1, a1=lambda i, r: True))
    [cmp] = res["comparisons"]
    assert cmp["verdict"] == "insufficient" and "interval" not in cmp and cmp["n"] == st.MIN_TASKS - 1


def test_at_the_minimum_a_paired_interval_and_a_verdict():
    res = st.analyze(rows(st.MIN_TASKS, a1=lambda i, r: i % 3 != 0))
    [cmp] = res["comparisons"]
    assert cmp["verdict"] == "f:m/A1 better" and cmp["interval"][0] > 0 and cmp["mean_diff"] == pytest.approx(0.667, 0.01)
    assert st.analyze(rows(st.MIN_TASKS, a1=lambda i, r: i % 3 != 0))["comparisons"] == res["comparisons"]  # seeded
    same = st.analyze(rows(st.MIN_TASKS, a1=lambda i, r: i % 2 == 0, a0=lambda i, r: i % 2 == 1))
    assert same["comparisons"][0]["verdict"] == "no difference shown"


def test_no_paired_tasks_is_insufficient_even_with_no_floor():
    assert st.paired({}, {"t": 1.0}, label_a="a", label_b="b", min_tasks=0)["verdict"] == "insufficient"


def test_a_torn_last_line_is_skipped_and_the_other_runs_still_load(tmp_path):
    log = tmp_path / "results.jsonl"
    log.write_text(json.dumps({"run": "r1"}) + "\n" + json.dumps({"run": "r2"}) + "\n" + '{"run": "r3", "corr')
    assert [r["run"] for r in st.load(log)] == ["r1", "r2"]


def test_two_runs_of_one_fixer_give_the_noise_floor():
    res = st.analyze(rows(st.MIN_TASKS, a1=lambda i, r: r == 0 or i % 2 == 0))
    a1 = next(n for n in res["noise_floor"] if n["a"] == "f:m/A1/rep1")
    assert a1["flip_rate"] == 0.5 and a1["mean_diff"] == -0.5 and a1["verdict"] == "f:m/A1/rep0 better"
    a0 = next(n for n in res["noise_floor"] if n["a"] == "f:m/A0/rep1")
    assert a0["flip_rate"] == 0 and a0["interval"] == [0, 0]


def test_per_task_outcomes_and_unjudged_runs_count_on_neither_side():
    r = rows(2, a1=lambda i, rep: True)
    r[1]["correct"] = None  # pack-r-0 A1 rep 0
    res = st.analyze(r, min_tasks=1)
    assert res["unjudged"] == 1
    t0 = next(t for t in res["tasks"] if t["pack_id"] == "pack-r-0")
    assert t0["outcomes"]["f:m"] == {"A0": [False, False], "A1": [True]} and t0["repo"] == "r"


def test_two_fixers_are_compared_per_arm_on_the_same_tasks():
    res = st.analyze(rows(3, a1=lambda i, r: True, fixer="a:x") + rows(2, a1=lambda i, r: False, fixer="b:y"),
                     min_tasks=1)
    cross = [c for c in res["comparisons"] if (c["a"], c["b"]) == ("b:y/A1", "a:x/A1")]
    assert cross and cross[0]["n"] == 2 and cross[0]["mean_diff"] == -1


def test_the_pilots_rows_name_their_fixer_by_model_and_effort():
    assert st.fixer_of({"model": "claude-opus-5-5", "effort": "medium"}) == "claude-opus-5-5:medium"


def test_price_rows():
    [r] = st.price(30, fixers={"m": 0.15}, high={"m": 0.25}, run_cap=1.5)
    assert r == {"fixer": "m", "tasks": 30, "runs": 120, "usd_per_run": 0.15, "expected_usd": 18.0, "high_usd": 30.0,
                 "cap_bound_usd": 180.0}
    assert st.pilot_costs([("r1", 0.1), ("r1", 0.05), ("x", 9.0), ("r2", 0.2)], {"r1", "r2"}) == [0.15000000000000002, 0.2]


def test_a_json_line_that_isnt_an_object_is_skipped(tmp_path):
    """load promises dicts: a stray scalar or list line is skipped like a torn one (#0d406dc470)."""
    log = tmp_path / "results.jsonl"
    log.write_text(json.dumps({"run": "r1"}) + "\n1\n[2]\n\"s\"\n" + json.dumps({"run": "r2"}) + "\n")
    assert [r["run"] for r in st.load(log)] == ["r1", "r2"]


def test_a_row_without_repo_takes_it_from_a_hyphenated_pack_id():
    """``pack-<repo>-<hash>`` with a hyphenated repo, or an id with no hyphen, never raises or truncates
    (#d3bef1319a, #4e66e5ddef)."""
    r = [{"pack_id": "pack-ai-code-auditor-0123abcd", "arm": "A0", "rep": 0, "fixer": "f", "correct": True},
         {"pack_id": "odd", "arm": "A0", "rep": 0, "fixer": "f", "correct": True}]
    res = st.analyze(r, min_tasks=1)
    assert {t["pack_id"]: t["repo"] for t in res["tasks"]} == {"pack-ai-code-auditor-0123abcd": "ai-code-auditor",
                                                               "odd": ""}


def test_a_high_case_missing_a_fixer_is_none_not_its_expected_cost():
    """A fixer *high* doesn't name has no high case, so ``high_usd`` is None rather than its expected cost,
    which would read as a real worst case (#b20107da06)."""
    got = st.price(10, fixers={"a": 0.1, "b": 0.2}, high={"a": 0.3}, run_cap=1.0)
    assert [(r["fixer"], r["high_usd"]) for r in got] == [("a", 12.0), ("b", None)]
    assert [r["high_usd"] for r in st.price(10, fixers={"a": 0.1, "b": 0.2}, run_cap=1.0)] == [None, None]


def test_a_high_case_missing_a_fixer_falls_back_to_its_expected_cost():
    """A partial *high* mapping prices the fixers it lacks at their expected cost (#b20107da06)."""
    got = st.price(10, fixers={"a": 0.1, "b": 0.2}, high={"a": 0.3}, run_cap=1.0)
    assert [(r["fixer"], r["high_usd"]) for r in got] == [("a", 12.0), ("b", None)]


def test_dry_run_prints_the_price_and_calls_nothing(tmp_path, monkeypatch, capsys):
    sys.path.insert(0, str(SRC / "scripts"))
    import fixer_eval_run as fr

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "r.json").write_text(json.dumps({"tasks": [
        {"pack_id": f"pack-r-{i}", "repo": "r", "base_sha": "a" * 40, "path": "x.py", "severity": "HIGH",
         "tests": ["t.py::t"], "verdict": "admitted"} for i in range(40)]}))
    (tmp_path / "led").mkdir()
    con = sqlite3.connect(tmp_path / "led" / "llm_spend.db")
    con.execute("CREATE TABLE spend (lane TEXT, note TEXT, cost_usd REAL)")
    con.executemany("INSERT INTO spend VALUES (?,?,?)", [("fixer_eval", "p-1", 0.1), ("fixer_eval", "p-2", 0.2),
                                                        ("audit", "p-1", 5.0)])
    con.commit()
    con.close()
    (tmp_path / "pilot.jsonl").write_text('{"run": "p-1"}\n{"run": "p-2"}\n')

    def no(*a, **k):
        raise AssertionError("a dry run starts nothing")
    monkeypatch.setattr(subprocess, "run", no)
    monkeypatch.setattr(subprocess, "Popen", no)
    monkeypatch.setattr(fr, "attempt", no)
    fr.main(["--tasks", str(tasks), "--out", str(tmp_path / "o"), "--claude", "/bin/true", "--ledger",
             str(tmp_path / "led"), "--pilot", str(tmp_path / "pilot.jsonl"), "--dry-run",
             "--fixers", "claude-opus-5-5:medium,claude-sonnet-5-5:medium"])
    out = capsys.readouterr().out
    assert "mean 0.150" in out and not (tmp_path / "o").exists()
    full = [ln.split() for ln in out.splitlines() if ln.startswith("full")]
    assert [(r[1], r[2], r[3], r[5]) for r in full] == [("claude-opus-5-5:medium", "40", "160", "24.00"),
                                                        ("claude-sonnet-5-5:medium", "40", "160", "12.00")]
    assert any(ln.startswith(f"min ({st.MIN_TASKS})") for ln in out.splitlines())
    fr.main(["--tasks", str(tasks), "--out", str(tmp_path / "o"), "--claude", "/bin/true", "--ledger",
             str(tmp_path / "led"), "--pilot", str(tmp_path / "pilot.jsonl")])
    assert "pass --yes" in capsys.readouterr().out  # without --yes nothing runs either


def test_nothing_that_resolves_closes_or_measures_packs_reads_it():
    root = SRC / "auditor"
    # These modules implement or account for the eval itself; references there are
    # intentional.  Every other auditor module is part of the guard by default.
    allowed = {
        "action_record.py", "fixer_eval.py", "fixer_eval_stats.py", "fixer_proxy.py", "fixer_quality.py",
        "limits.py", "secret_screen.py", "spend_forecast.py", "spend_ledger.py", "watchdog.py",
    }
    modules = sorted(root.rglob("*.py")) + [SRC / "cli.py"]
    for path in modules:
        if path.parent == root and path.name in allowed:
            continue
        src = path.read_text(encoding="utf-8")
        for name in ("fixer_eval", "fixer_proxy", "fixer_quality", "fixer-eval"):
            assert name not in src, f"{path.relative_to(SRC)} reads the fixer eval: its results are a report, never evidence"


def test_a_deeply_nested_json_line_is_skipped_and_the_other_runs_still_load(tmp_path):
    # pack-ai-code-auditor-2e8dfe6273: json.loads raises RecursionError on a pathologically nested line,
    # which the (UnicodeDecodeError, JSONDecodeError) handler let out, so one line lost every run.
    log = tmp_path / "results.jsonl"
    deep = b"[" * 200_000  # same depth as tests/test_merge_state.py: RecursionError, not JSONDecodeError
    log.write_bytes(json.dumps({"run": "r1"}).encode() + b"\n" + deep + b"\n"
                    + json.dumps({"run": "r2"}).encode() + b"\n")
    assert [r["run"] for r in st.load(log)] == ["r1", "r2"]


def test_a_line_torn_inside_a_character_costs_that_line_only(tmp_path):
    # pack-ai-code-auditor-420b3487bd: the whole file was decoded at once, so a tail cut mid-character (or one
    # stray byte anywhere) raised UnicodeDecodeError and lost every run
    log = tmp_path / "results.jsonl"
    rows_ = [json.dumps({"run": "r1", "note": "caf\u00e9 \u2028 next"}, ensure_ascii=False).encode(),
             b'{"run": "bad \xff byte"}', json.dumps({"run": "r2"}).encode(),
             '{"run": "r3", "note": "caf\u00e9'.encode()[:-1]]
    log.write_bytes(b"\n".join(rows_))
    assert [r["run"] for r in st.load(log)] == ["r1", "r2"]


def _q(lines, **kw):
    return {"code_added": lines, "code_removed": 0, "test_added": 3, "test_removed": 0, "files": 1, "off_target": 0,
            "vs_reference": lines / 2, "new_workarounds": 0, "new_cycles": 0, "new_private_imports": 0, **kw}


def test_quality_is_its_own_axis_over_correct_runs_and_leaves_correctness_alone():
    """#675: the same correctness, different upkeep. Quality reads only correct runs, is insufficient below
    the floor, and adding it changes no correctness comparison."""
    r = rows(st.MIN_TASKS, a1=lambda i, rep: True, a0=lambda i, rep: True)
    plain = st.analyze([{k: v for k, v in x.items()} for x in r])
    for x in r:
        x["quality"] = _q(40 if x["arm"] == "A0" else 4 + x["rep"], off_target=int(x["arm"] == "A0"))
    r.append({"pack_id": "pack-r-wrong", "arm": "A1", "rep": 0, "fixer": "f:m", "correct": False,
              "quality": _q(10_000, new_cycles=9)})
    res = st.analyze(r)
    assert res["comparisons"] == plain["comparisons"]
    sides = {s["side"]: s for s in res["quality"]["sides"]}
    assert sides["f:m/A1"]["median_code_lines"] == 4.5 and sides["f:m/A1"]["new_cycles"] == 0
    assert sides["f:m/A0"]["off_target_share"] == 1.0
    [cmp] = res["quality"]["comparisons"]
    assert cmp["verdict"] == "f:m/A1 fewer lines" and cmp["interval"][1] < 0
    few = st.analyze(r, min_tasks=st.MIN_TASKS + 5)["quality"]
    assert all(s["verdict"] == "insufficient" and "median_code_lines" not in s for s in few["sides"])
    assert few["comparisons"][0]["verdict"] == "insufficient"


def test_an_unknown_off_target_count_is_not_compared_and_never_crashes_the_side():
    """A quality block with no off_target count (or None, the structure-unknown case) counts as unknown:
    the side still reports, its share is over the runs that know, and it is None when none do."""
    r = rows(st.MIN_TASKS, a1=lambda i, rep: True, a0=lambda i, rep: True)
    for x in r:
        x["quality"] = _q(10, off_target=None if x["arm"] == "A0" else 2)
    sides = {s["side"]: s for s in st.analyze(r)["quality"]["sides"]}
    assert sides["f:m/A1"]["off_target_share"] == 1.0
    assert sides["f:m/A0"]["off_target_share"] is None
    for x in r:
        x["quality"] = _q(10)
        x["quality"].pop("off_target")
    sides = {s["side"]: s for s in st.analyze(r)["quality"]["sides"]}
    assert sides["f:m/A1"]["off_target_share"] is None


def test_a_pack_a_session_failed_on_first_is_the_hard_group_and_the_rest_are_not(tmp_path):
    runs = [{"pick": {"id": "pack-r-0"}, "is_error": True, "status_after": "open"},
            {"pick": {"id": "pack-r-1"}, "is_error": "False", "status_after": "unverified"},
            {"pick": {"id": "pack-r-2"}, "is_error": "False", "status_after": "resolved"},
            {"pick": {"id": "pack-r-3"}, "is_error": False, "status_after": "open"},
            {"note": "no pick"}]
    assert st.failed_first(runs) == {"pack-r-0", "pack-r-1", "pack-r-3"}
    day = tmp_path / "2026-12-20.jsonl"
    day.write_text("\n".join([*map(json.dumps, runs), "{torn", "[1]"]), encoding="utf-8")
    (tmp_path / "ci-2026-12-20.jsonl").write_text(json.dumps(runs[2] | {"is_error": True}), encoding="utf-8")
    assert st.failed_first_from(tmp_path) == {"pack-r-0", "pack-r-1", "pack-r-3"}


def test_the_hard_tasks_get_their_own_comparison_and_floor():
    # the tasks every fixer solves are the easy ones: only the 35 hard ones separate the arms
    data = rows(60, a1=lambda i, r: i < 30 or i >= 55, a0=lambda i, r: i >= 55)
    hard = {f"pack-r-{i}" for i in range(25, 60)}
    out = st.analyze(data, hard=hard)
    assert out["hard"]["tasks"] == 35 and out["hard"]["comparisons"][0]["n"] == 35
    assert out["hard"]["comparisons"][0]["verdict"] != "insufficient" and out["hard"]["noise_floor"]
    assert "hard" not in st.analyze(data)
    few = st.analyze(data, hard={"pack-r-3"})["hard"]
    assert few["tasks"] == 1 and few["comparisons"][0]["verdict"] == "insufficient"
    assert st.analyze(data, hard=set())["hard"]["tasks"] == 0
