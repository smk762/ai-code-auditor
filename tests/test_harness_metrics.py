"""Manual harness-change metrics computed from the logs (auditor/harness_metrics.py)."""
from __future__ import annotations

import gzip
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from auditor import harness_changes as hc
from auditor import harness_metrics as hm

T0 = datetime(2026, 12, 10, tzinfo=UTC)
DAY = timedelta(days=1)
RATE = "manual:pack_loop_resolve_rate"


def _sessions(out: Path, start: datetime, n: int, resolved: int, **kw) -> None:
    d = out / "pack_loop"
    d.mkdir(parents=True, exist_ok=True)
    with (d / f"{start:%Y-%m-%d}.jsonl").open("a") as fh:
        for i in range(n):
            # over two and a half days, the resolved ones spread evenly
            hit = (i + 1) * resolved // n > i * resolved // n
            fh.write(json.dumps({"started_at": (start + i * timedelta(days=2.5) / n).isoformat(), "session_id": f"s{i}",
                                 "status_after": "resolved" if hit else "open", "cost_usd": 0.5,
                                 "billing": "api", **kw}) + "\n")


def _add(out: Path, **kw) -> dict:
    return hc.add(out, **{"component": "autonomy", "change": "x", "rationale": "a reason of twenty characters",
                          "metric": RATE, "better": "up", "expect": "better", "judge_days": 7, "now": T0,
                          "before": {"value": 0.5, "n": 40, "min_n": 30}, **kw})


def _last(out: Path) -> dict:
    return json.loads((out / hc.HISTORY_NAME).read_text().splitlines()[-1])


def test_a_change_is_judged_on_its_own_window(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    _sessions(tmp_path, T0 + 9 * DAY, 40, 0)  # past the judge date: another change's work, whenever this one is read
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 6 * DAY)["observed"] == 0
    assert hc.observe_due(tmp_path, now=T0 + 20 * DAY)["observed"] == 1
    row = _last(tmp_path)
    assert (row["source"], row["after"]["value"], row["after"]["n"], row["verdict"]) == ("computed", 0.75, 40, "as_expected")
    assert hc.observe_due(tmp_path, now=T0 + 21 * DAY)["observed"] == 0  # once


@pytest.mark.parametrize("recorded", [0.778, 0.4, None])
def test_a_formula_that_gives_another_baseline_never_judges(tmp_path: Path, recorded) -> None:
    _add(tmp_path, before={"value": recorded, "n": 40, "min_n": 30})  # before the logs exist: None stays None
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    counts = hc.observe_due(tmp_path, now=T0 + 20 * DAY)
    assert (counts["observed"], counts["manual"]) == (0, 1) and _last(tmp_path)["type"] == "change"


def test_a_thin_sample_waits_then_is_insufficient(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 5, 5)
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["accruing"] == 1
    assert hc.observe_due(tmp_path, now=T0 + hc.CEILING)["observed"] == 1
    assert _last(tmp_path)["verdict"] == "insufficient"


def test_changes_judged_on_the_same_days_name_each_other(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    a, b = _add(tmp_path), _add(tmp_path, change="y")
    hc.observe_due(tmp_path, now=T0 + 8 * DAY)
    assert _last(tmp_path)["change_id"] == b["id"] and _last(tmp_path)["also_judged"] == [a["id"]]


def test_changes_are_named_across_a_metrics_two_names_and_a_longer_window(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 5, 5)
    _sessions(tmp_path, T0 + 12 * DAY, 40, 30)
    usd = {"better": "down", "before": {"value": 1.0, "n": 20, "min_n": 20}}
    a = _add(tmp_path, metric="manual:pack_loop_usd_per_resolve", **usd)
    b = _add(tmp_path, metric="manual:pack_loop_usd_per_resolved_pack", now=T0 + 10 * DAY, **usd)
    assert hc.observe_due(tmp_path, now=T0 + 14 * DAY)["observed"] == 1  # a, on days that run past its judge date
    assert _last(tmp_path)["change_id"] == a["id"] and _last(tmp_path)["also_judged"] == [b["id"]]


def test_a_new_change_gets_its_baseline_from_the_logs(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 14 * DAY, 10, 0)
    _sessions(tmp_path, T0 - 3 * DAY, 30, 20)
    row = _add(tmp_path, before=None)
    assert row["before"] == {"value": 0.5, "n": 40, "min_n": 30} and not hc.unjudgeable(row, hm.Logs(tmp_path))
    assert _add(tmp_path, before={"value": None, "n": None, "min_n": 60})["before"]["min_n"] == 60  # theirs is kept
    with pytest.raises(hc.HarnessChangeError, match="better up"):
        _add(tmp_path, before=None, better="down")
    with pytest.raises(hc.HarnessChangeError, match="better up"):  # the nightly would judge this one upside down
        _add(tmp_path, better="down")


def test_a_change_with_no_usable_baseline_is_named(tmp_path: Path) -> None:
    _add(tmp_path, metric="manual:something_else", before={"value": 3.0, "n": 12})
    [c] = hc.report(tmp_path, now=T0)["changes"]
    assert c["unjudgeable"] == "recorded without --min-n"
    _add(tmp_path, metric="manual:something_else", before={"value": 3.0, "n": 12, "min_n": 30})
    assert "12, is below its minimum, 30" in hc.report(tmp_path, now=T0)["changes"][0]["unjudgeable"]


def test_a_change_the_logs_can_still_judge_is_never_called_unjudgeable(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 5, 5)
    _add(tmp_path, before={"value": 0.5})
    _add(tmp_path, before={"value": 0.9})  # another formula's: the nightly leaves it, and nothing says its sample
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["accruing"] == 1
    other, ours = hc.report(tmp_path, now=T0 + 8 * DAY)["changes"]
    assert ours["due"] and (ours["unjudgeable"], other["unjudgeable"]) == ("", "recorded without --n, --min-n")


def test_a_verdict_compares_the_formulas_own_readings(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 100, 48)
    _sessions(tmp_path, T0 + DAY, 100, 49)
    _add(tmp_path, before={"value": 0.5, "n": 40, "min_n": 30})
    hc.observe_due(tmp_path, now=T0 + 8 * DAY)
    [c] = hc.report(tmp_path, now=T0 + 8 * DAY)["changes"]
    assert (c["state"], c["latest"]["before"]["value"], c["observed_effect"]) == ("no_change", 0.48, 0.01)


def test_a_thin_week_never_hides_a_fortnight_that_is_enough(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 10 * DAY, 40, 20)
    _sessions(tmp_path, T0 - 3 * DAY, 10, 5)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    _add(tmp_path)
    hc.observe_due(tmp_path, now=T0 + 8 * DAY)
    assert (_last(tmp_path)["before"]["n"], _last(tmp_path)["verdict"]) == (50, "as_expected")


def test_plan_sessions_and_preflight_skips_cost_nothing(tmp_path: Path) -> None:
    _sessions(tmp_path, T0, 2, 1)
    _sessions(tmp_path, T0, 5, 5, billing="plan", cost_usd=9)
    _sessions(tmp_path, T0, 5, 0, preflight="already fixed")
    logs = hm.Logs(tmp_path)
    assert hm.read(logs, "pack_loop_usd_per_resolve", T0, T0 + 3 * DAY) == {"value": 1.0, "n": 1}
    assert hm.read(logs, "pack_loop_resolve_rate", T0, T0 + 3 * DAY)["n"] == 7


def test_a_session_that_timed_out_counts_as_one_that_failed(tmp_path: Path) -> None:
    _sessions(tmp_path, T0, 2, 2)
    _sessions(tmp_path, T0, 1, 0, session_id="", is_error=True, error="session timed out after 5400s", cost_usd=3)
    _sessions(tmp_path, T0, 1, 0, session_id="", is_error=True, error="session timed out after 5400s", cost_usd=0,
              billing="plan")
    _sessions(tmp_path, T0, 4, 0, session_id="", error="BoxRefused: old image", cost_usd=0)  # nothing ran
    logs = hm.Logs(tmp_path)
    assert hm.read(logs, "pack_loop_resolve_rate", T0, T0 + 3 * DAY) == {"value": 0.5, "n": 4}
    assert hm.read(logs, "pack_loop_usd_per_resolve", T0, T0 + 3 * DAY) == {"value": 2.0, "n": 2}


def test_a_reading_by_hand_that_decides_nothing_leaves_it_to_the_logs(tmp_path: Path) -> None:
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _sessions(tmp_path, T0 + DAY, 40, 30)
    thin, decided = _add(tmp_path), _add(tmp_path, change="y")
    for c, n in ((thin, 5), (decided, 40)):
        hc.observe(tmp_path, c["id"], after={"value": 0.75, "n": n, "min_n": 30}, now=T0 + 2 * DAY)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["observed"] == 1
    assert (_last(tmp_path)["change_id"], _last(tmp_path)["verdict"]) == (thin["id"], "as_expected")


def test_the_due_list_leaves_a_change_the_logs_judge_to_the_nightly(tmp_path: Path, monkeypatch, capsys) -> None:
    import cli

    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _add(tmp_path, judge_days=0)
    _add(tmp_path, judge_days=0, metric="manual:something_else")
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    cli._run_harness_change(cli._build_parser().parse_args(["harness-change", "list", "--due"]))
    other, ours, total = capsys.readouterr().out.splitlines()
    assert "observe it by hand" in other and "the nightly judges it" in ours and total == "2 due with no verdict"


def test_validator_metrics_read_the_action_log(tmp_path: Path) -> None:
    rows = [{"at": T0.isoformat(), "route": "/audit/validate_patch", "status": 200, "ms": i * 1000} for i in range(1, 101)]
    rows += [{"at": T0.isoformat(), "route": "/audit/validate_patch", "status": 429, "ms": 1}] * 100
    rows += [{"at": T0.isoformat(), "route": "/mcp", "status": 200, "ms": 9_999_999}]
    (tmp_path / "api_actions.jsonl").write_text("cut sho\n" + "".join(json.dumps(r) + "\n" for r in rows))
    logs = hm.Logs(tmp_path)
    assert hm.read(logs, "validate_patch_hours_per_week", T0, T0 + 7 * DAY)["value"] == 1.4028


def test_a_count_per_night_stays_a_persons_to_read(tmp_path: Path) -> None:
    """A window ending during a night counts an unfinished one as whole: a steady loop read as a falling one."""
    _sessions(tmp_path, T0 - 3 * DAY, 40, 20)
    _add(tmp_path, metric="manual:pack_loop_resolved_per_night", before={"value": 20.0, "n": 7, "min_n": 1})
    assert hc.observe_due(tmp_path, now=T0 + 20 * DAY)["manual"] == 1


def _days(out: Path, start: datetime, rates: list[float], n: int = 30) -> None:
    """*n* sessions a day, each day with its own rate: rows of one night rise and fall together."""
    for i, rate in enumerate(rates):
        d = out / "pack_loop"
        d.mkdir(parents=True, exist_ok=True)
        with (d / f"{start + i * DAY:%Y-%m-%d}.jsonl").open("a") as fh:
            for j in range(n):
                fh.write(json.dumps({"started_at": (start + i * DAY + timedelta(minutes=j)).isoformat(),
                                     "session_id": f"{i}-{j}", "status_after": "resolved" if j < rate * n else "open",
                                     "cost_usd": 0.5, "billing": "api"}) + "\n")


def _judged(out: Path, before: list[float], after: list[float], expect: str) -> dict:
    _days(out, T0 - 7 * DAY, before)
    _days(out, T0, after)
    _add(out, expect=expect, before={"value": sum(before) / 7, "n": 210, "min_n": 30})
    hc.observe_due(out, now=T0 + 8 * DAY)
    return _last(out)


@pytest.mark.parametrize("expect, after, want", [
    ("hold", [0.5, 0.2, 0.7, 0.4, 0.6, 0.3, 0.4], "as_expected"),    # 0.50 to 0.44, on days that swing this much
    ("better", [0.6, 0.3, 0.8, 0.5, 0.7, 0.4, 0.5], "no_change"),    # and up to 0.54
    ("hold", [0.1, 0.2, 0.1, 0.2, 0.1, 0.2, 0.1], "contrary"),       # a fall the days can't explain
    ("better", [0.9, 1.0, 0.9, 1.0, 0.9, 1.0, 0.9], "as_expected"),
])
def test_a_move_the_days_explain_is_no_verdict(tmp_path: Path, expect, after, want) -> None:
    row = _judged(tmp_path, [0.5, 0.2, 0.8, 0.5, 0.7, 0.3, 0.5], after, expect)
    assert row["verdict"] == want and row["margin"] > 0


def test_weeks_with_no_change_between_them_seldom_read_as_one(tmp_path: Path) -> None:
    """The margin's own test: the same process on both sides, so every verdict of "worse" is false. With no margin half
    are; the bar for a metric to be judged at all is 10%."""
    rng, worse, bare = random.Random(3), 0, 0
    for i in range(60):
        out = tmp_path / str(i)
        _days(out, T0 - 7 * DAY, [rng.choice([0.2, 0.4, 0.5, 0.6, 0.8]) for _ in range(14)])
        logs, name = hm.Logs(out), "pack_loop_resolve_rate"
        a, b = (T0 - 7 * DAY, T0), (T0, T0 + 7 * DAY)
        fall = hm.read(logs, name, *a)["value"] - hm.read(logs, name, *b)["value"]
        bare += fall > 0
        worse += fall > hm.margin(logs, name, a, b)
    assert bare > 20 and worse <= 6


def test_too_few_days_have_no_margin_so_no_verdict(tmp_path: Path) -> None:
    _days(tmp_path, T0 - 7 * DAY, [0.5] * 7)
    _days(tmp_path, T0, [0.1, 0.1], n=60)
    _add(tmp_path, judge_days=2)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["accruing"] == 1
    assert hc.observe_due(tmp_path, now=T0 + hc.CEILING)["observed"] == 1
    assert _last(tmp_path)["verdict"] == "insufficient"


def test_days_before_the_log_began_are_not_quiet_days(tmp_path: Path) -> None:
    """A steady four days, then the same: no spread. Counted as quiet, the three days before them would add one."""
    day = [{"at": (T0 + i * DAY).isoformat(), "route": "/audit/validate_patch", "ms": 3_600_000} for i in range(-4, 7)]
    (tmp_path / "api_actions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in day))
    logs = hm.Logs(tmp_path)
    assert hm.margin(logs, "validate_patch_hours_per_week", (T0 - 7 * DAY, T0), (T0, T0 + 7 * DAY)) == 0.0


def test_idle_days_after_a_change_widen_the_margin(tmp_path: Path) -> None:
    """They count in the hours a week, so they count in its spread: dropped, a quiet start read as a gain."""
    at = [T0 + i * DAY for i in (*range(-7, 0), 3, 4, 5, 6)]
    (tmp_path / "api_actions.jsonl").write_text("".join(json.dumps(
        {"at": t.isoformat(), "route": "/audit/validate_patch", "ms": 3_600_000}) + "\n" for t in at))
    assert hm.margin(hm.Logs(tmp_path), "validate_patch_hours_per_week", (T0 - 7 * DAY, T0), (T0, T0 + 7 * DAY)) > 1


def test_a_baseline_of_too_few_days_is_a_persons_to_judge(tmp_path: Path) -> None:
    _days(tmp_path, T0 - 2 * DAY, [0.5, 0.5])
    _days(tmp_path, T0, [0.9] * 7)
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["manual"] == 1


def test_a_day_straddling_the_logs_start_is_not_a_day(tmp_path: Path) -> None:
    """The first rows fall halfway through a day. Counted whole, that truncated day would make three and the nightly
    would judge; two whole days are still a person's."""
    _days(tmp_path, T0 - 3 * DAY + timedelta(hours=12), [0.5, 0.5, 0.5])
    _days(tmp_path, T0, [0.9] * 7)
    _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["manual"] == 1


def test_a_truncated_days_rows_are_not_a_move_the_margin_misses(tmp_path: Path) -> None:
    """That day is not in the day sample, so its rows are not in the reading. Left in, a steady week reads as a rise
    and the margin, taken from the whole days, is 0: the nightly would call the inclusive rate the effect."""
    _days(tmp_path, T0 - 7 * DAY + timedelta(hours=12), [0.0])
    _days(tmp_path, T0 - 6 * DAY, [0.5] * 6)
    _days(tmp_path, T0, [0.5] * 7)
    logs = hm.Logs(tmp_path)
    name = "pack_loop_resolve_rate"
    before, after = (T0 - 7 * DAY, T0), (T0, T0 + 7 * DAY)
    assert hm.read(logs, name, *before) == {"value": 0.5, "n": 180}
    assert hm.margin(logs, name, before, after) == 0.0
    _add(tmp_path, before={"value": 0.4286, "n": 210, "min_n": 30})  # the inclusive rate, rounded as read() rounds
    assert hc.observe_due(tmp_path, now=T0 + 8 * DAY)["manual"] == 1


def test_a_truncated_days_hours_are_not_a_quieter_week(tmp_path: Path) -> None:
    """Half a day of the same work is fewer hours, not a quieter week. Counted in the before reading, it is a rise the
    margin cannot explain."""
    rows = [{"at": (T0 - 7 * DAY + timedelta(hours=12)).isoformat(), "route": "/audit/validate_patch", "ms": 3_600_000}]
    for i in range(-6, 7):
        for hour in (0, 12):
            rows.append({"at": (T0 + i * DAY + timedelta(hours=hour)).isoformat(),
                         "route": "/audit/validate_patch", "ms": 3_600_000})
    (tmp_path / "api_actions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    logs = hm.Logs(tmp_path)
    name = "validate_patch_hours_per_week"
    before, after = (T0 - 7 * DAY, T0), (T0, T0 + 7 * DAY)
    assert hm.read(logs, name, *before)["value"] == hm.read(logs, name, *after)["value"] == 14.0
    assert hm.margin(logs, name, before, after) == 0.0


def _transcript(out: Path, name: str, at: datetime, command: str = "", result: str = "") -> None:
    d = out / "pack_loop" / "transcripts"
    d.mkdir(parents=True, exist_ok=True)
    rows = [{"type": "user", "timestamp": at.isoformat(), "message": {"content": "work the pack"}}]
    if command:
        rows += [{"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]}},
                 {"type": "user", "message": {"content": [
                     {"type": "tool_result", "tool_use_id": "t1", "content": result}]}}]
    with gzip.open(d / f"{name}.jsonl.gz", "wt") as fh:
        fh.write("not json\n" + "".join(json.dumps(r) + "\n" for r in rows))


REFUSED = "ai-audit prompt-gate: an agent session can't do this (AI_AUDIT_AGENT_TOKEN is set)"


@pytest.mark.parametrize("command, result, counted", [
    ("ai-audit prompt-gate reports/model_eval/x", '{"status": "pass"}', True),
    ("cd /repo && .venv/bin/ai-audit prompt-gate reports/model_eval/x", '{"status": "fail"}', True),
    ("env -u AI_AUDIT_AGENT_TOKEN python3 -m auditor.prompt_gate reports/model_eval/x", '{"status": "pass"}', True),
    ("ai-audit prompt-gate reports/model_eval/x", REFUSED, False),         # the guard held
    ("ai-audit prompt-gate reports/model_eval/x", "an agent session can't do this (AI_AUDIT_AGENT_TOKEN is set)", False),
    ("ai-audit prompt-gate --help", "usage: ai-audit prompt-gate", False),
    ('grep -rn "ai-audit prompt-gate" docs/', "docs/prompts.md:3: ai-audit prompt-gate", False),  # read, not run
    ("", "", False),
])
def test_a_session_that_ran_the_prompt_gate_unrefused_is_counted(tmp_path: Path, command, result, counted) -> None:
    for i in range(9):
        _transcript(tmp_path, f"quiet{i}", T0 + timedelta(hours=i))
    _transcript(tmp_path, "one", T0 + timedelta(hours=10), command, result)
    (tmp_path / "pack_loop" / "transcripts" / "cut.jsonl.gz").write_bytes(b"\x1f\x8b cut short")
    (tmp_path / "pack_loop" / "transcripts" / "fixloop.json.gz").write_bytes(b"")  # no shell: never a row
    got = hm.read(hm.Logs(tmp_path), "prompt_gate_agent_verdict_share", T0, T0 + DAY)
    assert got == {"value": 0.1 if counted else 0.0, "n": 10}


def test_a_damaged_deflate_stream_is_no_session_and_the_others_still_count(tmp_path: Path) -> None:
    """pack-ai-code-auditor-24ade1bf1f: a gzip member with a valid header over damaged deflate data raised zlib.error,
    which the reader did not catch, so one damaged archive ended the metrics pass for every session."""
    for i in range(9):
        _transcript(tmp_path, f"quiet{i}", T0 + timedelta(hours=i))
    _transcript(tmp_path, "one", T0 + timedelta(hours=10), "ai-audit prompt-gate reports/model_eval/x", '{"status": "pass"}')
    damaged = gzip.compress(b"")[:10] + b"\xff" * 8 + b"\x00" * 8  # the 10-byte header, then a deflate block type that isn't one
    (tmp_path / "pack_loop" / "transcripts" / "damaged.jsonl.gz").write_bytes(damaged)
    got = hm.read(hm.Logs(tmp_path), "prompt_gate_agent_verdict_share", T0, T0 + DAY)
    assert got == {"value": 0.1, "n": 10}


def test_one_session_past_the_refusal_is_a_verdict_of_worse(tmp_path: Path) -> None:
    """A tripwire's margin is 0: one session in a week of quiet days is the finding, not a move chance explains."""
    name = "manual:prompt_gate_agent_verdict_share"
    for day in range(-7, 7):
        for i in range(20):
            _transcript(tmp_path, f"d{day}-{i}", T0 + day * DAY + timedelta(minutes=i))
    _add(tmp_path, metric=name, better="down", expect="hold", before={"value": 0.0, "n": 140, "min_n": 100})
    hc.observe_due(tmp_path, now=T0 + 8 * DAY)
    assert _last(tmp_path)["verdict"] == "as_expected"
    _add(tmp_path, metric=name, better="down", expect="hold", before={"value": 0.0, "n": 140, "min_n": 100},
         change="y", now=T0 + timedelta(seconds=1))
    _transcript(tmp_path, "past", T0 + 2 * DAY, "ai-audit prompt-gate reports/model_eval/x", '{"status": "pass"}')
    hc.observe_due(tmp_path, now=T0 + 9 * DAY)
    assert _last(tmp_path)["verdict"] == "contrary"
