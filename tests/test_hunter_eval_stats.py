"""The hunter eval (#210): a report only, insufficient below 30 paired tasks, priced before it spends."""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest

from auditor import hunter_eval_stats as stats

SRC = Path(__file__).resolve().parents[1]


def _row(tid, mission, arm, findings, cost=0.1, **trace):
    return {"task_id": tid, "mission": mission, "arm": arm, "status": "COMPLETED", "findings": findings,
            "cost_usd": cost, "trace": trace}


def _judged(labels, verdicts):
    return {"labels": labels, "judgement": {"findings": [{"id": k, "verdict": v, "issue_key": key,
                                                          "true_severity": "LOW"} for k, (v, key) in verdicts.items()],
                                            "missed_issues": []}}


def test_metrics_per_mission_and_arm_and_issues_only_the_loop_found():
    f = {"file": "a.py", "line": 1, "title": "t"}
    rows = [_row("t1", "bughunt", "single", [f, f], cost=0.01),
            _row("t1", "bughunt", "loop", [f, f, f], cost=0.2, turns_used=5, tool_calls=7, budget_hit="turns")]
    judgements = {"t1": _judged({"F1": ["single", 0], "F2": ["single", 1], "F3": ["loop", 0], "F4": ["loop", 1],
                                 "F5": ["loop", 2]},
                                {"F1": ("false_positive", "fp"), "F2": ("real", "k1"), "F3": ("real", "k1"),
                                 "F4": ("real", "k2"), "F5": ("unclear", "k3")})}
    s = stats.summarize(rows, judgements)
    single, loop = s["arms"]["bughunt"]["single"], s["arms"]["bughunt"]["loop"]
    assert (single["real"], single["false_positive"], single["precision"]) == (1, 1, 0.5)
    assert (loop["real"], loop["false_positive"], loop["unclear"], loop["precision"]) == (2, 0, 1, 1.0)
    assert loop["real_per_usd"] == 10.0 and loop["turns_per_task"] == 5 and loop["tool_calls_per_task"] == 7
    assert loop["budget_hits"] == 1 and single["budget_hits"] == 0
    comp = s["comparisons"]["bughunt"]
    assert comp["loop_only_real"] == 1 and comp["single_only_real"] == 0


def test_below_the_minimum_sample_is_insufficient_and_has_no_delta():
    rows = [r for i in range(stats.MIN_TASKS - 1) for r in (_row(f"t{i}", "security", "single", []),
                                                            _row(f"t{i}", "security", "loop", []))]
    comp = stats.summarize(rows, {})["comparisons"]["security"]
    assert comp["verdict"] == "insufficient" and "precision_delta" not in comp
    rows += [_row("tz", "security", "single", []), _row("tz", "security", "loop", [])]
    assert stats.summarize(rows, {})["comparisons"]["security"]["verdict"] == "measured"


def test_an_unjudged_finding_counts_on_neither_side():
    rows = [_row("t1", "bughunt", "loop", [{"title": "x"}])]
    arm = stats.summarize(rows, {"t1": {"labels": {"F1": ["loop", 0]}, "judgement": None}})["arms"]["bughunt"]["loop"]
    assert arm["unjudged"] == 1 and arm["precision"] is None


def test_the_price_uses_the_ledgers_measured_single_shot_mean_and_says_what_it_assumes():
    p = stats.estimate(n_tasks=10, model="claude-sonnet-5-5", judge_model="claude-opus-5-5", max_turns=12,
                       max_tool_bytes=100_000, single_measured={"n": 103, "input_tokens": 379, "output_tokens": 656},
                       loop_measured=[], judge_measured=[])
    assert p["per_task"]["single"] == pytest.approx((379 * 2 + 656 * 10) / 1e6, abs=1e-4)
    assert "measured" in p["sources"]["single"] and "assumed" in p["sources"]["loop"]
    assert p["pessimistic_total"] > p["expected_total"] > 0
    measured = stats.estimate(n_tasks=10, model="claude-sonnet-5-5", judge_model="claude-opus-5-5", max_turns=12,
                              max_tool_bytes=100_000, single_measured=None, loop_measured=[0.5] * 5,
                              judge_measured=[0.1] * 5)
    assert measured["per_task"]["loop"] == 0.5 and "measured" in measured["sources"]["judge"]


# The auditor modules that may name the hunter eval: the module itself, the cost report (a report beside the ranks,
# never in them) and the secret screen's docstring (it lists the eval's judge among the screen's callers).
MAY_NAME_IT = {"hunter_eval_stats": "the module", "cost_efficiency": "a report", "secret_screen": "a docstring"}
_NAMES_IT = ("hunter_eval", "hunter-eval")
_READS_IT = ("hunter_eval_stats", "reports/hunter_eval", "import hunter_eval")


def _module_name(root: Path, path: Path) -> str:
    """Import name from the path relative to *root*. A top-level file stays its stem, so the allowlist still matches;
    a package ``__init__`` is the package, not a stem every package would share."""
    rel = path.relative_to(root).with_suffix("")
    parts = [part for part in rel.parts if part != "__init__"]
    return ".".join(parts) or rel.as_posix()


def _modules_naming_the_eval(root: Path) -> set[str]:
    return {_module_name(root, p) for p in root.rglob("*.py")
            if any(n in p.read_text(encoding="utf-8") for n in _NAMES_IT)}


def _modules_reading_the_eval(root: Path) -> set[str]:
    return {_module_name(root, p) for p in root.rglob("*.py")
            if any(n in p.read_text(encoding="utf-8") for n in _READS_IT)}


def test_nothing_that_resolves_closes_or_measures_packs_reads_it():
    naming = _modules_naming_the_eval(SRC / "auditor")
    # every module, nested ones included, so a new one is covered; the allowlist only shrinks
    assert naming - set(MAY_NAME_IT) == set(), \
        f"{sorted(naming - set(MAY_NAME_IT))} read the hunter eval: its results are a report, never evidence"
    assert set(MAY_NAME_IT) <= naming, f"drop {sorted(set(MAY_NAME_IT) - naming)} from MAY_NAME_IT"
    cli = (SRC / "cli.py").read_text(encoding="utf-8")
    assert "hunter_eval" not in cli and "hunter-eval" not in cli
    # the conductor may name the script, never read its results
    reading = _modules_reading_the_eval(SRC / "conductor")
    assert not reading, f"{sorted(reading)} read the hunter eval"


def test_nested_modules_that_name_or_read_the_eval_are_covered(tmp_path):
    """glob('*.py') never sees a subpackage, and a stem collides across packages. The scan walks with rglob and
    names each file from its path relative to the package, so a top-level stem still matches the allowlist."""
    auditor = tmp_path / "auditor"
    (auditor / "sub").mkdir(parents=True)
    (auditor / "hunter_eval_stats.py").write_text("the hunter-eval module\n", encoding="utf-8")
    (auditor / "quiet.py").write_text("unrelated\n", encoding="utf-8")
    (auditor / "sub" / "hidden.py").write_text("reads hunter_eval results\n", encoding="utf-8")
    (auditor / "sub" / "__init__.py").write_text("# hunter-eval\n", encoding="utf-8")
    assert _modules_naming_the_eval(auditor) == {"hunter_eval_stats", "sub.hidden", "sub"}

    conductor = tmp_path / "conductor"
    (conductor / "pkg").mkdir(parents=True)
    (conductor / "ok.py").write_text("the script is scripts/hunter_eval.py\n", encoding="utf-8")
    (conductor / "pkg" / "hidden.py").write_text("from reports/hunter_eval import x\n", encoding="utf-8")
    assert _modules_reading_the_eval(conductor) == {"pkg.hidden"}


def test_a_repo_named_twice_is_one_set_of_tasks(tmp_path, monkeypatch, capsys):
    # pack-ai-code-auditor-17e232b971: "--repos r1,r1" priced, ran and counted r1's paired tasks twice
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    d = tmp_path / "r1"
    d.mkdir()
    monkeypatch.setattr(he, "eligible_repos", lambda: [("r1", d)])
    monkeypatch.setattr(he, "scanner_hits", lambda repo, out: [])

    def no(*a, **k):
        raise AssertionError("a dry run calls nothing")
    monkeypatch.setattr(he, "run", no)
    assert he.main(["--dry-run", "--repos", "r1, r1", "--ledger", str(tmp_path / "spend.db")]) == 0
    assert "2 tasks (1 repos x bughunt, security)" in capsys.readouterr().out


def test_dry_run_prints_the_price_and_calls_nothing(tmp_path, monkeypatch, capsys):
    sys.path.insert(0, str(SRC / "scripts"))
    import anthropic
    import hunter_eval as he

    from conductor import hunter_loop, workers

    repos = []
    for name in ("r1", "r2"):
        d = tmp_path / name
        d.mkdir()
        repos.append((name, d))
    monkeypatch.setattr(he, "eligible_repos", lambda: repos)
    monkeypatch.setattr(he, "scanner_hits", lambda repo, out: [])
    led = tmp_path / "spend.db"
    con = sqlite3.connect(led)
    con.execute("CREATE TABLE spend (ts REAL, lane TEXT, model TEXT, input_tokens INT, output_tokens INT, "
                "cost_usd REAL, note TEXT)")
    con.executemany("INSERT INTO spend VALUES (0, 'conductor', 'claude-opus-5-5', ?, ?, 0.01, ?)",
                    [(300, 600, "bughunt:a"), (400, 700, "bughunt:b"), (9999, 9999, "invariants:c")])
    con.commit()
    con.close()

    def no(*a, **k):
        raise AssertionError("a dry run calls nothing")
    monkeypatch.setattr(anthropic, "Anthropic", no)
    monkeypatch.setattr(hunter_loop, "run_tool_loop", no)
    monkeypatch.setattr(workers, "run_worker", no)
    monkeypatch.setattr(he, "run", no)
    assert he.main(["--dry-run", "--ledger", str(led), "--out", str(tmp_path / "o")]) == 0
    out = capsys.readouterr().out
    assert "4 tasks (2 repos x bughunt, security)" in out and "expected total $" in out
    assert "mean of 2 conductor bughunt calls (350 in / 650 out tokens)" in out
    assert "insufficient" in out and not (tmp_path / "o").exists()
    assert he.main(["--ledger", str(led)]) == 2, "spending needs --yes"


def test_a_dry_run_of_a_rejudge_prints_the_judge_price_and_calls_nothing(tmp_path, monkeypatch, capsys):
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    def no(*a, **k):
        raise AssertionError("a dry run calls nothing")
    monkeypatch.setattr(he, "judge_and_summarize", no)
    monkeypatch.setattr("auditor.llm_client.anthropic_sdk_client", no)
    monkeypatch.setattr(he, "eligible_repos", lambda: [("r1", tmp_path)])
    (tmp_path / "raw.jsonl").write_text("\n".join(json.dumps(_row(tid, "bughunt", arm, []))
                                                  for tid in ("t1", "t2") for arm in ("single", "loop")))
    (tmp_path / "tasks.json").write_text(json.dumps([{"repo": "r1", "mission": "bughunt"}]))
    argv = ["--rejudge", str(tmp_path), "--ledger", str(tmp_path / "spend.db"), "--dry-run"]
    assert he.main([*argv, "--yes"]) == 0  # --yes with --dry-run still spends nothing
    out = capsys.readouterr().out
    assert "2 judge calls on" in out and re.search(r"expected total \$[0.]*[1-9]", out)


def test_the_judge_sees_the_cited_code_and_anonymised_findings_never_the_arm(tmp_path, monkeypatch):
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he
    import model_eval

    from tests.test_hunter_loop import CALC, make_repo

    repo = make_repo(tmp_path, {"calc.py": CALC})
    from conductor.missions import bughunt_task

    task = bughunt_task(repo="demo", repo_path=repo)
    seen = {}

    def fake_call(client, arm, content, max_tokens, schema=None):
        seen["prompt"] = content
        ids = re.findall(r"^\[(F\d+)\]", content, re.MULTILINE)
        return {"text": json.dumps({"findings": [{"id": i, "verdict": "real", "issue_key": "k",
                                                  "true_severity": "LOW"} for i in ids], "missed_issues": []}),
                "cost": 0.05}

    monkeypatch.setattr(model_eval, "call", fake_call)
    j = he.judge_task(None, task, {"single": [{"file": "nope.py", "line": 3, "title": "a"}],
                                   "loop": [{"file": "calc.py", "line": 5, "title": "b",
                                             "detail": "the bound is off by one"}]}, seed=1)
    assert sorted(map(tuple, j["labels"].values())) == [("loop", 0), ("single", 0)]
    p = seen["prompt"]
    assert "return age >= 18" in p and "nope.py" in p and "not readable" in p
    assert "detail: the bound is off by one" in p, "the judge sees every field a worker wrote"
    assert "single" not in p.split("=== FINDINGS")[1] and "loop" not in p.split("=== FINDINGS")[1]
    assert len(j["judgement"]["findings"]) == 2


def test_one_failing_job_keeps_every_other_rows_results(tmp_path, monkeypatch):
    """A job that raises becomes an ERROR row: raw.jsonl is written and the judge still runs on the rest."""
    import argparse

    sys.path.insert(0, str(SRC / "scripts"))
    import anthropic
    import hunter_eval as he

    from auditor import spend_ledger
    from conductor import hunter_loop, workers
    from conductor.missions import WorkerResult, bughunt_task

    tasks = [bughunt_task(repo=n, repo_path=tmp_path) for n in ("r1", "r2")]

    def single(task, **k):
        if task.repo == "r1":
            raise RuntimeError("api timeout")
        return WorkerResult(task_id=task.id, status="COMPLETED", summary="ok", findings=[{"title": "s"}])

    monkeypatch.setattr(anthropic, "Anthropic", lambda: None)
    monkeypatch.setattr(workers, "run_worker", single)
    monkeypatch.setattr(workers, "write_worker_handoff", lambda *a, **k: None)
    monkeypatch.setattr(hunter_loop, "run_tool_loop", lambda task, **k: WorkerResult(
        task_id=task.id, status="COMPLETED", summary="ok", findings=[{"title": "l"}]))
    monkeypatch.setattr(he, "run_spent", lambda *a: 0.0)
    monkeypatch.setattr(spend_ledger, "get_ledger", lambda: type("L", (), {"rows_since": lambda self, s: []})())
    judged = {}
    monkeypatch.setattr(he, "judge_and_summarize", lambda args, client, tasks, rows, *a: judged.update(rows=rows) or 0)
    args = argparse.Namespace(out=str(tmp_path / "o"), max_turns=2, max_tool_bytes=100, model="m", effort="low",
                              max_usd=10.0, concurrency=2)
    assert he.run(args, tasks, tmp_path / "spend.db") == 0
    raw = [json.loads(x) for x in (tmp_path / "o" / "raw.jsonl").read_text().splitlines()]
    assert len(raw) == len(judged["rows"]) == 4
    err = [r for r in raw if r["status"] == "ERROR"]
    assert len(err) == 1 and err[0]["repo"] == "r1" and err[0]["arm"] == "single"
    assert "api timeout" in err[0]["summary"] and err[0]["findings"] == []


def test_the_deltas_cover_only_tasks_both_arms_ran():
    # pack-ai-code-auditor-de631f8710: a task only the single arm ran (the loop failed) moved the single arm's
    # rates, so the delta mixed the task sets into the arm effect.
    f = {"title": "t"}
    n = stats.MIN_TASKS
    rows = [r for i in range(n) for r in (_row(f"t{i}", "bughunt", "single", [f]), _row(f"t{i}", "bughunt", "loop", [f]))]
    judgements = {f"t{i}": _judged({"A": ["single", 0], "B": ["loop", 0]}, {"A": ("real", f"k{i}"), "B": ("real", f"k{i}")})
                  for i in range(n)}
    rows += [_row(f"x{i}", "bughunt", "single", [f]) for i in range(n)]  # single-only, all false positives
    judgements |= {f"x{i}": _judged({"A": ["single", 0]}, {"A": ("false_positive", "fp")}) for i in range(n)}
    s = stats.summarize(rows, judgements)
    assert s["arms"]["bughunt"]["single"]["precision"] == 0.5  # the per-arm view still reports every row
    comp = s["comparisons"]["bughunt"]
    assert comp["paired_tasks"] == n
    assert comp["precision_delta"] == 0.0 and comp["real_per_task_delta"] == 0.0 and comp["usd_per_real_ratio"] == 1.0


def test_one_failing_judge_call_keeps_every_other_judgement_and_the_summary(tmp_path, monkeypatch):
    import argparse

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    from auditor import spend_ledger
    from conductor.missions import bughunt_task

    tasks = [bughunt_task(repo=n, repo_path=tmp_path) for n in ("r1", "r2")]
    rows = [_row(t.id, "bughunt", arm, [{"title": f"{arm} {t.repo}"}]) for t in tasks for arm in stats.ARMS]

    def judge_task(client, task, by_arm, seed):
        if task.repo == "r1":
            raise RuntimeError("repo unreadable")
        return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.2, "error": ""}

    monkeypatch.setattr(he, "judge_task", judge_task)
    monkeypatch.setattr(he, "run_spent", lambda *a: 0.0)
    monkeypatch.setattr(spend_ledger, "spent_matching", lambda **k: 0.0)
    args = argparse.Namespace(max_usd=10.0, concurrency=2, seed=1, model="m", effort="low")
    out = tmp_path / "o"
    out.mkdir()
    assert he.judge_and_summarize(args, None, tasks, rows, out, tmp_path / "spend.db", "run1", 0.0) == 0
    judged = {j["task_id"]: j for j in map(json.loads, (out / "judgements.jsonl").read_text().splitlines())}
    assert set(judged) == {t.id for t in tasks}
    assert "repo unreadable" in judged[tasks[0].id]["error"] and judged[tasks[1].id]["cost"] == 0.2
    summary = json.loads((out / "summary.json").read_text())
    assert summary["run"]["judge_errors"] == 1 and summary["run"]["judge_usd"] == 0.2


def test_a_ledger_read_error_keeps_every_other_judgement_and_the_summary(tmp_path, monkeypatch):
    # pack-ai-code-auditor-0db2f152eb: the --max-usd read is inside the per-task guard
    import argparse

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    from auditor import spend_ledger
    from conductor.missions import bughunt_task

    tasks = [bughunt_task(repo=n, repo_path=tmp_path) for n in ("r1", "r2")]
    rows = [_row(t.id, "bughunt", arm, [{"title": f"{arm} {t.repo}"}]) for t in tasks for arm in stats.ARMS]
    calls = []

    def run_spent(*a):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return 0.0

    monkeypatch.setattr(he, "judge_task", lambda client, task, by_arm, seed: {
        "labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.2, "error": ""})
    monkeypatch.setattr(he, "run_spent", run_spent)
    monkeypatch.setattr(spend_ledger, "spent_matching", lambda **k: 0.0)
    args = argparse.Namespace(max_usd=10.0, concurrency=1, seed=1, model="m", effort="low")
    out = tmp_path / "o"
    out.mkdir()
    assert he.judge_and_summarize(args, None, tasks, rows, out, tmp_path / "spend.db", "run1", 0.0) == 0
    judged = [json.loads(line) for line in (out / "judgements.jsonl").read_text().splitlines()]
    assert len(judged) == 2 and sum("database is locked" in (j.get("error") or "") for j in judged) == 1
    assert (out / "summary.json").exists()


def test_a_task_with_no_rows_is_judged_as_skipped_not_dropped(tmp_path, monkeypatch):
    # pack-ai-code-auditor-77486cd596: the judging loop ran over by_task, so a task whose rows were all
    # filtered out (both arms SKIPPED by --max-usd) had no judgement and no error: it just vanished
    import argparse

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    from auditor import spend_ledger
    from conductor.missions import bughunt_task

    tasks = [bughunt_task(repo=n, repo_path=tmp_path) for n in ("r1", "r2")]
    rows = [_row(tasks[0].id, "bughunt", arm, [{"title": f"{arm} r1"}]) for arm in stats.ARMS]
    seen = []

    def judge_task(client, task, by_arm, seed):
        seen.append(task.id)
        if not by_arm:  # what the real judge_task returns when a task has no findings to judge
            return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.0, "skipped": True}
        return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": 0.2, "error": ""}

    monkeypatch.setattr(he, "judge_task", judge_task)
    monkeypatch.setattr(he, "run_spent", lambda *a: 0.0)
    monkeypatch.setattr(spend_ledger, "spent_matching", lambda **k: 0.0)
    args = argparse.Namespace(max_usd=10.0, concurrency=2, seed=1, model="m", effort="low")
    out = tmp_path / "o"
    out.mkdir()
    assert he.judge_and_summarize(args, None, tasks, rows, out, tmp_path / "spend.db", "run1", 0.0) == 0
    judged = {j["task_id"]: j for j in map(json.loads, (out / "judgements.jsonl").read_text().splitlines())}
    assert set(judged) == {t.id for t in tasks}
    assert judged[tasks[1].id]["skipped"] is True and not judged[tasks[1].id].get("error")
    assert sorted(seen) == sorted(t.id for t in tasks)  # both tasks reach the judge; the rowless one costs nothing
    summary = json.loads((out / "summary.json").read_text())
    assert summary["run"]["tasks"] == 2 and summary["run"]["tasks_skipped"] == 1
    assert summary["run"]["judge_errors"] == 0 and summary["run"]["judge_usd"] == 0.2


@pytest.mark.parametrize(("cost", "max_usd", "count", "judged"), [(0.05, 5.0, 16, 16), (0.5, 1.5, 8, 2)])
def test_a_task_waits_for_a_reservation_and_only_real_spend_skips_it(
    tmp_path, monkeypatch, cost, max_usd, count, judged
):
    # pack-ai-code-auditor-3dc8fa9544: the reservations of calls in flight skipped every task still queued
    import argparse
    import time

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    from auditor import spend_ledger
    from conductor.missions import bughunt_task

    tasks = [bughunt_task(repo=f"r{n}", repo_path=tmp_path) for n in range(count)]
    rows = [_row(t.id, "bughunt", arm, [{"title": f"{arm} {t.repo}"}]) for t in tasks for arm in stats.ARMS]
    spent: list[float] = []

    def judge_task(client, task, by_arm, seed):
        time.sleep(0.05)  # in flight while the other workers ask
        spent.append(cost)
        return {"labels": {}, "judgement": {"findings": [], "missed_issues": []}, "cost": cost, "error": ""}

    monkeypatch.setattr(he, "judge_task", judge_task)
    monkeypatch.setattr(he, "run_spent", lambda *a: sum(spent))
    monkeypatch.setattr(spend_ledger, "spent_matching", lambda **k: 0.0)
    args = argparse.Namespace(max_usd=max_usd, concurrency=count, seed=1, model="m", effort="low")
    out = tmp_path / "o"
    out.mkdir()
    assert he.judge_and_summarize(args, None, tasks, rows, out, tmp_path / "spend.db", "run1", 0.0) == 0
    got = [json.loads(line) for line in (out / "judgements.jsonl").read_text().splitlines()]
    assert len(spent) == judged
    assert sum(j.get("error") == "run reached --max-usd" for j in got) == len(tasks) - judged
