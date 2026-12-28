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
    (lambda: _decided(changed=["src/app.py", "web/src/new.test.ts"],
                      repro=evidence.ReproResult(tool="vitest", patched={"web/src/new.test.ts::t": "passed"},
                                                 scoped_out=["web/src/other.test.ts::u"])),
     "no_repro", "own_tests_no_dev_result"),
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
    env_w = {"kind": "waiver", "waiver": "The validator env lacks the dependency needed by the tests."}
    packs = [view(f"p{i}", "resolved", env_w if i % 10 == 0 else w) for i in range(oc.MIN_LABELS)]
    labels = {f"p{i}": ("fix_is_the_test" if i % 10 else "environment") for i in range(oc.MIN_LABELS)}
    p = oc.report(packs, labels=labels)["precision"]
    assert p["status"] == "measured" and p["n"] == oc.MIN_LABELS

    n_fix = sum(1 for value in labels.values() if value == "fix_is_the_test")
    n_environment = sum(1 for value in labels.values() if value == "environment")
    assert p["by_cause"]["fix_is_the_test"] == {"n": n_fix, "precision": 1.0}
    assert p["by_cause"]["environment"] == {"n": n_environment, "precision": 1.0}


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
    strip = lambda r: {k: v for k, v in r.items() if k != "outcome_causes"}
    assert strip(with_causes) == strip(other_causes)  # headline and every metric the gates read are unchanged


# ── the blind labelling queue (/ui/outcome-labels) ───────────────────────────

def _queue(tmp_path: Path) -> list[dict]:
    w = lambda text: {"kind": "waiver", "waiver": text}
    packs = [view(f"t{i}", "resolved", w("Test-only change: the test was too weak to fail.")) for i in range(4)]
    packs += [view("e1", "resolved", w("The validator env lacks the deps (ImportError at collection).")),
              view("u1", "unverified", note="validate_patch passed, unverified (repo=x, tool=lint_only): only lint ran")]
    items: list[dict] = []
    oc.report(packs, items_out=items)
    oc.write_queue(tmp_path, items, at="2026-11-29T00:00:00+00:00")
    return items


def test_the_queue_never_shows_the_rules_cause(tmp_path: Path) -> None:
    items = _queue(tmp_path)
    assert {it["cause"] for it in items} == {"fix_is_the_test", "environment", "no_test_ran"}  # written for the queue
    q = oc.blind_queue(tmp_path, {})
    assert q is not None and len(q["items"]) == 6
    assert all(set(it) == {"pack_id", "repo", "title", "outcome", "text", "label"} for it in q["items"])
    raw = json.dumps(q)
    assert "fix_is_the_test" not in raw.replace('"id": "fix_is_the_test"', "")  # only as a choice, never per item
    assert "test_only_fix" not in raw  # nor the rule


def test_the_queue_takes_causes_in_turn_so_early_labels_cover_every_cause(tmp_path: Path) -> None:
    _queue(tmp_path)
    first = [it["pack_id"] for it in oc.blind_queue(tmp_path, {})["items"][:3]]
    assert {p[0] for p in first} == {"t", "e", "u"}
    assert oc.blind_queue(tmp_path, {})["items"] == oc.blind_queue(tmp_path, {})["items"]  # a fixed order


def test_no_queue_until_a_trust_refresh_writes_one(tmp_path: Path) -> None:
    assert oc.blind_queue(tmp_path, {}) is None


def test_save_label_records_clears_and_refuses_what_it_cannot_place(tmp_path: Path) -> None:
    _queue(tmp_path)
    path = tmp_path / "eval" / "labels.json"
    assert oc.save_label("t0", "fix_is_the_test", output_dir=tmp_path, path=path)["labelled"] == 1
    assert oc.save_label("e1", "unclear", output_dir=tmp_path, path=path)["labelled"] == 1  # unclear doesn't count
    assert oc.load_labels(path) == {"t0": "fix_is_the_test", "e1": "unclear"}
    oc.save_label("t0", "", output_dir=tmp_path, path=path)
    assert oc.load_labels(path) == {"e1": "unclear"}
    with pytest.raises(ValueError):
        oc.save_label("t1", "made_up", output_dir=tmp_path, path=path)
    with pytest.raises(KeyError):
        oc.save_label("not-in-queue", "environment", output_dir=tmp_path, path=path)
    assert oc.blind_queue(tmp_path, oc.load_labels(path))["items"][0]["label"] in {"", "unclear"}


def test_an_unreadable_labels_file_is_never_replaced(tmp_path: Path) -> None:
    _queue(tmp_path)
    path = tmp_path / "labels.json"
    path.write_text("{half written")
    with pytest.raises(ValueError):
        oc.save_label("t0", "environment", output_dir=tmp_path, path=path)
    assert path.read_text() == "{half written"


def test_the_trust_refresh_writes_the_queue(tmp_path: Path, monkeypatch) -> None:
    w = {"kind": "waiver", "waiver": "Test-only change: the test was too weak to fail on anything."}

    def build(out, *, outcome_items, **kw):
        return tm.compute([view("a", "resolved", w)], [], None, None, outcome_items=outcome_items)

    monkeypatch.setattr(tm, "build", build)
    tm.refresh(tmp_path)
    items = json.loads((tmp_path / oc.QUEUE_NAME).read_text())["items"]
    assert [(it["pack_id"], it["cause"]) for it in items] == [("a", "fix_is_the_test")]


def test_label_endpoints(client, tmp_path: Path) -> None:
    assert client.get("/audit/outcome-labels.json").status_code == 404
    _queue(tmp_path)
    q = client.get("/audit/outcome-labels.json").json()
    assert q["labelled"] == 0 and q["min_sample"] == oc.MIN_LABELS and len(q["choices"]) == len(oc.LABEL_CHOICES)
    r = client.post("/audit/outcome-labels", json={"pack_id": "e1", "label": "environment"})
    assert r.status_code == 200 and r.json()["labelled"] == 1
    assert oc.load_labels() == {"e1": "environment"}  # in AI_AUDIT_EVAL_DIR (a temp dir under test)
    assert client.get("/audit/outcome-labels.json").json()["labelled"] == 1
    assert client.post("/audit/outcome-labels", json={"pack_id": "e1", "label": "bogus"}).status_code == 422
    assert client.post("/audit/outcome-labels", json={"pack_id": "nope", "label": "environment"}).status_code == 404


def test_saving_a_label_needs_the_token(client, tmp_path: Path, monkeypatch) -> None:
    _queue(tmp_path)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret-token-value")
    assert client.post("/audit/outcome-labels", json={"pack_id": "e1", "label": "environment"}).status_code == 401
    ok = client.post("/audit/outcome-labels", json={"pack_id": "e1", "label": "environment"},
                     headers={"X-API-Token": "s3cret-token-value"})
    assert ok.status_code == 200
