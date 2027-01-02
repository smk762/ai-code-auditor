"""Fresh blind held-out set for the finding classifier: sampling, blindness, gold rows, promotion. Synthetic data."""
from __future__ import annotations

import inspect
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


def test_settle_hoists_missed_membership_set() -> None:
    source = inspect.getsource(cg.build_settle)
    assert "missed_set = set(missed)" in source
    assert "pid not in missed_set" in source
    assert "pid not in set(missed)" not in source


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


def test_a_settle_file_of_the_wrong_shape_is_not_a_round(client, monkeypatch, tmp_path: Path) -> None:
    """Valid JSON that isn't an object (a list here) is a corrupt round, not a crash: load_settle says None."""
    out, ed = _world(tmp_path)
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    ids = [it["id"] for it in cg.build_queue(out, n=2)["items"]]
    for pid in ids:
        cg.save_label(pid, "ssrf")
    for m in llm.MODELS:
        llm.save_gold_preds(out, [{"id": p} for p in ids], m, ["injection", "ssrf"])
    got = cg.build_settle(out)["ids"]
    (ed / cg.SETTLE_NAME).write_text(json.dumps(["not", "a", "round"]), encoding="utf-8")
    assert cg.load_settle(ed) is None
    assert client.get("/audit/class-gold.json?settle=1").json()["items"] == []  # an unreadable round shows nothing
    assert cg.build_settle(out)["ids"] == got  # built again from the scored set instead of raising


def test_an_empty_blind_set_is_not_complete(tmp_path: Path, monkeypatch) -> None:
    """``{"items": []}`` is a queue, but not a finished set: promote must not rewrite gold, settle must not score it."""
    import cli

    ed = tmp_path / "gold"
    ed.mkdir()
    monkeypatch.setenv("AI_AUDIT_EVAL_DIR", str(ed))
    monkeypatch.setattr(cli, "_output_dir_default", lambda: str(tmp_path))
    cg.queue_path(ed).write_text(json.dumps({"set": "test2", "items": []}), encoding="utf-8")
    gold = ed / "finding_classes_test.jsonl"
    before = json.dumps({"id": "p0", "title": "x", "label": "ssrf", "set": "test"}) + "\n"
    gold.write_text(before, encoding="utf-8")

    parser = cli._build_parser()
    for argv in (["eval", "classes", "--promote"], ["eval", "classes", "--settle"]):
        with pytest.raises(SystemExit, match="isn't complete"):
            cli._run_eval_classes(parser.parse_args(argv))
    assert gold.read_text(encoding="utf-8") == before
    assert not (ed / cg.SETTLE_NAME).exists()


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


def test_save_label_during_promote_keeps_both(tmp_path: Path, monkeypatch) -> None:
    import fcntl
    import threading

    # 1. save_label mid-read while promote runs: promote waits for the lock so save_label can't clobber it.
    out, ed = _world(tmp_path / "save_first")
    q = cg.build_queue(out, n=2, directory=ed)
    a, b = (it["id"] for it in q["items"])
    cg.save_label(a, "ssrf", directory=ed)
    cg.save_label(b, "ssrf", directory=ed)

    real_load = cg.load_labels
    entered = threading.Event()
    release_save = threading.Event()
    promote_started = threading.Event()
    promote_loaded = threading.Event()

    def slow_load(directory=None):
        got = real_load(directory)
        if threading.current_thread().name == "save-label":
            entered.set()
            release_save.wait(timeout=2)
        else:
            promote_loaded.set()
        return got

    monkeypatch.setattr(cg, "load_labels", slow_load)
    errors: list[BaseException] = []

    def run(fn) -> None:
        try:
            fn()
        except (KeyError, ValueError, OSError) as exc:
            errors.append(exc)

    t_save = threading.Thread(name="save-label", target=run,
                               args=(lambda: cg.save_label(a, "injection", directory=ed),))
    t_save.start()
    assert entered.wait(timeout=2)
    def run_promote() -> None:
        promote_started.set()
        run(lambda: cg.promote(ed))

    t_promote = threading.Thread(name="promote", target=run_promote)
    t_promote.start()
    assert promote_started.wait(timeout=2)
    # save_label is still inside its critical section: promote must not even load the labels snapshot.
    assert not promote_loaded.wait(timeout=0.15)
    assert t_save.is_alive()
    release_save.set()
    t_save.join(timeout=8)
    t_promote.join(timeout=8)
    assert errors == [] and not t_save.is_alive() and not t_promote.is_alive()

    rows = {r["id"]: r for r in review.load_gold(ed, reviewed=False)}
    assert (rows[a]["label"], rows[a]["set"]) == ("injection", "test")
    assert rows[b]["set"] == "test" and rows["p0"]["set"] == "dev"

    # 2. promote mid-read while save_label runs: save_label waits for the lock so promote can't drop the new label.
    monkeypatch.setattr(cg, "load_labels", real_load)
    out2, ed2 = _world(tmp_path / "promote_first")
    q2 = cg.build_queue(out2, n=2, directory=ed2)
    a2, b2 = (it["id"] for it in q2["items"])
    cg.save_label(a2, "ssrf", directory=ed2)
    cg.save_label(b2, "ssrf", directory=ed2)
    mine2 = cg.labels_path(ed2)
    real_read = Path.read_text
    promote_read = threading.Event()
    save_launched = threading.Event()
    reads = 0

    def slow_read(self: Path, *args, **kwargs) -> str:
        nonlocal reads
        txt = real_read(self, *args, **kwargs)
        if self == mine2:
            reads += 1
            # load_labels reads bytes (a bad byte must not hide the file). This read_text is promote's rewrite.
            if reads == 1:
                promote_read.set()
                save_launched.wait(timeout=0.3)
        return txt

    monkeypatch.setattr(Path, "read_text", slow_read)
    t_p2 = threading.Thread(target=run, args=(lambda: cg.promote(ed2),))
    t_p2.start()
    assert promote_read.wait(timeout=2)
    t_s2 = threading.Thread(target=run, args=(lambda: cg.save_label(a2, "injection", directory=ed2),))
    t_s2.start()
    t_s2.join(timeout=0.15)
    assert t_s2.is_alive()  # blocked on promote's lock, not racing into the file
    save_launched.set()
    t_p2.join(timeout=8)
    t_s2.join(timeout=8)
    assert errors == [] and not t_p2.is_alive() and not t_s2.is_alive()

    rows2 = {r["id"]: r for r in review.load_gold(ed2, reviewed=False)}
    assert rows2[a2]["label"] == "injection"
    assert rows2[b2]["set"] == "test" and rows2["p0"]["set"] == "dev"

    # 3. Cross-process lock: promote takes the same .lock file as save_label and waits while it is held.
    monkeypatch.setattr(Path, "read_text", real_read)
    out3, ed3 = _world(tmp_path / "flock")
    q3 = cg.build_queue(out3, n=2, directory=ed3)
    for it in q3["items"]:
        cg.save_label(it["id"], "ssrf", directory=ed3)
    lock_file = cg.labels_path(ed3).with_name(cg.labels_path(ed3).name + ".lock")
    with open(lock_file, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            t_locked = threading.Thread(target=run, args=(lambda: cg.promote(ed3),))
            t_locked.start()
            t_locked.join(timeout=0.15)
            assert t_locked.is_alive()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    t_locked.join(timeout=8)
    assert errors == [] and not t_locked.is_alive()
    rows3 = {r["id"]: r for r in review.load_gold(ed3, reviewed=False)}
    assert {rows3[it["id"]]["set"] for it in q3["items"]} == {"test"} and rows3["p0"]["set"] == "dev"


def test_promote_backup_keeps_the_source_bytes_including_crlf(tmp_path: Path) -> None:
    # pack-ai-code-auditor-5f830aad8d: read_text/write_text rewrites CRLF as LF, so the .bak was not the file.
    out, ed = _world(tmp_path)
    cg.build_queue(out, n=1, directory=ed)
    cg.save_label(cg.page_queue(ed)["items"][0]["id"], "ssrf", directory=ed)
    gold = ed / "finding_classes_test.jsonl"
    raw = gold.read_bytes().replace(b"\n", b"\r\n")
    assert b"\r\n" in raw
    gold.write_bytes(raw)
    mode = gold.stat().st_mode & 0o777
    assert cg.promote(ed)["test_to_dev"] >= 1
    bak = ed / "finding_classes_test.jsonl.bak"
    assert bak.read_bytes() == raw
    assert (bak.stat().st_mode & 0o777) == mode


def test_promote_backup_fsyncs_bytes_before_replacing_a_temp_in_the_same_directory(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-2ff53780e7: the backup name is now claimed with os.link, still only from a temp file
    # in the same directory, and the bytes are fsynced before that name exists, so a crash leaves no backup under it.
    import os
    import stat

    out, ed = _world(tmp_path)
    cg.build_queue(out, n=1, directory=ed)
    cg.save_label(cg.page_queue(ed)["items"][0]["id"], "ssrf", directory=ed)
    gold = ed / "finding_classes_test.jsonl"
    raw = gold.read_bytes().replace(b"\n", b"\r\n")
    gold.write_bytes(raw)
    events: list[str | tuple[str, Path, Path]] = []
    real_fsync, real_link = os.fsync, os.link

    def fsync(fd: int) -> None:
        events.append("fsync-dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync-file")
        real_fsync(fd)

    def link(src_name, dst_name, **kwargs) -> None:
        events.append(("link", Path(src_name), Path(dst_name)))
        real_link(src_name, dst_name, **kwargs)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "link", link)
    assert cg.promote(ed)["test_to_dev"] >= 1
    bak = ed / "finding_classes_test.jsonl.bak"
    assert bak.read_bytes() == raw
    idx = next(i for i, item in enumerate(events) if isinstance(item, tuple) and item[2] == bak)
    assert "fsync-file" in events[:idx]
    _kind, tmp, final = events[idx]
    assert final == bak and tmp.parent == gold.parent and tmp != bak and not tmp.exists()


def test_a_failed_promote_backup_does_not_claim_the_bak_name(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A crash after the name is claimed used to leave a partial .bak; the next run skipped to .bak.N+1.
    import os

    out, ed = _world(tmp_path)
    cg.build_queue(out, n=1, directory=ed)
    cg.save_label(cg.page_queue(ed)["items"][0]["id"], "ssrf", directory=ed)
    gold = ed / "finding_classes_test.jsonl"
    raw = gold.read_bytes()
    real_link = os.link

    def fail_link(src_name, dst_name, **kwargs) -> None:
        raise OSError("backup link failed")

    monkeypatch.setattr(os, "link", fail_link)
    with pytest.raises(OSError, match="backup link failed"):
        cg.promote(ed)
    names = {p.name for p in ed.iterdir()}
    assert not any(n.endswith(".bak") or ".bak." in n or n.endswith(".tmp") for n in names)
    assert gold.read_bytes() == raw
    monkeypatch.setattr(os, "link", real_link)
    cg.promote(ed)
    assert (ed / "finding_classes_test.jsonl.bak").read_bytes() == raw
    assert not (ed / "finding_classes_test.jsonl.bak.2").exists()


def test_a_promotion_that_loses_the_backup_name_race_does_not_overwrite_the_other_backup(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-2ff53780e7: the name was picked by dest.exists() and then taken with os.replace, so a
    # backup another process named in between was silently replaced and lost. The name is claimed, not asserted.
    import os

    out, ed = _world(tmp_path)
    cg.build_queue(out, n=1, directory=ed)
    cg.save_label(cg.page_queue(ed)["items"][0]["id"], "ssrf", directory=ed)
    gold = ed / "finding_classes_test.jsonl"
    raw = gold.read_bytes()
    bak = ed / "finding_classes_test.jsonl.bak"  # free when the name is picked
    real_link = os.link

    def raced_link(src, dst, **kwargs):
        if Path(dst) == bak:  # the other writer claims that free name first, then ours asks for it
            bak.write_text("the other writer's backup\n", encoding="utf-8")
            raise FileExistsError(17, "File exists")
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", raced_link)
    assert cg.promote(ed)["test_to_dev"] >= 1
    assert bak.read_text(encoding="utf-8") == "the other writer's backup\n"  # not replaced
    assert (ed / "finding_classes_test.jsonl.bak.2").read_bytes() == raw  # our backup took the next free name
    assert {p.name for p in ed.iterdir() if ".bak" in p.name or p.name.endswith(".tmp")} == {
        "finding_classes_test.jsonl.bak", "finding_classes_test2.jsonl.bak",
        "finding_classes_test.jsonl.bak.2"}  # the other writer's backup, ours, and no temp file left behind


def test_gold_write_fsyncs_before_the_rename(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # pack-ai-code-auditor-15398f36d3: write_text + replace left the gold file undurable.
    # pack-ai-code-auditor-584881bf3f: os.fsync having been called is not enough. The temp file's own fd
    # must be fsynced before os.replace; a later fsync of only the parent directory leaves the bytes undurable.
    import os
    import stat

    out, ed = _world(tmp_path)
    q = cg.build_queue(out, n=1, directory=ed)
    events: list[tuple] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        st = os.fstat(fd)
        kind = "fsync-dir" if stat.S_ISDIR(st.st_mode) else "fsync-file"
        events.append((kind, st.st_dev, st.st_ino))
        real_fsync(fd)

    def replace(src_name, dst_name) -> None:
        st = os.stat(src_name)
        events.append(("replace", Path(src_name), Path(dst_name), st.st_dev, st.st_ino))
        real_replace(src_name, dst_name)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    cg.save_label(q["items"][0]["id"], "ssrf", directory=ed)
    gold = cg.labels_path(ed)
    assert gold.is_file() and "ssrf" in gold.read_text(encoding="utf-8")
    idx = next(i for i, item in enumerate(events) if item[0] == "replace" and item[2] == gold)
    _kind, tmp, final, dev, ino = events[idx]
    assert any(e[0] == "fsync-file" and e[1] == dev and e[2] == ino for e in events[:idx])
    assert final == gold and tmp.parent == gold.parent and tmp != gold and not tmp.exists()


def test_non_object_label_lines_do_not_drop_the_rest(tmp_path: Path) -> None:
    ed = tmp_path / "gold"
    ed.mkdir()
    good = {"id": "valid", "label": "ssrf"}
    (ed / "finding_classes_test2.jsonl").write_text(
        "[]\n\"abc\"\n42\nnull\n" + json.dumps({"id": ["unhashable"]}) + "\n"
        + json.dumps({"id": {"unhashable": True}}) + "\n"
        + json.dumps(good) + "\n",
        encoding="utf-8",
    )
    assert cg.load_labels(ed) == {"valid": good}


def test_one_bad_label_line_does_not_drop_the_rest(tmp_path: Path) -> None:
    """A truncated JSONL line, or a row with no id, must not hide every other saved label."""
    ed = tmp_path / "gold"
    ed.mkdir()
    good = {"id": "p1", "title": "ok", "desc": "d", "path": "a.py", "label": "ssrf", "set": "test2"}
    also = {"id": "p2", "title": "also", "desc": "d2", "path": "b.py", "label": "race_condition", "set": "test2"}
    (ed / cg.QUEUE_NAME).write_text(json.dumps({
        "set": "test2",
        "generated_at": "2020-01-01T00:00:00+00:00",
        "items": [{"id": "p1", "title": "ok", "desc": "d", "path": "a.py"},
                  {"id": "p2", "title": "also", "desc": "d2", "path": "b.py"}],
    }), encoding="utf-8")
    # The file the labeller wrote, plus a partial trailing line, a row missing "id", and a cut multi-byte.
    (ed / "finding_classes_test2.jsonl").write_bytes(
        (json.dumps(good) + "\n"
         + '{"id": "torn", "label": "ssr' + "\n"
         + json.dumps({"title": "no id", "label": "ssrf"}) + "\n"
         + json.dumps(also) + "\n").encode("utf-8")
        + b'{"id": "cut", "title": "\xff'
    )
    assert cg.load_labels(ed) == {"p1": good, "p2": also}
    page = cg.page_queue(ed)
    assert page is not None and [it["label"] for it in page["items"]] == ["ssrf", "race_condition"]
    # A file with no readable row is still an error, not an empty set.
    (ed / "finding_classes_test2.jsonl").write_text("{half written\n", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        cg.load_labels(ed)
