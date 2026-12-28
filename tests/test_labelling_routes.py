"""The labelling queues as the web app reads them (``auditor/routes/labelling.py``): the ids and labels alone, or one
item with its evidence, with the whole answer still the default and nothing added that a labeller must not see."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from auditor import (
    class_gold, harm_context, harm_labels, introduced_labels, outcome_causes, recurrence_labels, repro_fidelity)

PR = "https://github.com/o/demo/pull/7"


def _pair(pid: str) -> dict[str, Any]:
    old, new = pid.split(">")
    side = {"line": 1, "finding_type": "bug", "finding_class": "", "detected_at": "", "resolved_at": "",
            "description": "", "path": "a.py", "status": "open", "title": "t"}
    return {"pair_id": pid, "repo": "r", "distance": 0.1, "matched": True, "same_file": True,
            "resolved": {**side, "pack_id": old}, "later": {**side, "pack_id": new}}


@pytest.fixture
def queues(client, tmp_path: Path, monkeypatch):
    """Two items in each file-backed queue, the first of each labelled."""
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(tmp_path / "eval"))
    (tmp_path / "eval").mkdir()
    at = "2026-12-01T00:00:00+00:00"
    outcome_causes.write_queue(tmp_path, [
        {"pack_id": p, "repo": "r", "title": p, "outcome": "waived", "cause": "validator", "rule": "validator_gap",
         "text": "why"} for p in ("a", "b")], at=at)
    repro = {"repo": "r", "title": "t", "finding_type": "bug", "path": "a.py", "line": 1, "snippet": "", "description": "",
             "resolved_at": at, "base_sha": "", "changed": {"tests": 1}, "repro_tests": [], "repro_count": 0, "fix_sha": "",
             "tests": [{"id": "t::a", "source": "def test_a(): ..."}], "source": "evidence", "note": ""}
    repro_fidelity.write_queue(tmp_path, [{"pack_id": p, **repro} for p in ("a", "b")], at=at)
    for name in (recurrence_labels.QUEUE_NAME, recurrence_labels.MATCHED_NAME):
        (tmp_path / name).write_text(json.dumps({"generated_at": at, "sampled": ["a", "c"],
                                                 "items": [_pair("a>b"), _pair("c>d")]}))
    (tmp_path / "trust.json").write_text(json.dumps({"by_unit": {"u": {"agent": "m", "tier": "LOW", "prs": [
        {"url": PR, "repo": "demo", "number": 7, "merged_at": at, "attribution": "verified",
         "fix_commits": [{"sha": s, "at": at, "subject": "fix: it"} for s in ("f00d", "beef")]}]}}}))
    read: list[str] = []
    monkeypatch.setattr(harm_context, "context", lambda c, out, **kw: read.append(c["sha"]) or {
        "diff": f"diff of {c['sha']}", "pr_title": "", "named": "", "message": "", "packs": [], "later_packs": [], "commits": [],
        "shared_files": [], "pr_files": 0, "later_files": 0, "pr_diff": ""})
    client.diffs = read
    outcome_causes.save_label("a", "validator", output_dir=tmp_path)
    repro_fidelity.save_label("a", "unclear", output_dir=tmp_path)
    recurrence_labels.save_label("a>b", "unrelated", output_dir=tmp_path)
    harm_labels.add(f"{PR}@f00d", "harmful", by="a person", note="broke it", output_dir=tmp_path)
    return client


@pytest.mark.parametrize("path, extra, key, one", [
    ("/audit/outcome-labels.json", {}, "pack_id", "b"), ("/audit/repro-labels.json", {}, "pack_id", "b"),
    ("/audit/recurrence-labels.json", {}, "pair_id", "c>d"),
    ("/audit/recurrence-labels.json", {"round": "matched"}, "pair_id", "c>d")])
def test_a_queue_answers_whole_or_as_ids_or_as_one_item(queues, path: str, extra: dict, key: str, one: str) -> None:
    whole = queues.get(path, params=extra).json()
    assert len(whole["items"]) == 2 and "index" not in whole
    index = queues.get(path, params={**extra, "index": "1"}).json()
    assert index["index"] == [{"id": it[key], "label": it["label"]} for it in whole["items"]]  # the same order
    assert {**index, "items": whole["items"]} == {**whole, "index": index["index"]} and index["items"] == []
    (item,) = queues.get(path, params={**extra, "id": one}).json()["items"]
    assert item == next(it for it in whole["items"] if it[key] == one)
    assert queues.get(path, params={**extra, "id": "gone"}).status_code == 404


def test_no_form_of_a_blind_queue_says_what_it_hides(queues) -> None:
    for params in ({}, {"index": "1"}, {"id": "b"}):
        resp = queues.get("/audit/outcome-labels.json", params=params)
        assert resp.status_code == 200  # a 404/500 body can omit the hidden fields and pass a negative check
        assert "validator_gap" not in resp.text and '"cause"' not in resp.text
    for params in ({}, {"index": "1"}, {"id": "c>d"}):
        for round_ in ("", "matched"):
            resp = queues.get("/audit/recurrence-labels.json", params={**params, "round": round_})
            assert resp.status_code == 200
            assert '"distance"' not in resp.text and '"matched": true' not in resp.text and '"matched":true' not in resp.text


def test_harm_candidates_read_the_mirror_only_for_the_item_shown(queues) -> None:
    path = "/audit/trust/harm-candidates.json"
    rows = queues.get(path, params={"index": "1", "all": "1"}).json()
    assert {r["id"]: (r["label"], r["note"], r["by"]) for r in rows["index"]} == {
        f"{PR}@f00d": ("harmful", "broke it", "a person"), f"{PR}@beef": ("", "", "")}
    assert queues.diffs == []
    (item,) = queues.get(path, params={"id": f"{PR}@f00d"}).json()["items"]  # labelled, asked for by id
    assert "diff of f00d" in item["diff"] and queues.diffs == ["f00d"]
    assert item["context"]["pr_files"] == 0 and "diff" not in item["context"]  # the later diff stays where it was
    assert queues.get(path, params={"id": f"{PR}@gone"}).status_code == 404


def test_the_introduced_index_reads_no_git_and_one_item_reads_its_own(client, tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "agent_packs").mkdir()
    (tmp_path / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": [
        {"id": f"pack-demo-{i}", "kind": "diff_audit", "diff_origin": "introduced", "severity": "HIGH", "status": "open",
         "repo": "demo", "line": 1} for i in range(3)]}))
    read: list[str] = []
    origin = {"before": "", "after": "", "side": "unknown", "pr_number": None, "pr_url": "", "pr_title": "", "code": "",
              "code_from": ""}
    monkeypatch.setattr(introduced_labels, "origin_of", lambda e, *a, **k: read.append(e["id"]) or origin)
    path = "/audit/introduced-labels.json"
    index = client.get(path, params={"index": "1"}).json()
    assert read == [] and len(index["index"]) == 3 and index["summary"]["sample"] == 3
    (item,) = client.get(path, params={"id": "pack-demo-1"}).json()["items"]
    assert item["id"] == "pack-demo-1" and read == ["pack-demo-1"]
    assert client.get(path, params={"id": "pack-demo-9"}).status_code == 404
    assert [it["id"] for it in client.get(path).json()["items"]] == [r["id"] for r in index["index"]]


def test_the_overview_counts_every_queue_and_names_what_is_missing(queues) -> None:
    got = {q["id"]: q for q in queues.get("/audit/labelling.json").json()["queues"]}
    assert (got["outcome"]["total"], got["outcome"]["answered"], got["outcome"]["counted"]) == (2, 1, 1)
    assert (got["repro"]["answered"], got["repro"]["counted"]) == (1, 0)  # a skip is an answer, not a label
    assert got["outcome"]["needed"] == outcome_causes.MIN_LABELS and got["recurrence-matched"]["needed"] == 2
    assert (got["harm"]["total"], got["harm"]["answered"]) == (2, 1)
    assert "recheck" in got["recurrence-recheck"]["missing"] and "blind-set" in got["class-gold"]["missing"]
    assert queues.diffs == []


def test_one_unreadable_queue_leaves_the_others_on_the_overview(queues, tmp_path: Path) -> None:
    class_gold.queue_path().write_text(json.dumps({"set": "test9", "generated_at": "", "items": []}))
    for broken in ("{half written", "[]"):  # not JSON, and JSON of another shape
        class_gold.labels_path().write_text(broken)
        got = {q["id"]: q for q in queues.get("/audit/labelling.json").json()["queues"]}
        assert got["class-gold"]["missing"].startswith("Could not read") and got["outcome"]["total"] == 2


def test_a_queue_of_the_wrong_shape_is_one_missing_line(queues, monkeypatch) -> None:
    """A reader that returns a queue of the wrong shape is one missing line, not a 500 for the overview."""
    monkeypatch.setattr(outcome_causes, "blind_queue", lambda *args, **kwargs: {"no": "items"})
    try:
        got = queues.get("/audit/labelling.json")
    except (KeyError, TypeError):
        pytest.fail("a queue of the wrong shape escaped the overview")
    outcome = next(q for q in got.json()["queues"] if q["id"] == "outcome")
    assert outcome["missing"].startswith("Could not read") and outcome["total"] == 0
    assert next(q for q in got.json()["queues"] if q["id"] == "repro")["total"] == 2
