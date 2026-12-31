"""The batch-cap metrics (scripts/landing_cap_metrics.py) read the queue's log and replay it. They decide nothing and
change no config, so these tests pin what they count and that the replay behaves as its docstring says."""
from __future__ import annotations

import importlib.util
import json
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("landing_cap_metrics", ROOT / "scripts" / "landing_cap_metrics.py")
metrics = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(metrics)


def _log(tmp_path: Path, rows: list[dict]) -> Path:
    path = tmp_path / "landing_queue.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_waits_split_at_the_first_build_that_carried_the_pr(tmp_path):
    rows = [
        {"event": "built", "batch": "b1", "at": "2026-12-30T10:10:00+00:00", "prs": [1, 2], "part": False},
        {"event": "red", "batch": "b1", "at": "2026-12-30T10:20:00+00:00", "prs": [1, 2]},
        {"event": "built", "batch": "b2", "at": "2026-12-30T10:21:00+00:00", "prs": [1], "part": True},
        {"event": "batch_landed", "batch": "b2", "at": "2026-12-30T10:30:00+00:00", "landed": [1], "prs": [1]},
        {"event": "landed", "pr": 1, "batch": "b2", "at": "2026-12-30T10:30:00+00:00",
         "approved_at": "2026-12-30T10:00:00Z", "minutes": 30.0},
    ]
    built, _ends, landed_rows = metrics.build_index(rows)
    summary, per_pr = metrics.waits_summary(built, landed_rows)
    assert per_pr[0]["approval_to_first_build"] == 10.0
    assert per_pr[0]["first_build_to_landed"] == 20.0
    assert summary["approval_to_landed"]["median"] == 30.0


def test_first_build_orders_by_parsed_time_not_raw_string():
    rows = [
        # 10:15 UTC expressed with a +02:00 offset sorts lexicographically after 10:20 UTC,
        # but chronologically comes 5 minutes earlier.
        {"event": "built", "batch": "b1", "at": "2026-12-30T12:15:00+02:00", "prs": [1], "part": False},
        {"event": "built", "batch": "b2", "at": "2026-12-30T10:20:00+00:00", "prs": [1], "part": False},
        {"event": "batch_landed", "batch": "b2", "at": "2026-12-30T10:30:00+00:00", "landed": [1], "prs": [1]},
        {"event": "landed", "pr": 1, "batch": "b2", "at": "2026-12-30T10:30:00+00:00",
         "approved_at": "2026-12-30T10:00:00Z", "minutes": 30.0},
    ]
    built, _ends, landed_rows = metrics.build_index(rows)
    _summary, per_pr = metrics.waits_summary(built, landed_rows)
    assert per_pr[0]["approval_to_first_build"] == 15.0
    assert per_pr[0]["first_build_to_landed"] == 15.0


def test_waits_clamp_first_build_within_tolerance_to_approval():
    rows = [
        {"event": "built", "batch": "b1", "at": "2026-12-30T09:59:30+00:00", "prs": [1], "part": False},
        {"event": "batch_landed", "batch": "b1", "at": "2026-12-30T10:10:00+00:00", "landed": [1], "prs": [1]},
        {"event": "landed", "pr": 1, "batch": "b1", "at": "2026-12-30T10:10:00+00:00",
         "approved_at": "2026-12-30T10:00:00Z", "minutes": 10.0},
    ]
    built, _ends, landed_rows = metrics.build_index(rows)
    summary, per_pr = metrics.waits_summary(built, landed_rows)
    assert per_pr[0]["approval_to_first_build"] == 0.0
    assert per_pr[0]["first_build_to_landed"] == 10.0
    assert summary["approval_to_first_build"]["median"] == 0.0


def test_a_burst_over_the_cap_needs_more_batches(tmp_path):
    rows = [{"event": "landed", "pr": n, "batch": f"b{n // 10}", "at": "2026-12-30T12:00:00+00:00",
             "approved_at": "2026-12-30T11:00:00Z", "minutes": 60.0} for n in range(25)]
    found = metrics.bursts(rows, gap_min=30, cap=10)
    assert len(found) == 1
    assert found[0]["prs"] == 25 and found[0]["cap_batches_needed"] == 3 and found[0]["over_cap"]


def test_a_bigger_cap_waits_less_when_nothing_goes_red():
    arrivals = [0.0] * 30  # one burst of 30 approved together
    small = metrics.replay(arrivals, cap=5, pr_red=0.0, batch_min=9.0, pass_min=3.0, rng=random.Random(1))
    big = metrics.replay(arrivals, cap=30, pr_red=0.0, batch_min=9.0, pass_min=3.0, rng=random.Random(1))
    assert len(small["waits"]) == len(big["waits"]) == 30
    assert sum(small["waits"]) / 30 > sum(big["waits"]) / 30
    assert small["batches"] == 6 and big["batches"] == 1


def test_a_red_batch_costs_bisection_time():
    arrivals = [0.0] * 8
    clean = metrics.replay(arrivals, cap=8, pr_red=0.0, batch_min=10.0, pass_min=3.0, rng=random.Random(0))
    # With pr_red=1 every batch of more than one PR goes red: 1 + ceil(log2 8) = 4 batch times.
    red = metrics.replay(arrivals, cap=8, pr_red=1.0, batch_min=10.0, pass_min=3.0, rng=random.Random(0))
    assert red["reds"] == 1
    assert max(red["waits"]) - max(clean["waits"]) == 30.0


def test_main_reads_a_log_and_appends_one_line(tmp_path):
    rows = [
        {"event": "built", "batch": "b1", "at": "2026-12-30T10:10:00+00:00", "prs": [1, 2, 3], "part": False},
        {"event": "batch_landed", "batch": "b1", "at": "2026-12-30T10:19:00+00:00", "landed": [1, 2, 3], "prs": [1, 2, 3]},
    ] + [{"event": "landed", "pr": n, "batch": "b1", "at": "2026-12-30T10:19:00+00:00",
          "approved_at": "2026-12-30T10:05:00Z", "minutes": 14.0} for n in (1, 2, 3)]
    log = _log(tmp_path, rows)
    out = tmp_path / "series.jsonl"
    assert metrics.main(["--log", str(log), "--cap", "10", "--append", str(out)]) == 0
    line = json.loads(out.read_text().splitlines()[0])
    assert line["landed_prs"] == 3 and line["cap_in_log"] == 10
    assert set(line["replay"]) == {f"p={p}/cap={c}" for p in metrics.PR_RED for c in metrics.CAPS}
