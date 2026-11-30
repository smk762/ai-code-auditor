"""Harness change log (#223): append-only, judged on gates with their minimum samples, observed nightly."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import harness_changes as hc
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
            "metric": "guards.dodge_recall", "now": T0, **kw}
    return hc.add(out, **args)


def test_a_gate_change_snapshots_the_gate_and_its_good_direction(tmp_path: Path) -> None:
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="), evidence__lint_only=(0.02, 2799, 20, "<="))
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
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="))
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
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="))
    c = _add(tmp_path)
    first = (tmp_path / hc.HISTORY_NAME).read_text()
    _gates(tmp_path, guards__dodge_recall=(0.87, 15, 10, ">="))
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


def test_nightly_observes_when_due_retries_thin_samples_weekly_and_stops_once_decided(tmp_path: Path) -> None:
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="))
    c = _add(tmp_path)
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=13))["not_due"] == 1
    _gates(tmp_path, guards__dodge_recall=(0.9, 4, 10, ">="))  # the sample thinned
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=14))["observed"] == 1
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=15))["waiting"] == 1  # not every night
    _gates(tmp_path, guards__dodge_recall=(0.87, 15, 10, ">="))
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=21))["observed"] == 1
    assert hc.observe_due(tmp_path, now=T0 + timedelta(days=40))["decided"] == 1
    [loaded] = hc.load(tmp_path)
    assert [o["verdict"] for o in loaded["observations"]] == ["insufficient", "as_expected"]
    assert all(o["source"] == "nightly" for o in loaded["observations"]) and loaded["id"] == c["id"]


def test_a_gone_gate_or_broken_log_never_stops_the_night(tmp_path: Path) -> None:
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="))
    _add(tmp_path)
    (tmp_path / hc.HISTORY_NAME).open("a").write("not json\n")
    _gates(tmp_path)  # the gate was renamed away
    assert hc.observe_quietly(tmp_path)["observed"] == 0


def test_report_and_endpoint(tmp_path: Path, monkeypatch) -> None:
    _gates(tmp_path, guards__dodge_recall=(0.73, 15, 10, ">="))
    old = _add(tmp_path)
    _add(tmp_path, change="newer", now=T0 + timedelta(days=1))
    hc.observe(tmp_path, old["id"], now=T0 + timedelta(days=20))
    rep = hc.report(tmp_path, now=T0 + timedelta(days=20))
    assert [c["change"] for c in rep["changes"]] == ["newer", old["change"]]  # newest first
    assert rep["counts"]["waiting"] == 1 and rep["counts"]["no_change"] == 1

    from auditor import audit_api

    monkeypatch.setattr(audit_api, "_output_dir", lambda: str(tmp_path))
    body = TestClient(audit_api.app).get("/audit/trust/harness-changes.json").json()
    assert len(body["changes"]) == 2
