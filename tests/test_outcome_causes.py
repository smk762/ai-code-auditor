"""Why packs end unverified or waived (#165): one cause each, by rules, without moving any pack or gate.

Waiver texts here are written for the tests. Real ones quote findings, so they stay out of git."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import evidence, outcome_causes as oc
from auditor import trust_metrics as tm


def view(pid: str, status: str, ev: dict | None = None, *, note: str = "", repo: str = "x") -> tm.PackView:
    return tm.pack_view({
        "work_item_id": pid, "kind": "nightly", "status": status, "repo": {"name": repo},
        "location": {"file_path": "/m/x/app.py", "line": 1}, "narrative": {"title": f"Bug {pid}"},
        "verification": {"evidence": ev} if ev is not None else {},
        "status_history": [{"status": status, "at": "2026-11-01T00:00:00+00:00", "note": note}],
    })


BUG = {"kind": "nightly", "narrative": {"finding_type": "bug"}, "location": {"file_path": "/m/x/src/app.py"}}


def _decided(**kw) -> evidence.Decision:
    return evidence.decide(BUG, **{"tool": "pytest", "repro": None, **kw})


@pytest.mark.parametrize("decision, cause, rule", [
    # the validator's own messages, produced by evidence.decide so a reworded message fails here
    (lambda: _decided(changed=["src/app.py"]), "no_repro", "no_test_added"),
    (lambda: _decided(changed=["src/app.py", "tests/test_app.py"],
                      repro=evidence.ReproResult(tool="pytest", patched={"tests/test_app.py::t": "passed"},
                                                 base={"tests/test_app.py::t": "passed"})),
     "no_repro", "no_dev_failure"),
    (lambda: _decided(changed=["src/app.py", "tests/test_app.py"],
                      repro=evidence.ReproResult(tool="pytest", notes=["the patch's tests produced no "
                                                                                    "results on the patched tree"])),
     "environment", "validator_env"),
    (lambda: evidence.decide({"kind": "nightly", "narrative": {"finding_type": "style"}}, tool="lint_only",
                             changed=["src/app.py"], repro=None), "no_test_ran", "lint_only"),
])
def test_validator_messages_classify_exactly(decision, cause, rule) -> None:
    d = decision()
    assert d.status == "unverified"
    assert oc.classify("unverified", d.evidence) == (cause, rule)


@pytest.mark.parametrize("waiver, cause", [
    ("Test-only change: the assertion was vacuous and the code under test is right, so nothing fails on dev.",
     "fix_is_the_test"),
    ("The defect is in the test itself: its teardown leaked a module global between cases.", "fix_is_the_test"),
    ("The validator env lacks the server extra (ImportError at collection); proved locally with it installed.",
     "environment"),
    ("The tests importorskip a GPU library the validator's Python env doesn't have, so they skip there.",
     "environment"),
    ("No DOM test environment in this repo: the change is React component wiring checked by typecheck.",
     "not_testable"),
    ("Docstring-only fix: the documented contract was wrong, the code was right.", "not_testable"),
    ("The checker uses node --test, whose per-test results the validator doesn't read; it fails on dev locally.",
     "validator"),
    ("Fetching the private base failed: permission denied for the read token on this repository.", "credentials"),
    ("The fix already landed on dev in an earlier PR, so the patch doesn't apply cleanly.", "patch_or_base"),
    ("Some reason with enough characters that no rule describes at all.", "unknown"),
])
def test_waivers_classify_by_rule(waiver: str, cause: str) -> None:
    ev = {"kind": "waiver", "waiver": waiver, "reason": "evidence waived: " + waiver[:200]}
    assert oc.classify("resolved", ev)[0] == cause


def test_first_match_wins_a_test_only_fix_is_not_an_environment_gap() -> None:
    # it couldn't have shown the bug in any env, so the missing dependency isn't why it was waived
    ev = {"kind": "waiver", "waiver": "Test-only fix; the validator env also lacks the deps (ImportError)."}
    assert oc.classify("resolved", ev) == ("fix_is_the_test", "test_only_fix")


def test_only_unverified_and_waived_packs_are_in_scope() -> None:
    packs = [view("a", "resolved", {"kind": "repro"}), view("b", "open"), view("c", "resolved", {"kind": "tests"}),
             view("d", "unverified", note="validate_patch passed, unverified (repo=x, tool=lint_only): only lint ran"),
             view("e", "resolved", {"kind": "waiver", "waiver": "Docstring-only fix, nothing to observe here."})]
    r = oc.report(packs)
    assert r["total"] == 2
    assert r["by_cause"] == {"not_testable": 1, "no_test_ran": 1}
    assert r["by_outcome"] == {"unverified": {"no_test_ran": 1}, "waived": {"not_testable": 1}}
    assert [e["pack_id"] for e in r["examples"]["no_test_ran"]] == ["d"]  # links to the pack


def test_an_unverified_pack_with_no_evidence_reads_its_status_note() -> None:
    p = view("a", "unverified", note="validate_patch passed, unverified (repo=x, tool=pytest): none of the "
                                     "patch's tests fails on dev, so they don't show the bug")
    assert p.evidence == {}
    assert oc.report([p])["by_cause"] == {"no_repro": 1}


def test_counts_by_repo() -> None:
    w = {"kind": "waiver", "waiver": "Test-only change: the test was too weak to fail on anything."}
    r = oc.report([view("a", "resolved", w, repo="r1"), view("b", "resolved", w, repo="r1"),
                   view("c", "resolved", w, repo="r2")])
    assert r["by_repo"] == {"r1": {"fix_is_the_test": 2}, "r2": {"fix_is_the_test": 1}}


def test_precision_is_insufficient_below_the_minimum_sample() -> None:
    w = {"kind": "waiver", "waiver": "Test-only change: the test was too weak to fail on anything."}
    packs = [view(f"p{i}", "resolved", w) for i in range(oc.MIN_LABELS)]
    labels = {f"p{i}": "fix_is_the_test" for i in range(oc.MIN_LABELS - 1)} | {"gone": "unknown", "p0x": "bogus"}
    assert oc.report(packs, labels=labels)["precision"]["status"] == "insufficient"


def test_precision_per_cause_once_measured() -> None:
    w = {"kind": "waiver", "waiver": "Test-only change: the test was too weak to fail on anything."}
    packs = [view(f"p{i}", "resolved", w) for i in range(oc.MIN_LABELS)]
    labels = {f"p{i}": ("fix_is_the_test" if i % 10 else "environment") for i in range(oc.MIN_LABELS)}
    p = oc.report(packs, labels=labels)["precision"]
    assert p["status"] == "measured" and p["n"] == oc.MIN_LABELS
    assert p["by_cause"] == {"fix_is_the_test": {"n": oc.MIN_LABELS, "precision": 0.9}}


def test_labels_live_outside_git_and_a_missing_or_bad_file_is_empty(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path))
    assert oc.labels_path() == tmp_path / "outcome_cause_labels.json"
    assert oc.load_labels() == {}
    oc.labels_path().write_text("{not json")
    assert oc.load_labels() == {}
    oc.labels_path().write_text(json.dumps({"labels": {"p1": "environment"}}))
    assert oc.load_labels() == {"p1": "environment"}


def test_causes_change_no_status_headline_or_gate(monkeypatch) -> None:
    w = {"kind": "waiver", "waiver": "Test-only change: the test was too weak to fail on anything."}
    packs = [view("a", "resolved", w), view("b", "unverified", note="only lint ran")]
    before = [(p.id, p.status, dict(p.evidence)) for p in packs]
    now = tm.datetime(2026, 11, 29, tzinfo=tm.UTC)
    with_causes = tm.compute(packs, [], None, None, now=now)
    monkeypatch.setattr(oc, "report", lambda *a, **k: {"by_cause": {"unknown": 99}})
    other_causes = tm.compute(packs, [], None, None, now=now)
    assert [(p.id, p.status, dict(p.evidence)) for p in packs] == before
    assert with_causes["outcome_causes"]["total"] == 2
    strip = lambda r: {k: v for k, v in r.items() if k != "outcome_causes"}  # noqa: E731
    assert strip(with_causes) == strip(other_causes)  # headline and every metric the gates read are unchanged
