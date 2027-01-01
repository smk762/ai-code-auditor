"""Harness change log (#223): append-only, judged on gates with their minimum samples, observed nightly."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import harness_changes as hc
from auditor import trust_eval
from auditor.trust_eval import REPORT_NAME

T0 = datetime(2026, 12, 1, tzinfo=UTC)
WHY = "the v2 prompt drops low-value findings"


def _gates(out: Path, **gates: tuple) -> None:
    """``name=(value, n, min_n, op[, status])`` as trust_eval.json gates."""
    rows = []
    for gid, (value, n, min_n, op, *status) in gates.items():
        st = status[0] if status else ("insufficient" if n < min_n else "pass")
        rows.append({"id": gid.replace("__", "."), "value": value, "n": n, "min_n": min_n, "op": op, "status": st})
    out.mkdir(parents=True, exist_ok=True)
    (out / REPORT_NAME).write_text(json.dumps({"gates": rows}))


def _add(out: Path, **kw):
    args = {"component": "guard", "change": "silent-failure guard flags map()", "rationale": WHY,
            "metric": "scan.persistence", "now": T0, **kw}
    return hc.add(out, **args)


def test_a_gate_change_snapshots_the_gate_and_its_good_direction(tmp_path: Path) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="), evidence__lint_only=(0.02, 2799, 20, "<="))
    up = _add(tmp_path)
    down = _add(tmp_path, metric="evidence.lint_only", expect="hold", component="evidence_bar")
    assert up["better"] == "up" and up["before"] == {"value": 0.73, "n": 15, "min_n": 10, "status": "pass"}
    assert down["better"] == "down" and down["expect"] == "hold"
    assert datetime.fromisoformat(up["judge_after"]) - T0 == timedelta(days=14)
    assert up["id"] != down["id"]
    same = [_add(tmp_path, change="twice")["id"] for _ in range(3)]  # same text, same instant
    assert len(set(same)) == 3


@pytest.mark.parametrize("kw, err", [
    ({"metric": "guards.nope"}, "not a gate"),
    ({"metric": "manual:model_eval.precision"}, "--better"),
    ({"component": "vibes"}, "component"),
    ({"expect": "maybe"}, "expect"),
    ({"rationale": "because"}, "20 characters"),
])
def test_a_change_that_cannot_be_judged_is_refused(tmp_path: Path, kw, err) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    with pytest.raises(hc.HarnessChangeError, match=err):
        _add(tmp_path, **kw)
    assert not (tmp_path / hc.HISTORY_NAME).exists()


@pytest.mark.parametrize("better, expect, before, after, want", [
    ("up", "better", 0.73, 0.87, "as_expected"),
    ("up", "better", 0.73, 0.60, "contrary"),
    ("up", "better", 0.73, 0.73, "no_change"),
    ("down", "better", 0.05, 0.02, "as_expected"),
    ("down", "hold", 0.02, 0.02, "as_expected"),
    ("down", "hold", 0.02, 0.03, "contrary"),
])
def test_verdicts(better, expect, before, after, want) -> None:
    change = {"better": better, "expect": expect, "before": {"value": before, "n": 50, "min_n": 20}}
    assert hc.verdict(change, {"value": after, "n": 50, "min_n": 20}) == want


@pytest.mark.parametrize("before, after", [
    ({"value": 0.5, "n": 50, "min_n": 20}, {"value": 0.9, "n": 5, "min_n": 20}),  # thin after
    ({"value": 0.5, "n": 5, "min_n": 20}, {"value": 0.9, "n": 50, "min_n": 20}),  # thin before
    ({"value": 0.5, "n": 50, "min_n": 20}, {"value": 0.9, "n": 50, "min_n": 20, "status": "insufficient"}),
    ({"value": None, "n": None, "min_n": None}, {"value": 0.9, "n": 50, "min_n": 20}),  # manual, unmeasured
    ({"value": 0.5, "n": 50, "min_n": 20}, {"value": 0.9, "n": None, "min_n": None}),
])
def test_a_thin_sample_is_never_a_confirmation(before, after) -> None:
    assert hc.verdict({"better": "up", "expect": "better", "before": before}, after) == "insufficient"


def test_the_log_is_append_only(tmp_path: Path) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    c = _add(tmp_path)
    first = (tmp_path / hc.HISTORY_NAME).read_text()
    _gates(tmp_path, scan__persistence=(0.87, 15, 10, ">="))
    hc.observe(tmp_path, c["id"], now=T0 + timedelta(days=15))
    _add(tmp_path, change="another")
    hc.observe(tmp_path, c["id"], now=T0 + timedelta(days=16))
    text = (tmp_path / hc.HISTORY_NAME).read_text()
    assert text.startswith(first) and len(text.splitlines()) == 4
    [loaded, _] = hc.load(tmp_path)
    assert [o["verdict"] for o in loaded["observations"]] == ["as_expected", "as_expected"]


def test_a_manual_metric_is_observed_by_hand_only(tmp_path: Path) -> None:
    c = _add(tmp_path, component="scan_prompt", change="AUDIT_INSTRUCTIONS_V3", metric="manual:model_eval.precision",
             better="up", before={"value": 0.76, "n": 150, "min_n": 100})
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=30))["manual"] == 1
    with pytest.raises(hc.HarnessChangeError, match="--value"):
        hc.observe(tmp_path, c["id"])
    row = hc.observe(tmp_path, c["id"], after={"value": 0.81, "n": 150, "min_n": 100})
    assert row["verdict"] == "as_expected"


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_a_manual_metric_takes_no_value_that_is_not_a_number(tmp_path: Path, bad: float) -> None:
    """NaN compares False with everything, so a metric that should hold was recorded ``as_expected`` for good."""
    manual = {"component": "scan_prompt", "metric": "manual:model_eval.precision", "better": "up", "expect": "hold"}
    with pytest.raises(hc.HarnessChangeError, match="--before must be a number"):
        _add(tmp_path, **manual, before={"value": bad, "n": 150, "min_n": 100})
    c = _add(tmp_path, **manual, before={"value": 0.76, "n": 150, "min_n": 100})
    with pytest.raises(hc.HarnessChangeError, match="--value must be a number"):
        hc.observe(tmp_path, c["id"], after={"value": bad, "n": 150, "min_n": 100})
    [kept] = hc.load(tmp_path)
    assert kept["id"] == c["id"] and not kept["observations"]


def test_a_gate_metric_never_takes_a_typed_in_value(tmp_path: Path) -> None:
    """pack-ai-code-auditor-0afe4d4650 and pack-ai-code-auditor-eb786e988c: a gate metric's verdict rests on
    the gate's reading, so a value given by hand is refused. ``source`` is a caller-supplied label, so naming
    ``nightly`` must not let a typed-in value through; only :func:`observe_due` records the gate's reading."""
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    c = _add(tmp_path)
    with pytest.raises(hc.HarnessChangeError, match="gate metric"):
        hc.observe(tmp_path, c["id"], after={"value": 0.99, "n": 500, "min_n": 10})
    with pytest.raises(hc.HarnessChangeError, match="gate metric"):
        hc.observe(tmp_path, c["id"], after={"value": 0.8, "n": 20, "min_n": 10}, source="nightly")
    assert hc.load(tmp_path)[0]["observations"] == []
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=14))["observed"] == 1
    assert len(hc.load(tmp_path)[0]["observations"]) == 1


def test_gate_reading_flag_cannot_bypass_gate_metric_guard(tmp_path: Path) -> None:
    """pack-ai-code-auditor-70846d78ec: no function in harness_changes may accept a gate_reading bypass flag or
    let a caller pass an after dict for a gate metric; gate readings always come from after_reading."""
    import ast

    def _functions(mod: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
        # async def is AsyncFunctionDef; a FunctionDef-only walk would miss a gate_reading flag on it.
        return [n for n in ast.walk(mod) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    tree = ast.parse(Path(hc.__file__).read_text(encoding="utf-8"))
    funcs = _functions(tree)
    # The module may have no async def today; the same walk must still see one that carries the flag.
    probe = _functions(ast.parse("async def sneak(gate_reading):\n    pass\n"))
    assert any(
        "gate_reading" in [a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]
        for fn in probe
    ), "the scan must see a gate_reading flag on an async function"
    for fn in funcs:
        params = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]
        assert "gate_reading" not in params, f"{fn.name} must not expose a gate_reading bypass flag"
    assert "_observe_from_nightly" not in {fn.name for fn in funcs}

    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="), guards__dodge_recall=(0.73, 15, 5, ">="))
    rolling = _add(tmp_path)
    point = _add(tmp_path, metric="guards.dodge_recall")
    with pytest.raises(hc.HarnessChangeError, match="gate metric"):
        hc.observe(tmp_path, point["id"], after={"value": 0.99, "n": 500, "min_n": 5}, source="nightly")
    (tmp_path / "guard_seeded.json").write_text(json.dumps({"at": (T0 + timedelta(days=5)).isoformat()}))
    _gates(tmp_path, scan__persistence=(0.87, 15, 10, ">="), guards__dodge_recall=(0.80, 15, 5, ">="))
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=14))["observed"] == 2
    by_id = {c["id"]: c for c in hc.load(tmp_path)}
    assert by_id[rolling["id"]]["observations"][-1]["after"]["value"] == 0.87
    assert by_id[point["id"]]["observations"][-1]["after"]["value"] == 0.80


def test_nightly_observes_when_due_retries_thin_samples_weekly_and_stops_once_decided(tmp_path: Path) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    c = _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=13))["not_due"] == 1
    _gates(tmp_path, scan__persistence=(0.9, 4, 10, ">="))  # the sample thinned
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=14))["observed"] == 1
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=15))["waiting"] == 1  # not every night
    _gates(tmp_path, scan__persistence=(0.87, 15, 10, ">="))
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=21))["observed"] == 1
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=40))["decided"] == 1
    [loaded] = hc.load(tmp_path)
    assert [o["verdict"] for o in loaded["observations"]] == ["insufficient", "as_expected"]
    assert all(o["source"] == "nightly" for o in loaded["observations"]) and loaded["id"] == c["id"]


def test_a_gone_gate_or_broken_log_never_stops_the_night(tmp_path: Path) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    _add(tmp_path)
    (tmp_path / hc.HISTORY_NAME).open("a").write("not json\n")
    _gates(tmp_path)  # the gate was renamed away
    assert hc.observe_quietly(tmp_path)["observed"] == 0


def test_report_and_endpoint(tmp_path: Path, monkeypatch) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    old = _add(tmp_path)
    _add(tmp_path, change="newer", now=T0 + timedelta(days=1))
    hc.observe(tmp_path, old["id"], now=T0 + timedelta(days=20))
    rep = hc.report(tmp_path, now=T0 + timedelta(days=20))
    assert [c["change"] for c in rep["changes"]] == ["newer", old["change"]]  # newest first
    assert rep["counts"]["waiting"] == 1 and rep["counts"]["no_change"] == 1

    from auditor import audit_api

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    body = TestClient(audit_api.app).get("/audit/trust/harness-changes.json").json()
    assert len(body["changes"]) == 2


# ── activity windows: judged on work since the change, not on days ──────────────────────────────────

def _events(monkeypatch, events: list[tuple[datetime, str]]) -> None:
    """Resolutions under the bar as (when, evidence kind); ``lint`` is one no test backed."""
    from auditor import trust_metrics as tm

    rows = [{"pack_id": f"p{i}", "repo": "r", "kind": "bug", "at": at.isoformat(),
             "method": "validator:lint_only" if ev == "lint" else "validator:pytest",
             "evidence": "tests" if ev == "lint" else ev} for i, (at, ev) in enumerate(events)]
    monkeypatch.setattr(tm, "load_packs", lambda out: [])
    monkeypatch.setattr(tm, "resolution_events", lambda packs: rows)


def test_each_window_sets_its_own_wait(tmp_path: Path) -> None:
    _gates(tmp_path, evidence__lint_only=(0.02, 40, 20, "<="), guards__dodge_recall=(0.73, 15, 5, ">="),
           scan__persistence=(0.9, 600, 500, ">="))
    counted = _add(tmp_path, metric="evidence.lint_only", expect="hold")
    point = _add(tmp_path, metric="guards.dodge_recall")
    rolling = _add(tmp_path, metric="scan.persistence")
    assert [c["window"] for c in (counted, point, rolling)] == ["since_change", "point", "rolling"]
    assert [datetime.fromisoformat(c["judge_after"]) - T0 for c in (counted, point, rolling)] == \
        [hc.FLOOR, hc.FLOOR, timedelta(days=14)]
    assert datetime.fromisoformat(_add(tmp_path, metric="evidence.lint_only", judge_days=9)["judge_after"]) - T0 \
        == timedelta(days=9)


def test_a_counted_gate_is_judged_on_resolutions_since_the_change_once_there_are_enough(
        tmp_path: Path, monkeypatch) -> None:
    _gates(tmp_path, evidence__lint_only=(0.02, 40, 20, "<="))
    c = _add(tmp_path, metric="evidence.lint_only", expect="hold", component="evidence_bar")
    before = [(T0 - timedelta(days=1), "lint")] * 8  # the rolling window still holds these: they must not count
    after = [(T0 + timedelta(hours=h), "repro") for h in range(1, 13)]
    _events(monkeypatch, before + after)
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=2))["not_due"] == 1  # the floor: nights, not hours
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=4))["accruing"] == 1  # 12 of 20
    assert hc.load(tmp_path)[0]["observations"] == []  # nothing written while it accrues
    _events(monkeypatch, before + after + [(T0 + timedelta(days=4, hours=h), "repro") for h in range(8)])
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=5))["observed"] == 1
    [obs] = hc.load(tmp_path)[0]["observations"]
    assert obs["after"]["n"] == 20 and obs["after"]["value"] == 0.0 and obs["after"]["since"] == c["at"]
    assert obs["verdict"] == "as_expected" and obs["final"] and obs["window"] == "since_change"
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=6))["decided"] == 1


def test_a_counted_gate_without_a_min_n_still_needs_a_resolution(tmp_path: Path, monkeypatch) -> None:
    _gates(tmp_path, evidence__lint_only=(0.02, 40, 0, "<="))
    c = _add(tmp_path, metric="evidence.lint_only", expect="hold", component="evidence_bar")
    _events(monkeypatch, [(T0 - timedelta(days=1), "lint")])  # before the change: it doesn't count
    reading, ready = hc.after_reading(tmp_path, c, now=T0 + timedelta(days=4))
    assert not ready and reading["n"] == 0 and reading["value"] is None and reading["status"] == "insufficient"
    _events(monkeypatch, [(T0 + timedelta(days=1), "repro")])
    reading, ready = hc.after_reading(tmp_path, c, now=T0 + timedelta(days=4))
    assert ready and reading["n"] == 1 and reading["status"] == "measured"


def test_a_counted_gate_short_of_its_sample_at_the_ceiling_is_insufficient_for_good(
        tmp_path: Path, monkeypatch) -> None:
    _gates(tmp_path, evidence__waiver_rate=(0.1, 40, 20, "<="))
    _add(tmp_path, metric="evidence.waiver_rate", expect="hold")
    _events(monkeypatch, [(T0 + timedelta(days=1), "waiver")] * 3)
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=29))["accruing"] == 1
    assert hc.observe_due(tmp_path, now=T0 + hc.CEILING)["observed"] == 1
    [obs] = hc.load(tmp_path)[0]["observations"]
    assert obs["verdict"] == "insufficient" and obs["final"] and obs["after"]["n"] == 3
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=45))["decided"] == 1  # not retried every week


def test_a_point_gate_waits_for_a_measurement_taken_after_the_change(tmp_path: Path) -> None:
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 5, ">="))
    _add(tmp_path, metric="guards.dodge_recall")
    (tmp_path / "guard_seeded.json").write_text(json.dumps({"at": (T0 - timedelta(days=2)).isoformat()}))
    _gates(tmp_path, guards__dodge_recall=(0.95, 15, 5, ">="))  # re-read, but from the old guard run
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=4))["accruing"] == 1
    # by hand it is recorded, but as insufficient (the run predates the change), and not as final
    by_hand = hc.observe(tmp_path, hc.load(tmp_path)[0]["id"], now=T0 + timedelta(days=4))
    assert by_hand["verdict"] == "insufficient" and "final" not in by_hand
    (tmp_path / "guard_seeded.json").write_text(json.dumps({"at": (T0 + timedelta(days=5)).isoformat()}))
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=6))["observed"] == 1
    obs = hc.load(tmp_path)[0]["observations"][-1]
    assert obs["verdict"] == "as_expected" and obs["final"] and obs["after"]["measured_at"].startswith("2026-12-06")


def test_the_report_says_each_changes_window_and_when_it_gives_up(tmp_path: Path) -> None:
    _gates(tmp_path, evidence__lint_only=(0.02, 40, 20, "<="), scan__persistence=(0.9, 600, 500, ">="))
    _add(tmp_path, metric="evidence.lint_only", expect="hold")
    _add(tmp_path, metric="scan.persistence", change="rolling")
    by_metric = {c["metric"]: c for c in hc.report(tmp_path, now=T0)["changes"]}  # by name, never by list order
    counted, rolling = by_metric["evidence.lint_only"], by_metric["scan.persistence"]
    assert (counted["window"], rolling["window"]) == ("since_change", "rolling")
    assert datetime.fromisoformat(counted["give_up_after"]) - T0 == hc.CEILING and rolling["give_up_after"] is None


# ── #636: which gap a change targets ─────────────────────────────────────────────────────────────────
def test_a_change_may_name_its_gulf_and_the_report_counts_verdicts_by_gulf(tmp_path: Path) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    spec = _add(tmp_path, gulf="specification")
    _add(tmp_path, change="add worked examples", gulf="generalization", now=T0 + timedelta(hours=1))
    _add(tmp_path, change="older entry, no gulf", now=T0 + timedelta(hours=2))
    assert spec["gulf"] == "specification" and "gulf" not in hc.load(tmp_path)[2]
    hc.observe(tmp_path, spec["id"], now=T0 + timedelta(days=20))
    rep = hc.report(tmp_path, now=T0 + timedelta(days=20))
    assert rep["by_gulf"]["specification"]["no_change"] == 1
    assert rep["by_gulf"]["generalization"]["waiting"] == 1 and rep["by_gulf"]["unset"]["waiting"] == 1
    assert sum(sum(s.values()) for s in rep["by_gulf"].values()) == sum(rep["counts"].values())


def test_an_unknown_gulf_is_refused_and_the_cli_passes_it_through(tmp_path: Path, monkeypatch, capsys) -> None:
    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    with pytest.raises(hc.HarnessChangeError, match="gulf must be one of"):
        _add(tmp_path, gulf="vibes")
    assert hc.load(tmp_path) == []

    import sys

    import cli

    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["ai-audit", "harness-change", "add", "--component", "scan_prompt", "--change",
                                      "say what a finding must cite", "--why", WHY, "--metric", "scan.persistence",
                                      "--gulf", "specification"])
    cli.main()
    assert hc.load(tmp_path)[0]["gulf"] == "specification"
    monkeypatch.setattr(sys, "argv", ["ai-audit", "harness-change", "list"])
    cli.main()
    assert "specification: 1 waiting" in capsys.readouterr().out


SHARE = {"rate": True, "threshold": 0.2}


@pytest.mark.parametrize("gate, before, after, want", [
    (SHARE, (0.0586, 3552), (0.0608, 970), "as_expected"),   # hc-20261216-b286a0, recorded as contrary
    (SHARE, (0.0875, 2799), (0.1579, 114), "contrary"),      # hc-20261130-271086
    (SHARE, (0.1438, 1655), (0.1800, 1328), "contrary"),     # hc-20261207-2aa157
    ({"rate": True, "threshold": 0.0}, (0.0, 18), (0.0556, 18), "contrary"),  # no failure is tolerated: one counts
    ({"rate": False, "threshold": 0.2}, (0.0586, 3552), (0.0608, 970), "contrary"),
    (None, (0.0586, 3552), (0.0608, 970), "contrary"),
])
def test_a_share_gates_small_move_is_chance_unless_no_failure_is_tolerated(gate, before, after, want) -> None:
    b, a = ({"value": v, "n": n, "min_n": 5} for v, n in (before, after))
    change = {"better": "down", "expect": "hold", "before": b}
    assert hc.verdict(change, a, hc.share_margin(gate, b, a)) == want


@pytest.mark.parametrize("after, want, expected_margin_min, expected_margin_max, expected_share_margin", [
    ((0.0623, 2498), "as_expected", 0.005, 0.008, 0.0066),
    ((0.0832, 2498), "contrary", 0.006, 0.015, 0.0071),
])
def test_a_running_totals_margin_is_only_what_its_added_rows_explain(tmp_path: Path, after, want, expected_margin_min, expected_margin_max, expected_share_margin) -> None:
    """gc.reopen_rate at 7.24% of 1,519: 979 more rows at 10% take it to 8.3%, which two separate samples would excuse."""
    _gates(tmp_path, gc__reopen_rate=(0.0724, 1519, 20, "<="))
    t0 = hc.REDEFINED["gc.reopen_rate"][-1][0]
    c = _add(tmp_path, metric="gc.reopen_rate", expect="hold", now=t0)
    path = tmp_path / REPORT_NAME
    path.write_text(json.dumps({"gates": [{"id": "gc.reopen_rate", "value": after[0], "n": after[1], "min_n": 20,
                                           "op": "<=", "threshold": 0.1, "rate": True, "status": "pass"}]}))
    row = hc.observe(tmp_path, c["id"], now=t0 + timedelta(days=15))
    assert row["verdict"] == want and expected_margin_min < row["margin"] < expected_margin_max
    b, a = ({"value": v, "n": n} for v, n in ((0.0724, 1519), after))
    computed_share_margin = hc.share_margin({"rate": True, "threshold": 0.1}, b, a, running=True)
    assert computed_share_margin == pytest.approx(expected_share_margin, abs=0.001)
    assert computed_share_margin > 0.001


@pytest.mark.parametrize("metric", sorted(hc.REDEFINED))
def test_a_gate_redefined_since_a_changes_baseline_gives_it_no_verdict(tmp_path: Path, metric) -> None:
    """trust.regressed fell from 6.0% to 3.7% because it began to count less, and would have read as a gain."""
    when = hc.REDEFINED[metric][-1][0]
    _gates(tmp_path, **{metric.replace(".", "__"): (0.06, 5000, 20, "<=")})
    old = _add(tmp_path, metric=metric, now=when - timedelta(hours=1))
    new = _add(tmp_path, metric=metric, now=when)
    _gates(tmp_path, **{metric.replace(".", "__"): (0.03, 7000, 20, "<=")})
    report = tmp_path / REPORT_NAME  # when it was measured: a point gate waits for a measurement after the change
    report.write_text(json.dumps({**json.loads(report.read_text()), "at": (when + timedelta(days=1)).isoformat()}))
    counts = hc.observe_due(tmp_path, now=when + timedelta(days=40))
    assert counts["redefined"] == 1 and counts["observed"] == 1
    with pytest.raises(hc.HarnessChangeError, match="redefined"):
        hc.observe(tmp_path, old["id"], now=when + timedelta(days=40))
    rows = {c["id"]: c for c in hc.report(tmp_path)["changes"]}
    assert "redefined" in rows[old["id"]]["unjudgeable"] and rows[old["id"]]["latest"] is None
    assert rows[new["id"]]["state"] == "as_expected" and not rows[new["id"]]["unjudgeable"]


def _precision(out: Path, value: float, at: datetime) -> None:
    _gates(out, classes__precision=(value, 68, 30, ">="))
    path = out / REPORT_NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "at": at.isoformat()}))


def test_a_gate_switched_and_switched_back_is_judged_only_on_readings_of_its_baselines_quantity(tmp_path: Path) -> None:
    """hc-20261223-91b901: a by-family baseline (97.1%) was read against an exact one (88.2%) and called contrary."""
    family, exact = datetime(2026, 12, 23, 12, tzinfo=UTC), datetime(2026, 12, 26, 20, tzinfo=UTC)
    _precision(tmp_path, 0.9706, family - timedelta(hours=1))
    before = _add(tmp_path, metric="classes.precision", expect="hold", now=family)["id"]
    _precision(tmp_path, 0.8824, exact)
    during = _add(tmp_path, metric="classes.precision", expect="hold", now=exact + timedelta(hours=1))["id"]
    now = exact + timedelta(hours=2)
    assert hc.observe_due(tmp_path, now=now)["accruing"] == 1  # it waits for a reading by family
    assert hc.observe(tmp_path, before, now=now)["verdict"] == "insufficient"  # by hand too
    back = hc.REDEFINED["classes.precision"][-1][0] + timedelta(days=1)
    _precision(tmp_path, 0.9706, back)
    counts = hc.observe_due(tmp_path, now=back + timedelta(days=3))
    assert (counts["observed"], counts["redefined"]) == (1, 1)
    rows = {c["id"]: c for c in hc.report(tmp_path)["changes"]}
    assert rows[before]["state"] == "as_expected" and "redefined" in rows[during]["unjudgeable"]


def test_a_gate_reads_the_quantity_its_last_definition_names() -> None:
    """Pointing one of these gates at another field of its report changes what it measures: that needs a new
    ``REDEFINED`` entry (a time and the field), and a gate not in ``REDEFINED`` yet needs its first."""
    fields = {"classes.precision": ("precision", "precision_family", "coverage"),
              "trust.reverted": ("rate", "mature_rate", "fix_forward_rate"),
              "gc.reopen_rate": ("rate",), "scan.persistence": ("rate",)}
    values = {gate: {f: round(0.11 + 0.1 * i, 2) for i, f in enumerate(names)} for gate, names in fields.items()}
    trust = {"agent_prs": {**values["trust.reverted"], "mature": 100}, "gc": {**values["gc.reopen_rate"], "closed": 100},
             "scan_persistence": {**values["scan.persistence"], "findings": 1000}}
    classes = {"sets": {"test": {**values["classes.precision"], "classified": 68, "n": 100}}}
    gates = {g.id: g.value for g in trust_eval.build_gates(trust, None, classes)}
    for gate in fields:
        named = hc.REDEFINED[gate][-1][1] if gate in hc.REDEFINED else fields[gate][0]
        assert gates[gate] == values[gate][named], f"{gate} no longer reads {named}: add a REDEFINED entry for the switch"


@pytest.mark.parametrize("metric", sorted(hc.REDEFINED))
def test_a_gates_definitions_are_in_order_and_each_differs_from_the_one_before(metric) -> None:
    whens, names = zip(*hc.REDEFINED[metric], strict=True)
    assert list(whens) == sorted(set(whens)) and all(a != b for a, b in zip(("", *names), names, strict=False))


def _share_gate(out: Path, metric: str, value: float, n, *, status: str = "pass") -> None:
    """A share gate in the scan report (``trust_eval.json``), which the night reads as the after sample."""
    out.mkdir(parents=True, exist_ok=True)
    (out / REPORT_NAME).write_text(json.dumps({"gates": [{
        "id": metric, "value": value, "n": n, "min_n": 5, "op": "<=",
        "threshold": 0.2, "rate": True, "status": status,
    }]}))


@pytest.mark.parametrize("bad_n", [-5, -10, "5", True])
def test_a_bad_sample_size_in_the_scan_report_is_no_margin_not_a_night_crash(tmp_path: Path, bad_n) -> None:
    """A share gate's n comes from the scan report. ``not n`` only drops 0/None, so a negative n divides by
    zero or takes a square root of a negative spread, a string raises in ``sum``, and ``True`` is counted as
    one row. Any of those must be no margin, not an abort of the nightly observation."""
    metric = "gc.other_rate"  # rolling, and not a running total, so a negative n makes the spread negative
    _share_gate(tmp_path, metric, 0.2, 10)
    _add(tmp_path, metric=metric, expect="hold")
    # a string n would also fail the later sample comparison; insufficient skips that, so the crash under
    # test is the one in share_margin
    _share_gate(tmp_path, metric, 0.3, bad_n, status="insufficient" if isinstance(bad_n, str) else "pass")
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=14))["observed"] == 1
    obs = hc.load(tmp_path)[0]["observations"][0]
    assert "margin" not in obs
    gate = {"rate": True, "threshold": 0.2}
    good = {"value": 0.2, "n": 10}
    assert hc.share_margin(gate, good, {"value": 0.3, "n": bad_n}) is None


def test_share_margin_accepts_a_positive_float_sample_and_rejects_unusable_ones() -> None:
    gate = {"rate": True, "threshold": 0.2}
    good = {"value": 0.2, "n": 10}
    assert hc.share_margin(gate, good, {"value": 0.3, "n": 12.5}) is not None
    for bad in (-5, -0.5, "5", True, False, None, 0, 0.0):
        assert hc.share_margin(gate, good, {"value": 0.3, "n": bad}) is None
        assert hc.share_margin(gate, {"value": 0.2, "n": bad}, good) is None


def test_two_adds_at_once_never_share_a_change_id(tmp_path: Path, monkeypatch) -> None:
    """A second writer taking its snapshot while the first is still deciding would choose the same ``hc-...``
    id for the same input and instant, and observations would then name the wrong change. Choosing the id and
    appending its line is one step under the log's exclusive lock."""
    import threading

    _gates(tmp_path, scan__persistence=(0.73, 15, 10, ">="))
    paused, real = threading.Event(), hc.load
    first = [True]

    def slow_load(output_dir=None):
        rows = real(output_dir)
        if first[0]:  # the first reader holds its snapshot while the other writer runs
            first[0] = False
            paused.set()
            threading.Event().wait(0.1)
        return rows

    monkeypatch.setattr(hc, "load", slow_load)
    ids: list[str] = []

    a = threading.Thread(target=lambda: ids.append(_add(tmp_path)["id"]))
    a.start()
    assert paused.wait(5), "the first add never read the log"
    b = threading.Thread(target=lambda: ids.append(_add(tmp_path)["id"]))
    b.start()
    for t in (a, b):
        t.join(10)
    assert len(set(ids)) == 2, ids
    lines = (tmp_path / hc.HISTORY_NAME).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and len({json.loads(ln)["id"] for ln in lines}) == 2  # no id is reused


def test_running_share_margin_uses_containing_sample_rate_without_double_counting() -> None:
    import math

    gate = {"rate": True, "threshold": 0.2}
    # 200 hits in the first 400 rows, 0 hits in the next 400 rows -> 200 / 800 = 0.25 across the 800 unique rows.
    before = {"value": 0.50, "n": 400}
    after = {"value": 0.25, "n": 800}
    want = round(1.645 * math.sqrt(0.25 * 0.75 * (1 / 400 - 1 / 800)), 4)
    assert hc.share_margin(gate, before, after, running=True) == want
    assert hc.share_margin(gate, after, before, running=True) == want
    # Independent samples still pool both sides.
    pooled_p = (0.50 * 400 + 0.25 * 800) / 1200
    want_indep = round(1.645 * math.sqrt(pooled_p * (1 - pooled_p) * (1 / 400 + 1 / 800)), 4)
    assert hc.share_margin(gate, before, after, running=False) == want_indep

