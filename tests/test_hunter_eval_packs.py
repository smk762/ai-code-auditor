"""Hunter-eval pack fixes. A finding path is model output and must not reach read_file unconfined."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SRC = Path(__file__).resolve().parents[1]


class _OpenReader:
    """An open reader that doesn't confine."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def read_file(self, path: str, start: int | None = None, end: int | None = None) -> SimpleNamespace:
        self.calls.append(path)
        return SimpleNamespace(text=f"HOSTFILE:{path}")


@pytest.mark.parametrize("bad", [
    "/etc/passwd",
    "../../.ssh/id_rsa",
    "a/../../secret",
    "foo/../../../etc/passwd",
    "foo/./../../etc/passwd",
    "~/id_rsa",
    "\\etc\\shadow",
    "..\\..\\.ssh\\id_rsa",
    "C:/Windows/secret",
    "C:\\Users\\secret",
    ":(top)etc/passwd",
    "a\x00b",
])
def test_cited_code_does_not_read_a_finding_path_outside_the_repo(bad: str) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    reader = _OpenReader()
    out = he.cited_code(reader, [{"file": bad, "line": 1}, {"file": "./src//pkg/./mod.py", "line": 4}])
    assert reader.calls == ["src/pkg/mod.py"]
    assert f"HOSTFILE:{bad}" not in out
    assert "HOSTFILE:src/pkg/mod.py" in out
    assert "not readable" in out


def test_ledger_measures_falls_back_when_opening_the_ledger_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    db = tmp_path / "spend.db"
    db.touch()

    def fail_connect(*args: object, **kwargs: object) -> None:
        raise he.sqlite3.OperationalError("ledger disappeared")

    monkeypatch.setattr(he.sqlite3, "connect", fail_connect)
    assert he.ledger_measures(db, model="m", judge_model="j") == (None, [], [])


def test_a_run_is_priced_from_its_own_models_earlier_costs(tmp_path: Path) -> None:
    from auditor.spend_ledger import SpendLedger

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    db = tmp_path / "spend.db"
    ledger = SpendLedger(db)
    turns = [ledger.record("hunter_loop", "anthropic/claude-sonnet-5-5", 10_000, 1000, note="hunter_eval:r1:loop:t1")
             for _ in range(2)]
    dear = ledger.record("hunter_loop", "claude-opus-5-5", 10_000, 1000, note="hunter_eval:r2:loop:t1")
    judge = ledger.record("eval", "claude-opus-5-5", 5000, 500, note="hunter_eval:r1 judge")
    ledger.record("eval", "claude-sonnet-5-5", 5000, 500, note="hunter_eval:r0 judge")

    def measures(model: str, judge_model: str = "claude-opus-5-5") -> tuple[list[float], list[float]]:
        return he.ledger_measures(db, model=model, judge_model=judge_model)[1:]

    assert measures("claude-sonnet-5-5") == ([pytest.approx(sum(turns))], [pytest.approx(judge)])
    assert measures("anthropic/claude-opus-5-5")[0] == [pytest.approx(dear)]
    assert measures("claude-opus-5-6", "claude-opus-5-6") == ([], [])  # never run: the estimate says "assumed"


def test_run_spent_does_not_count_other_runs_sharing_an_id_prefix(tmp_path: Path) -> None:
    from auditor.spend_ledger import SpendLedger

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    db = tmp_path / "spend.db"
    ledger = SpendLedger(db)
    arm_usd = ledger.record("hunter_loop", "claude-sonnet-5-5", 10000, 1000, note="hunter_eval:r1:single:t1")
    judge_usd = ledger.record("eval", "claude-opus-5-5", 5000, 500, note="hunter_eval:r1 judge")
    other1 = ledger.record("hunter_loop", "claude-sonnet-5-5", 50000, 5000, note="hunter_eval:r10:single:t1")
    other2 = ledger.record("eval", "claude-opus-5-5", 20000, 2000, note="hunter_eval:r1a judge")
    assert arm_usd > 0 and judge_usd > 0 and other1 > 0 and other2 > 0
    assert he.run_spent(db, 0.0, "r1") == pytest.approx(arm_usd + judge_usd)


def test_scanner_hits_raises_when_expected_sarif_files_are_missing(tmp_path: Path) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    (tmp_path / "demo").mkdir()
    with pytest.raises(FileNotFoundError, match="semgrep"):
        he.scanner_hits("demo", tmp_path)


def test_judge_and_summarize_writes_judgements_in_task_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import time

    import hunter_eval as he

    from conductor.missions import WorkerTask

    tasks = [
        WorkerTask(id="t3", mission="bughunt", title="t3", repo="r", repo_path="p", prompt="x"),
        WorkerTask(id="t1", mission="bughunt", title="t1", repo="r", repo_path="p", prompt="x"),
        WorkerTask(id="t2", mission="bughunt", title="t2", repo="r", repo_path="p", prompt="x"),
    ]
    rows = [
        {"task_id": "t3", "arm": "single", "findings": []},
        {"task_id": "t1", "arm": "single", "findings": []},
        {"task_id": "t2", "arm": "single", "findings": []},
    ]

    monkeypatch.setattr(he, "run_spent", lambda db, since, run_id: 0.0)
    def fake_judge_task(client, task, bt, seed):
        if task.id == "t3":
            time.sleep(0.05)
        elif task.id == "t1":
            time.sleep(0.01)
        return {"judgement": "ok", "labels": {}}
    monkeypatch.setattr(he, "judge_task", fake_judge_task)

    class DummyStats:
        @staticmethod
        def summarize(r, j):
            return {"runs": 1}

    monkeypatch.setattr(he, "stats", DummyStats)

    out = tmp_path / "out"
    out.mkdir()
    db = tmp_path / "spend.db"

    he.judge_and_summarize(SimpleNamespace(model="m", effort="e", seed=1, max_usd=10.0, concurrency=3), None, tasks, rows, out, db, "r1", 0.0)

    lines = (out / "judgements.jsonl").read_text(encoding="utf-8").splitlines()
    task_ids = [json.loads(line)["task_id"] for line in lines]
    assert task_ids == ["t3", "t1", "t2"]


def test_judge_budget_reservation_blocks_concurrent_overspend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import threading

    import hunter_eval as he

    from conductor.missions import WorkerTask

    tasks = [WorkerTask(id=f"t{i}", mission="bughunt", title=f"t{i}", repo="r", repo_path="p", prompt="x")
             for i in range(3)]
    rows = [{"task_id": t.id, "arm": "single", "findings": []} for t in tasks]
    calls = []
    in_ledger = []
    release = threading.Event()
    monkeypatch.setattr(he, "run_spent", lambda *args: sum(in_ledger))

    def fake_judge(*args):
        calls.append(args[1].id)
        release.wait(1)
        in_ledger.append(0.5)
        return {"labels": {}, "judgement": "ok"}

    monkeypatch.setattr(he, "judge_task", fake_judge)
    threading.Timer(0.05, release.set).start()
    monkeypatch.setattr(he, "stats", SimpleNamespace(summarize=lambda r, j: {}))
    out = tmp_path / "out"
    out.mkdir()

    he.judge_and_summarize(SimpleNamespace(model="m", effort="e", seed=1, max_usd=1.0, concurrency=3),
                           None, tasks, rows, out, tmp_path / "spend.db", "r1", 0.0)

    assert len(calls) == 1
    judged = [json.loads(line) for line in (out / "judgements.jsonl").read_text().splitlines()]
    assert sum(j.get("error") == "run reached --max-usd" for j in judged) == 2


def test_a_dry_run_never_prices_a_model_from_another_models_tasks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from auditor.hunter_eval_stats import MIN_MEASURED
    from auditor.spend_ledger import SpendLedger

    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    db = tmp_path / "spend.db"
    ledger = SpendLedger(db)
    for i in range(MIN_MEASURED):
        ledger.record("hunter_loop", "claude-sonnet-5-5", 10_000, 1000, note=f"hunter_eval:r1:loop:t{i}")
        ledger.record("eval", "claude-sonnet-5-5", 5000, 500, note=f"hunter_eval:r1:t{i} judge")
    monkeypatch.setattr(he, "eligible_repos", lambda: [("r", tmp_path)])
    monkeypatch.setattr(he, "build_tasks", lambda *_: [SimpleNamespace(mission="bughunt", repo="r")])

    assert he.main(["--dry-run", "--ledger", str(db), "--model", "claude-opus-5-6"]) == 0
    out = capsys.readouterr().out
    assert "(assumed" in next(line for line in out.splitlines() if line.strip().startswith("loop"))
    assert "(assumed" in next(line for line in out.splitlines() if line.strip().startswith("judge"))


def test_skipped_jobs_kept_in_raw_jsonl_and_judge_stats_exclude_unpaired(tmp_path: Path) -> None:
    sys.path.insert(0, str(SRC / "scripts"))
    import hunter_eval as he

    from auditor import hunter_eval_stats as stats
    from conductor.missions import WorkerTask

    tasks = [WorkerTask(id="t1", mission="bughunt", title="t1", repo="r", repo_path="p", prompt="x")]
    rows = [
        {"task_id": "t1", "repo": "r", "mission": "bughunt", "arm": "single", "status": "COMPLETED", "findings": [{"title": "f"}], "cost_usd": 0.1},
        {"task_id": "t1", "repo": "r", "mission": "bughunt", "arm": "loop", "status": "SKIPPED", "findings": [], "cost_usd": 0.0},
    ]

    res = he.judge_task(None, tasks[0], {"single": [{"title": "f"}]}, 1)
    assert res.get("skipped") is True

    summary = stats.summarize(rows, {"t1": res})
    assert summary["comparisons"]["bughunt"]["paired_tasks"] == 0
    assert summary["comparisons"]["bughunt"]["skipped_pairs"] == 1

