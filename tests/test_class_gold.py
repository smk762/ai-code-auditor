"""Fresh blind held-out set for the finding classifier: sampling, blindness, gold rows, promotion. Synthetic data."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from auditor import class_gold as cg
from auditor import finding_class_llm as llm
from auditor import finding_class_review as review
from tests.test_pack_classes import write


def _world(tmp_path: Path) -> tuple[Path, Path]:
    out, ed = tmp_path / "out", tmp_path / "gold"
    ed.mkdir(parents=True)
    for i in range(6):
        write(out, f"p{i}", f"Finding number {i}")
    write(out, "p-empty", "  ")
    write(out, "p-world", "World model", kind="world_model")
    (ed / "finding_classes_test.jsonl").write_text(
        json.dumps({"id": "p0", "title": "Finding number 0", "label": "ssrf", "set": "test"}) + "\n"
        + json.dumps({"id": "old-dev", "title": "x", "label": "ssrf", "set": "dev"}) + "\n")
    return out, ed


def test_the_sample_skips_labelled_and_non_findings_in_a_fixed_order(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=3, directory=ed)
    ids = [it["id"] for it in q["items"]]
    assert q["candidates"] == 5 and len(ids) == 3 and not {"p0", "p-empty", "p-world"} & set(ids)
    assert [it["id"] for it in cg.build_queue(out, n=3, directory=ed)["items"]] == ids  # deterministic
    cg.save_label(ids[0], "ssrf", directory=ed)
    with pytest.raises(FileExistsError):
        cg.build_queue(out, n=3, directory=ed)  # labels refer to this queue
    assert cg.build_queue(out, n=3, directory=ed, force=True)["items"]


def test_the_page_is_blind_and_a_label_is_a_gold_row_of_its_own_set(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=2, directory=ed)
    a, b = (it["id"] for it in q["items"])
    page = cg.page_queue(ed)
    # no class, repo or model; the repo-relative path is shown so test_quality is decided by location (v4)
    assert {k for it in page["items"] for k in it} == {"id", "title", "desc", "path", "label"}
    assert cg.save_label(a, "race_condition", directory=ed)["labelled"] == 1
    with pytest.raises(KeyError):
        cg.save_label("p0", "ssrf", directory=ed)
    with pytest.raises(ValueError):
        cg.save_label(b, "bogus", directory=ed)
    gold = {r["id"]: r for r in review.load_gold(ed)}
    assert (gold[a]["label"], gold[a]["set"]) == ("race_condition", "test2")
    cg.save_label(a, "", directory=ed)
    assert a not in {r["id"] for r in review.load_gold(ed)}


def test_promote_needs_the_whole_set_and_keeps_a_backup(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=2, directory=ed)
    cg.save_label(q["items"][0]["id"], "ssrf", directory=ed)
    with pytest.raises(ValueError):
        cg.promote(ed)
    cg.save_label(q["items"][1]["id"], "unclear", directory=ed)
    before = (ed / "finding_classes_test.jsonl").read_text()
    assert cg.promote(ed) == {"test_to_dev": 1, "blind_to_test": 2}
    sets = {r["id"]: r["set"] for r in review.load_gold(ed, reviewed=False)}
    assert sets["p0"] == "dev" and sets["old-dev"] == "dev"
    assert {sets[it["id"]] for it in q["items"]} == {"test"}
    assert (ed / "finding_classes_test.jsonl.bak").read_text() == before


def test_promoting_again_keeps_the_promoted_set_held_out(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=2, directory=ed)
    for it in q["items"]:
        cg.save_label(it["id"], "ssrf", directory=ed)
    cg.promote(ed)
    assert cg.promote(ed) == {"test_to_dev": 0, "blind_to_test": 0}  # a re-run (or a retry) changes nothing
    sets = {r["id"]: r["set"] for r in review.load_gold(ed, reviewed=False)}
    assert {sets[it["id"]] for it in q["items"]} == {"test"} and sets["p0"] == "dev"


def test_the_next_set_after_a_promotion_is_its_own_and_pushes_the_last_one_to_dev(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    first = cg.build_queue(out, n=2, directory=ed)
    for it in first["items"]:
        cg.save_label(it["id"], "ssrf", directory=ed)
    cg.promote(ed)
    second = cg.build_queue(out, n=2, directory=ed)  # promoted labels don't block a new set
    assert (first["set"], second["set"]) == ("test2", "test3")
    assert not {it["id"] for it in first["items"]} & {it["id"] for it in second["items"]}  # labelled rows are gold
    assert cg.page_queue(ed)["items"][0]["label"] == "" and cg.recheck_queue(ed) == []
    cg.save_label(second["items"][0]["id"], "data_integrity", directory=ed)
    assert (ed / "finding_classes_test3.jsonl").exists() and len(cg.load_labels(ed)) == 1
    with pytest.raises(FileExistsError):
        cg.build_queue(out, n=2, directory=ed)  # unpromoted labels do
    cg.save_label(second["items"][1]["id"], "ssrf", directory=ed)
    assert cg.promote(ed) == {"test_to_dev": 2, "blind_to_test": 2}
    sets = {r["id"]: r["set"] for r in review.load_gold(ed, reviewed=False)}
    assert {sets[it["id"]] for it in first["items"]} == {"dev"}
    assert {sets[it["id"]] for it in second["items"]} == {"test"}


def test_a_recheck_picks_rows_by_label_alone_and_outranks_the_first_label(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=3, directory=ed)
    a, b, c = (it["id"] for it in q["items"])
    cg.save_label(a, "data_integrity", directory=ed)
    cg.save_label(b, "silent_failure", directory=ed)
    cg.save_label(c, "ssrf", directory=ed)
    rq = cg.recheck_queue(ed)
    assert {it["id"] for it in rq} == {a, b} and {k for it in rq for k in it} == {"id", "title", "desc", "first", "label"}
    with pytest.raises(KeyError):
        cg.save_recheck(c, "logic_error", directory=ed)
    with pytest.raises(ValueError):
        cg.save_recheck(a, "bogus", directory=ed)
    assert cg.save_recheck(a, "logic_error", directory=ed) == {"id": a, "label": "logic_error", "labelled": 1, "total": 2}
    cg.save_recheck(b, "unclear", directory=ed)
    gold = {r["id"]: r for r in review.load_gold(ed)}
    assert gold[a]["label"] == "logic_error" and gold[a]["label_first"] == "data_integrity"
    assert b not in gold and gold[c]["label"] == "ssrf"  # unclear drops it; an unqueued row is untouched
    assert {it["id"] for it in cg.recheck_queue(ed)} == {a, b}  # the queue is the first labels: answers don't move it
    cg.save_recheck(b, "", directory=ed)
    assert {r["id"]: r for r in review.load_gold(ed)}[b]["label"] == "silent_failure"


def test_the_routes(client, monkeypatch, tmp_path: Path) -> None:
    _out, ed = _world(tmp_path)
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    assert client.get("/audit/class-gold.json").status_code == 404
    q = cg.build_queue(tmp_path / "out", n=2)
    pid = q["items"][0]["id"]
    body = client.get("/audit/class-gold.json").json()
    assert len(body["items"]) == 2 and {"logic_error", "unclear", "undecodable_input"} <= {c["id"] for c in body["choices"]}
    assert client.post("/audit/class-gold", json={"id": pid, "label": "ssrf"}).json()["labelled"] == 1
    assert client.post("/audit/class-gold", json={"id": "p0", "label": "ssrf"}).status_code == 404
    assert client.post("/audit/class-gold", json={"id": pid, "label": "bogus"}).status_code == 422
    client.post("/audit/class-gold", json={"id": pid, "label": "data_integrity"})
    rc = client.get("/audit/class-gold.json?recheck=1").json()
    assert [it["id"] for it in rc["items"]] == [pid] and rc["items"][0]["first"] == "data_integrity"
    assert client.post("/audit/class-gold/recheck", json={"id": pid, "label": "logic_error"}).json()["labelled"] == 1
    assert client.post("/audit/class-gold/recheck", json={"id": "p0", "label": "ssrf"}).status_code == 404
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "s3cret-token-value")
    assert client.post("/audit/class-gold", json={"id": pid, "label": ""}).status_code == 401
    assert client.post("/audit/class-gold/recheck", json={"id": pid, "label": ""}).status_code == 401


def test_settling_mixes_misses_with_as_many_agreed_and_is_blind(client, monkeypatch, tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    q = cg.build_queue(out, n=5)
    ids = [it["id"] for it in q["items"]]
    cg.save_label(ids[0], "ssrf")
    with pytest.raises(ValueError, match="complete"):
        cg.build_settle(out)
    for pid in ids[1:]:
        cg.save_label(pid, "ssrf")
    with pytest.raises(ValueError, match="score it first"):
        cg.build_settle(out)
    rows = [{"id": pid} for pid in ids]
    for m in llm.MODELS:  # one miss, three agreed, one the classifier left unclassed
        llm.save_gold_preds(out, rows, m, ["injection", "ssrf", "ssrf", "ssrf", ""])
    got = cg.build_settle(out)["ids"]
    assert len(got) == 2 and ids[0] in got and ids[4] not in got
    assert cg.build_settle(out)["ids"] == got  # one round: a later score can't pick different rows

    items = client.get("/audit/class-gold.json?settle=1").json()["items"]
    assert [it["id"] for it in items] == got
    assert all(set(it) == {"id", "title", "desc", "path", "label"} and it["label"] == "" for it in items)
    agreed = next(p for p in got if p != ids[0])
    assert client.post("/audit/class-gold/settle", json={"id": ids[4], "label": "ssrf"}).status_code == 404
    assert client.post("/audit/class-gold/settle", json={"id": agreed, "label": ""}).status_code == 422
    assert client.post("/audit/class-gold/settle", json={"id": ids[0], "label": "injection"}).json()["labelled"] == 1
    client.post("/audit/class-gold/settle", json={"id": agreed, "label": "info_leak"})  # counts against it, too
    gold = {r["id"]: r["label"] for r in review.load_gold(ed)}
    assert (gold[ids[0]], gold[agreed]) == ("injection", "info_leak")


def test_a_stray_label_cannot_stand_in_for_an_unlabelled_queued_item(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    ids = [it["id"] for it in cg.build_queue(out, n=3, directory=ed)["items"]]
    for pid in ids[:2]:
        cg.save_label(pid, "ssrf", directory=ed)
    with cg.labels_path(ed).open("a", encoding="utf-8") as f:  # a stale row: as many labels as items, one unlabelled
        f.write(json.dumps({"id": "gone", "label": "ssrf", "set": cg.current_set(ed)}) + "\n")
    for build in (lambda: cg.build_settle(out, directory=ed), lambda: cg.promote(ed)):
        with pytest.raises(ValueError, match=f"complete.*{ids[2]}"):
            build()


def test_a_second_promotion_keeps_the_first_backup(tmp_path: Path) -> None:
    out, ed = _world(tmp_path)
    gold = ed / "finding_classes_test2.jsonl"  # rewritten by both promotions: blind -> test, then test -> dev
    seen = []
    for _ in range(2):
        q = cg.build_queue(out, n=2, directory=ed)
        for it in q["items"]:
            cg.save_label(it["id"], "ssrf", directory=ed)
        seen.append(gold.read_text())
        cg.promote(ed)
    assert gold.with_suffix(".jsonl.bak").read_text() == seen[0]
    assert gold.with_suffix(".jsonl.bak.2").read_text() == seen[1]


def test_overlapping_saves_keep_both_labels(tmp_path: Path, monkeypatch) -> None:
    import threading

    ed = tmp_path / "gold"
    ed.mkdir()
    (ed / cg.QUEUE_NAME).write_text(json.dumps({"set": "test2", "generated_at": "t", "items": [
        {"id": "a", "title": "A", "desc": "da", "path": "a.py"},
        {"id": "b", "title": "B", "desc": "db", "path": "b.py"},
    ]}))
    real = cg.load_labels
    gate = threading.Barrier(2)

    def slow(directory=None):
        got = real(directory)
        try:
            gate.wait(timeout=2)
        except threading.BrokenBarrierError:
            pass
        return got

    monkeypatch.setattr(cg, "load_labels", slow)
    errors: list[BaseException] = []

    def run(pid: str) -> None:
        try:
            cg.save_label(pid, "ssrf", directory=ed)
        except (KeyError, ValueError, OSError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(pid,)) for pid in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8)
    assert errors == [] and {t.is_alive() for t in threads} == {False}
    assert set(real(ed)) == {"a", "b"}
