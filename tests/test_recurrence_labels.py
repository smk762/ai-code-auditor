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
    side = {"line": 1, "finding_type": "bug", "finding_class": "", "detected_at": "2026-12-01", "resolved_at": "",
            "description": ""}
    return {"pair_id": pid, "repo": repo, "distance": d, "same_file": same_file,
            "resolved": {**side, "pack_id": old, "title": f"t {old}", "status": "resolved", "path": "a.py"},
            "later": {**side, "pack_id": new, "title": f"t {new}", "status": "open",
                      "path": "a.py" if same_file else "b.py"}}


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
    # 100 sampled, 60 with a candidate. 55 labelled unrelated; the unclear pair and the four unlabelled
    # pairs are left out of the hit rate. missed_share = P(candidate) x hit rate, and P(candidate) = 60/100
    # is known exactly, so missed_share_ci95 is that hit rate's Wilson interval scaled by 0.6 — not the raw
    # interval on 0/55. For zero successes the Wilson upper bound is z²/(n+z²) ≈ 0.065, which is not < 0.05;
    # only the candidate-rate scaling puts the share's upper bound under KILL_SHARE. Not a finite-population
    # correction: the candidate rate is a known factor, not a shrinkage of the binomial standard error.
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(60)]
    sampled = 100
    n = 55
    _queue(tmp_path, items, sampled=sampled)
    labels = {f"a{i}>b{i}": {"label": "unrelated", "at": ""} for i in range(n)}
    labels["a55>b55"] = {"label": "unclear", "at": ""}
    r = rl.report(tmp_path, labels)
    with_candidate = len(items) / sampled
    z2 = 1.96 ** 2  # same z as rl.wilson
    hit_hi = round(z2 / (n + z2), 4)
    assert rl.wilson(0, n) == (0.0, hit_hi)
    expected_ci = (0.0, round(with_candidate * hit_hi, 4))
    assert r["n"] == n and r["hit_rate"] == 0.0 and r["hit_rate_ci95"] == (0.0, hit_hi)
    assert r["missed_share"] == 0.0 and r["with_candidate"] == round(with_candidate, 4)
    assert r["missed_share_ci95"] == expected_ci
    assert hit_hi > rl.KILL_SHARE > expected_ci[1] and r["verdict"] == "stop"


def test_a_partly_labelled_queue_is_not_biased_toward_no_misses(tmp_path: Path) -> None:
    # 200 sampled, 180 with a candidate; only the first 60 pairs labelled, 12 of them hits (20%). The estimate is
    # 0.9 x 0.2 = 0.18, not 12 / (200 - 120 unlabelled) = 0.15 (counting every candidate-less pack whole).
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(180)]
    _queue(tmp_path, items, sampled=200)
    labels = {f"a{i}>b{i}": {"label": "same_issue" if i < 12 else "unrelated", "at": ""} for i in range(60)}
    r = rl.report(tmp_path, labels)
    assert r["missed_share"] == 0.18 and r["verdict"] == "continue"


def test_a_labels_entry_with_no_label_is_unlabelled_not_a_crash(tmp_path: Path) -> None:
    """pack-ai-code-auditor-ee21f2f513: ``rl.report`` indexed v["label"], so a malformed entry in
    ``AI_AUDIT_EVAL_DIR/recurrence_labels.json`` raised KeyError and ``ai-audit embeddings labels`` died."""
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(60)]
    _queue(tmp_path, items, sampled=100)
    labels = {f"a{i}>b{i}": {"label": "unrelated", "at": ""} for i in range(55)}
    # written by hand, or left half-written between the lock's read and its atomic write
    labels["a55>b55"] = {}                       # no "label" key at all
    labels["a56>b56"] = {"label": "made_up"}     # not in LABEL_CHOICES
    labels["a57>b57"] = "unrelated"              # not even a mapping
    r = rl.report(tmp_path, labels)              # KeyError before the fix
    assert r["status"] == "measured" and r["n"] == 55
    assert r["labels"] == {"same_issue": 0, "same_area_other_issue": 0, "unrelated": 55, "unclear": 0}


# --- in the gate's terms ----------------------------------------------------------------------------------------

@dataclass
class _P:
    id: str
    status: str
    recurrence_of: str = ""


def _fake_build(packs: list[_P]):
    """A trust report from links alone: one verified, mature PR per resolved pack, in one (agent, tier) unit."""
    def build(_out, *, now=None, packs_hook=None):
        from datetime import UTC, datetime, timedelta
        ps = packs_hook(list(packs)) if packs_hook else list(packs)
        resolved = [p for p in ps if p.status == "resolved"]
        back = {p.id for p in resolved if any(q.recurrence_of == p.id for q in ps)}
        base = datetime(2026, 1, 1, tzinfo=UTC)
        prs = []
        for i, p in enumerate(resolved):
            merged = base + timedelta(hours=i)
            came_back_at = merged + timedelta(minutes=30)
            prs.append({
                "url": f"u/{p.id}",
                "merged_at": merged.isoformat(),
                "attribution": "verified",
                "observed": True,
                "packs": [p.id],
                "pack_tiers": {p.id: "LOW"},
                "reverts": [], "fixes": [], "unproven": [],
                "came_back": [{"pack": p.id, "kind": "regressed", "source": "link", "at": came_back_at.isoformat()}]
                if p.id in back else []
            })
        return {"by_unit": {"claude-code:test/LOW": {"agent": "claude-code:test", "tier": "LOW", "prs": prs}},
                "recurrence": {"regressed": len(back), "rate": round(len(back) / len(resolved), 4)}}
    return build


def test_what_if_links_the_misses_and_reports_each_units_run_and_rank(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime

    from auditor import autonomy

    monkeypatch.setattr(autonomy, "load_config", lambda *a, **k: autonomy.Config(ceiling="merge", earn={
        "LOW": 30, "MEDIUM": 60, "HIGH": 150}, effectiveness_min_sample=20,
        effectiveness_tolerance={"LOW": 0.12, "MEDIUM": 0.12, "HIGH": 0.12}))
    packs = [_P(f"r{i:02d}", "resolved") for i in range(40)] + [_P("n1", "open"), _P("n2", "open"),
                                                                 _P("n3", "open", recurrence_of="r09")]
    res = rl.what_if(tmp_path, {"n1": "r01", "n2": "r32", "n3": "r03"}, build=_fake_build(packs),
                     now=datetime(2026, 12, 8, tzinfo=UTC))
    (unit,) = res["units_changed"]
    assert unit["unit"] == "claude-code:test/LOW"
    assert unit["came_back"] == [1, 3]  # n3 already links r09: its link is kept, not replaced
    assert res["overall_regressed"] == [1, 3]
    # a recurrence never breaks the harm run (40 of 30 both ways); 1/40 has a 95% upper bound of 11.3%, under the
    # 12% tolerance (merge), 3/40 one of 18.3% (unclear: pr)
    assert unit["verdict"] == ["below", "unclear"] and unit["run"] == [40, 40] and unit["rank"] == ["merge", "pr"]
    assert res["verdict_flips"] == ["claude-code:test/LOW"]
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


# --- the matched round: the matcher's own pairs -------------------------------------------------------------------

def _pv(pid: str, *, title: str, path: str = "a.py", resolved: int | None = None, detected: int = 1,
        run: str = "r1", t0: datetime = datetime(2026, 12, 1, tzinfo=UTC)):
    from auditor.trust_metrics import PackView

    hist = [{"status": "resolved", "at": (t0 + timedelta(days=resolved)).isoformat()}] if resolved is not None else []
    return PackView(id=pid, kind="bug", repo="r1", path=path, line=10, title=title,
                    status="resolved" if resolved is not None else "open", detected_at=t0 + timedelta(days=detected), run_id=run,
                    history=hist)


def _matched_round(tmp_path: Path, monkeypatch, times: dict[str, str] | None = None) -> dict[str, Any]:
    from auditor import agent_pack

    now = datetime.now(UTC)
    t0 = now - timedelta(days=22)
    packs = [_pv("old1", title="Token leaks in logs", resolved=2, t0=t0),
             _pv("new1", title="Token leaks in logs", detected=5, run="r2", t0=t0),
             _pv("old2", title="Cache never expires", resolved=2, t0=t0),
             _pv("new2", title="Upload size is unbounded", detected=4, run="r2", t0=t0),
             # a control follows the window too: its dates would tell it apart from the pairs the matcher links
             _pv("old4", title="Cache never expires", path="b.py", resolved=2, t0=now - timedelta(days=60)),
             _pv("new4", title="Upload size is unbounded", path="b.py", detected=4, run="r2", t0=now - timedelta(days=60)),
             _pv("old3", title="Scan only", resolved=2, t0=t0)]
    entries = [{"id": p.id, "repo": p.repo, "file_path": p.path, "title": p.title, "status": p.status} for p in packs]
    monkeypatch.setattr(agent_pack, "_index_entries", lambda _out: entries)
    monkeypatch.setattr(agent_pack, "load_pack", lambda _out, _pid: {})
    soon = {"fixed_at": (now - timedelta(days=20)).isoformat(), "first_at": (now - timedelta(days=18)).isoformat(),
            "at": (now - timedelta(days=18)).isoformat()}
    came_back = {"old1": {"kind": "regressed", "source": "pack", "later": "new1", **soon, **(times or {})},
                 "old3": {"kind": "regressed", "source": "scan", "later": "", **soon}}
    report = {"recurrence": {"observed": 100, "regressed": 6, "rate": 0.06}}
    return rl.build_matched(tmp_path, report_=report, came_back=came_back, packs=packs)


def test_the_matched_round_mixes_counted_pairs_with_unlinked_ones_and_hides_which(tmp_path: Path, monkeypatch) -> None:
    q = _matched_round(tmp_path, monkeypatch)
    # old3's evidence is a scan finding: no later pack to show. old2 -> new2 is the same file, unlinked: a control
    assert {it["pair_id"]: it["matched"] for it in q["items"]} == {"old1>new1": True, "old2>new2": False}
    page = rl.page_queue(tmp_path, round_="matched")
    assert page and all("matched" not in it for it in page["items"])
    assert rl.page_queue(tmp_path) is None  # round 1's queue is its own file
    rl.save_label("old1>new1", "same_area_other_issue", output_dir=tmp_path, round_="matched")
    rl.save_label("old2>new2", "same_issue", output_dir=tmp_path, round_="matched")
    assert rl.load_labels() == {}  # round 1's labels are untouched
    with pytest.raises(KeyError):
        rl.save_label("a>b", "unrelated", output_dir=tmp_path, round_="matched")
    r = rl.matched_report(tmp_path)
    assert r["matched_labelled"] == 1 and r["control_labels"] == {"same_issue": 1}
    assert r["same_issue"]["corrected_rate"] == 0.0 and r["same_area"]["corrected_rate"] == 0.06
    assert r["status"] == "insufficient"


def test_the_matched_round_samples_what_the_gate_counts_over_the_last_month(tmp_path: Path, monkeypatch) -> None:
    now = datetime.now(UTC)

    def pairs(fixed: int, back: int) -> set[str]:
        seen = (now - timedelta(days=back)).isoformat()
        times = {"fixed_at": (now - timedelta(days=fixed)).isoformat(), "first_at": seen, "at": seen}
        return {it["pair_id"] for it in _matched_round(tmp_path, monkeypatch, times)["items"] if it["matched"]}

    assert pairs(29, 25) == {"old1>new1"}
    assert pairs(40, 38) == pairs(29, 15) == pairs(3, 2) == set()  # too old, came back late, too new to count


def test_the_matched_round_shows_a_return_from_within_the_week(tmp_path: Path, monkeypatch) -> None:
    """The best match when it came back within the gate's week; else the earliest, which is what the gate counted."""
    now = datetime.now(UTC)
    early, late = (now - timedelta(days=18)).isoformat(), (now - timedelta(days=9)).isoformat()

    def shown(**c: str) -> set[str]:
        return {it["pair_id"] for it in _matched_round(tmp_path, monkeypatch, c)["items"] if it["matched"]}

    assert shown(later="new2", at=late, first_later="new1", first_at=early) == {"old1>new1"}
    assert shown(later="new1", at=(now - timedelta(days=15)).isoformat(), first_later="new2", first_at=early) == {"old1>new1"}
    # only a scan finding came first: there is no earliest pack to fall back on
    assert shown(later="new1", at=early, first_later="", first_at=early) == {"old1>new1"}
    assert shown(later="new1", at=late, first_later="", first_at=early) == set()


def test_matched_round_endpoints(client, tmp_path: Path, monkeypatch) -> None:
    assert client.get("/audit/recurrence-labels.json?round=matched").status_code == 404
    _matched_round(tmp_path, monkeypatch)
    q = client.get("/audit/recurrence-labels.json?round=matched").json()
    assert q["round"] == "matched" and len(q["items"]) == 2 and all("matched" not in it for it in q["items"])
    r = client.post("/audit/recurrence-labels", json={"pair_id": "old1>new1", "label": "same_issue", "round": "matched"})
    assert r.status_code == 200
    assert rl.load_labels(rl.labels_path("matched"))["old1>new1"]["label"] == "same_issue"


def test_the_matched_queue_file_carries_no_answer_key(tmp_path: Path, monkeypatch) -> None:
    import json as _json

    _matched_round(tmp_path, monkeypatch)
    on_disk = _json.loads((tmp_path / rl.MATCHED_NAME).read_text(encoding="utf-8"))
    assert all("matched" not in it for it in on_disk["items"])
    assert not {"rate", "regressed", "observed", "matched_pool", "control_pool"} & set(on_disk)
    rl.save_label("old1>new1", "same_issue", output_dir=tmp_path, round_="matched")
    r = rl.matched_report(tmp_path)  # scored from the key file kept beside it
    assert r["matched_labelled"] == 1 and r["rate"] == 0.06 and r["same_issue"]["corrected_rate"] == 0.06


def test_a_legacy_matched_item_without_a_pair_id_is_skipped_not_fatal(tmp_path: Path) -> None:
    """A queue written before the key had its own file carried the answer inline: an item that has no pair_id
    (or is not a record at all) is skipped, and the rest of the key still loads."""
    (tmp_path / rl.MATCHED_NAME).write_text(json.dumps({
        "generated_at": "2026-12-04T00:00:00+00:00", "observed": 100, "regressed": 6, "rate": 0.06,
        "items": [{"matched": True}, "half written", {"pair_id": "old1>new1", "matched": True},
                  {"pair_id": "old2>new2", "matched": False}]}), encoding="utf-8")
    assert rl.load_matched_key(tmp_path) == {"observed": 100, "regressed": 6, "rate": 0.06,
                                             "matched": {"old1>new1": True, "old2>new2": False}}
    # the caller of the key load survives the same queue (the seed is only in the key file)
    assert rl.fresh_round_refusal(tmp_path, 7, tmp_path / "labels_matched.json") == ""


def test_a_new_seed_draws_a_fresh_round_only_once_the_old_labels_are_moved_aside(tmp_path: Path, monkeypatch) -> None:
    q = _matched_round(tmp_path, monkeypatch)
    labels = tmp_path / "labels_matched.json"
    assert rl.fresh_round_refusal(tmp_path, q["seed"] + 1, labels) == ""  # nothing labelled yet
    labels.write_text("{}", encoding="utf-8")
    assert rl.fresh_round_refusal(tmp_path, q["seed"], labels) == ""  # the same round again keeps its labels
    assert "move it aside" in rl.fresh_round_refusal(tmp_path, q["seed"] + 1, labels)
    labels.unlink()
    assert rl.fresh_round_refusal(tmp_path, q["seed"] + 1, labels) == ""


def test_an_empty_sample_is_not_a_stop(tmp_path: Path) -> None:
    items = [_item(f"a{i}>b{i}", d=0.1) for i in range(60)]
    _queue(tmp_path, items, sampled=0)
    labels = {f"a{i}>b{i}": {"label": "unrelated", "at": ""} for i in range(60)}
    r = rl.report(tmp_path, labels)
    assert r["status"] == "insufficient" and r.get("verdict") != "stop"


def test_save_label_refuses_symlinked_lock_outside_labels_dir(tmp_path: Path) -> None:
    from argus_cortex.fs import PathRefused

    _queue(tmp_path, [_item("a>b", d=0.1)])
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched", encoding="utf-8")
    labels_dir = tmp_path / "labels"
    labels_dir.mkdir()
    target = labels_dir / "labels.json"
    (labels_dir / f".{target.name}.lock").symlink_to(outside)
    with pytest.raises(PathRefused):
        rl.save_label("a>b", "same_issue", output_dir=tmp_path, path=target)
    assert outside.read_text(encoding="utf-8") == "untouched"
