"""Hand labels on semantic recurrence candidates (#334): queue, labels, report, and the gate what-if."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from auditor import recurrence_labels as rl


def _item(pid: str, *, d: float, same_file: bool = False, repo: str = "r1") -> dict[str, Any]:
    old, new = pid.split(">")
    return {"pair_id": pid, "repo": repo, "distance": d, "same_file": same_file,
            "resolved": {"pack_id": old, "title": f"t {old}", "status": "resolved", "path": "a.py"},
            "later": {"pack_id": new, "title": f"t {new}", "status": "open", "path": "a.py" if same_file else "b.py"}}


def _queue(out: Path, items: list[dict[str, Any]], sampled: int | None = None) -> None:
    sampled_ids = [f"s{i}" for i in range(sampled if sampled is not None else len(items))]
    (out / rl.QUEUE_NAME).write_text(json.dumps({"generated_at": "2026-12-04T00:00:00+00:00", "embedder": "ollama/x/768",
                                                 "pool": 1000, "sampled": sampled_ids, "items": items}))


# --- labels -----------------------------------------------------------------------------------------------------

def test_labels_are_saved_with_their_time_removed_and_never_replace_a_broken_file(tmp_path: Path) -> None:
    _queue(tmp_path, [_item("a>b", d=0.1), _item("c>d", d=0.2)])
    path = tmp_path / "labels.json"
    t0 = datetime(2026, 12, 4, 10, tzinfo=UTC)
    assert rl.save_label("a>b", "same_issue", output_dir=tmp_path, path=path, now=t0)["labelled"] == 1
    rl.save_label("c>d", "unclear", output_dir=tmp_path, path=path, now=t0 + timedelta(seconds=40))
    assert rl.load_labels(path) == {"a>b": {"label": "same_issue", "at": t0.isoformat()},
                                    "c>d": {"label": "unclear", "at": (t0 + timedelta(seconds=40)).isoformat()}}
    rl.save_label("a>b", "", output_dir=tmp_path, path=path)
    assert set(rl.load_labels(path)) == {"c>d"}
    with pytest.raises(ValueError):
        rl.save_label("a>b", "made_up", output_dir=tmp_path, path=path)
    with pytest.raises(KeyError):
        rl.save_label("x>y", "unrelated", output_dir=tmp_path, path=path)
    path.write_text("{half written")
    with pytest.raises(ValueError):
        rl.save_label("a>b", "unrelated", output_dir=tmp_path, path=path)
    assert path.read_text() == "{half written"


def test_the_page_never_sees_the_distance(tmp_path: Path) -> None:
    _queue(tmp_path, [_item("a>b", d=0.1)])
    q = rl.page_queue(tmp_path, labels={"a>b": {"label": "unrelated", "at": ""}})
    assert "distance" not in q["items"][0] and q["items"][0]["label"] == "unrelated"
    assert [c["id"] for c in q["choices"]] == list(rl.LABEL_CHOICES)


def test_labelling_time_leaves_out_breaks() -> None:
    t0 = datetime(2026, 12, 4, 10, tzinfo=UTC)
    at = [t0, t0 + timedelta(seconds=30), t0 + timedelta(seconds=90), t0 + timedelta(hours=2),
          t0 + timedelta(hours=2, seconds=20)]
    labels = {str(k): {"label": "unrelated", "at": t.isoformat()} for k, t in enumerate(at)}
    assert rl.labelling_seconds(labels) == 30 + 60 + 20


def test_wilson_interval() -> None:
    assert rl.wilson(0, 0) is None
    lo, hi = rl.wilson(10, 200)
    assert 0.02 < lo < 0.05 < hi < 0.10


def test_the_matcher_already_handles_a_linked_or_reworded_same_file_pair() -> None:
    old = {"id": "o", "file_path": "a.py", "title": "Unbounded buffer growth in reader", "line": 10}
    assert rl._matcher_links({"recurrence_of": "o", "file_path": "z.py", "title": "x"}, old)
    assert rl._matcher_links({"file_path": "a.py", "title": "Unbounded buffer growth in the reader", "line": 12}, old)
    assert not rl._matcher_links({"file_path": "b.py", "title": "Unbounded buffer growth in reader"}, old)
    assert not rl._matcher_links({"file_path": "a.py", "title": "SQL built by string concatenation"}, old)


# --- the report -------------------------------------------------------------------------------------------------

def test_below_the_minimum_the_report_is_insufficient(tmp_path: Path) -> None:
    _queue(tmp_path, [_item(f"a{i}>b{i}", d=0.1) for i in range(10)])
    labels = {f"a{i}>b{i}": {"label": "same_issue", "at": ""} for i in range(10)}
    assert rl.report(tmp_path, labels)["status"] == "insufficient"
    assert rl.report(tmp_path / "nowhere", {})["status"] == "no_queue"


def test_the_report_gives_the_share_its_interval_the_split_and_a_threshold(tmp_path: Path) -> None:
    # 200 sampled; 60 pairs: 12 same issue (8 close, other file; 4 close, same file), 48 not, farther away
    items = ([_item(f"h{i}>n{i}", d=0.05 + i * 0.001, same_file=i >= 8) for i in range(12)]
             + [_item(f"m{i}>x{i}", d=0.15 + i * 0.001) for i in range(48)])
    _queue(tmp_path, items, sampled=200)
    labels = {it["pair_id"]: {"label": "same_issue" if it["pair_id"].startswith("h") else "same_area_other_issue",
                              "at": ""} for it in items}
    r = rl.report(tmp_path, labels)
    assert r["status"] == "measured" and r["n"] == 60 and r["with_candidate"] == 0.3 and r["hit_rate"] == 0.2
    assert r["missed_share"] == 0.06 and r["missed"] == {"other_file": 8, "same_file_reworded": 4}
    assert r["missed_share_ci95"][0] < 0.05 < r["missed_share_ci95"][1] and r["verdict"] == "inconclusive"
    best = r["threshold_at_target"]
    # the loosest threshold still at 90%: the 12 hits plus the first miss (12/13); one more miss is 12/14 = 86%
    assert best["max_distance"] == pytest.approx(0.15) and best["precision"] == 0.9231
    assert r["precision_curve"][-1]["precision"] == 0.2


def test_unclear_and_unlabelled_pairs_leave_the_hit_rate(tmp_path: Path) -> None:
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(60)]
    _queue(tmp_path, items, sampled=100)
    labels = {f"a{i}>b{i}": {"label": "unrelated", "at": ""} for i in range(55)}
    labels["a55>b55"] = {"label": "unclear", "at": ""}
    r = rl.report(tmp_path, labels)
    assert r["n"] == 55 and r["missed_share"] == 0.0 and r["missed_share_ci95"][1] < 0.05 and r["verdict"] == "stop"


def test_a_partly_labelled_queue_is_not_biased_toward_no_misses(tmp_path: Path) -> None:
    # 200 sampled, 180 with a candidate; only the first 60 pairs labelled, 12 of them hits (20%). The estimate is
    # 0.9 x 0.2 = 0.18, not 12 / (200 - 120 unlabelled) = 0.15 (counting every candidate-less pack whole).
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(180)]
    _queue(tmp_path, items, sampled=200)
    labels = {f"a{i}>b{i}": {"label": "same_issue" if i < 12 else "unrelated", "at": ""} for i in range(60)}
    r = rl.report(tmp_path, labels)
    assert r["missed_share"] == 0.18 and r["verdict"] == "continue"


# --- in the gate's terms ----------------------------------------------------------------------------------------

@dataclass
class _P:
    id: str
    status: str
    recurrence_of: str = ""


def _fake_build(packs: list[_P]):
    """A trust report from links alone: one scope, rate = regressed / observed resolutions."""
    def build(_out, *, now=None, packs_hook=None):
        ps = packs_hook(list(packs)) if packs_hook else list(packs)
        resolved = [p for p in ps if p.status == "resolved"]
        regressed = sum(1 for p in resolved if any(q.recurrence_of == p.id for q in ps))
        m = {"prs": 3, "packs": len(resolved), "observed": len(resolved), "regressed": regressed,
             "recurrence_rate": round(regressed / len(resolved), 4), "unproven": 0}
        return {"by_scope": {"r1/fail_open/claude-code:test": m},
                "recurrence": {"regressed": regressed, "rate": m["recurrence_rate"]}}
    return build


def test_what_if_links_the_misses_and_reports_threshold_crossings_and_steps(tmp_path: Path) -> None:
    packs = [_P(f"r{i}", "resolved") for i in range(40)] + [_P("n1", "open"), _P("n2", "open"),
                                                             _P("n3", "open", recurrence_of="r9")]
    res = rl.what_if(tmp_path, {"n1": "r1", "n2": "r2", "n3": "r3"}, build=_fake_build(packs))
    (scope,) = res["scopes_changed"]
    assert scope["regressed"] == [1, 3]  # n3 already links r9: its link is kept, not replaced
    assert scope["recurrence_rate"] == [0.025, 0.075] and scope["crosses_threshold"] is True
    assert res["scopes_crossing"] == ["r1/fail_open/claude-code:test"]
    assert res["overall_regressed"] == [1, 3]
    # 3 of 20 PRs: the scope holds its level either way, so no verdict flips; the step is reported
    assert scope["step"][0] == scope["step"][1] and res["verdict_flips"] == []
    assert not list(tmp_path.iterdir())  # writes nothing


def test_missed_links_come_only_from_same_issue_labels(tmp_path: Path) -> None:
    _queue(tmp_path, [_item("a>b", d=0.1), _item("c>d", d=0.1)])
    labels = {"a>b": {"label": "same_issue", "at": ""}, "c>d": {"label": "same_area_other_issue", "at": ""}}
    assert rl.missed_links(tmp_path, labels) == {"b": "a"}


def test_no_status_metric_or_autonomy_path_reads_the_labels() -> None:
    root = Path(__file__).resolve().parents[1] / "auditor"
    for mod in ("agent_pack", "finding_match", "trust_metrics", "autonomy", "pack_gc", "evidence", "suspension"):
        assert "recurrence_labels" not in (root / f"{mod}.py").read_text(encoding="utf-8").replace(
            "``recurrence_labels.what_if``", ""), mod


# --- the API ----------------------------------------------------------------------------------------------------

def test_label_endpoints(client, tmp_path: Path) -> None:
    assert client.get("/audit/recurrence-labels.json").status_code == 404
    assert client.get("/ui/recurrence-labels").status_code == 200
    _queue(tmp_path, [_item("a>b", d=0.1)])
    q = client.get("/audit/recurrence-labels.json").json()
    assert q["labelled"] == 0 and "distance" not in q["items"][0]
    r = client.post("/audit/recurrence-labels", json={"pair_id": "a>b", "label": "same_issue"})
    assert r.status_code == 200 and r.json()["labelled"] == 1
    assert rl.load_labels()["a>b"]["label"] == "same_issue"  # in AI_AUDIT_EVAL_DIR (a temp dir under test)
    assert client.post("/audit/recurrence-labels", json={"pair_id": "a>b", "label": "bogus"}).status_code == 422
    assert client.post("/audit/recurrence-labels", json={"pair_id": "x>y", "label": "unrelated"}).status_code == 404


def test_saving_a_label_needs_the_token(client, tmp_path: Path, monkeypatch) -> None:
    _queue(tmp_path, [_item("a>b", d=0.1)])
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret-token-value")
    assert client.post("/audit/recurrence-labels", json={"pair_id": "a>b", "label": "unrelated"}).status_code == 401
    ok = client.post("/audit/recurrence-labels", json={"pair_id": "a>b", "label": "unrelated"},
                     headers={"X-API-Token": "s3cret-token-value"})
    assert ok.status_code == 200


def test_labelling_minutes_count_only_this_queues_labels(tmp_path: Path) -> None:
    """pack-ai-code-auditor-e3074b9094: labels left from another queue inflated labelling_minutes."""
    _queue(tmp_path, [_item("a0>b0", d=0.1), _item("a1>b1", d=0.1)])
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    labels = {"a0>b0": {"label": "same_issue", "at": t0.isoformat()},
              "a1>b1": {"label": "unrelated", "at": (t0 + timedelta(minutes=2)).isoformat()},
              "old>x": {"label": "unrelated", "at": (t0 + timedelta(minutes=4)).isoformat()}}
    assert rl.report(tmp_path, labels)["labelling_minutes"] == 2.0
