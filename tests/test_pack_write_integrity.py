"""Pack writers can't overwrite each other: GC vs a claim, two claims, and readers vs half a file."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from auditor import agent_pack, pack_gc
from auditor.agent_pack import (
    PackStatusConflict, ingest_packs_to_rag, load_pack, rebuild_index, update_pack_status, write_pack,
)
from tests.test_agent_pack import _client, _mk_pack


def _seed(out: Path, *ids: str) -> None:
    for pid in ids:
        write_pack(_mk_pack(pid), out)
    rebuild_index(out)


def test_gc_never_overwrites_a_claim_that_lands_mid_apply(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path, "pack-a")
    loaded, real_load = threading.Event(), agent_pack.load_pack

    def slow_load(out, pid):
        data = real_load(out, pid)
        if threading.current_thread().name == "gc":
            loaded.set()
            threading.Event().wait(0.5)  # the window between GC's check and its write
        return data

    monkeypatch.setattr(agent_pack, "load_pack", slow_load)
    closure = pack_gc.Closure("pack-a", "argus-cortex", "x.py", "t", "nightly", "not_rescanned", "gone")
    outcome: dict[str, object] = {}

    def run_gc() -> None:  # a crash in the thread must fail the test, not vanish
        try:
            outcome["closed"] = pack_gc.apply(tmp_path, [closure])
        except BaseException as exc:  # noqa: BLE001 — re-raised below
            outcome["error"] = exc

    gc = threading.Thread(target=run_gc, name="gc")
    gc.start()
    assert loaded.wait(5)
    update_pack_status(tmp_path, "pack-a", "claimed", "agent A")  # waits for GC's lock, then lands
    gc.join(5)
    assert not gc.is_alive(), "GC hung"
    if "error" in outcome:
        raise outcome["error"]
    assert outcome["closed"] == 1  # GC really wrote its closure (a no-op apply can't pass)...
    final = real_load(tmp_path, "pack-a")
    assert final["status"] == "claimed"  # ...and the claim landed after it; without the lock: obsolete
    assert [h["status"] for h in final["status_history"]][-2:] == ["obsolete", "claimed"]


def test_a_second_claim_gets_409_unless_forced(tmp_path: Path, monkeypatch) -> None:
    _seed(tmp_path, "pack-a")
    client = _client(tmp_path, monkeypatch)
    first = client.post("/audit/packs/pack-a/status", json={"status": "claimed", "note": "agent A"})
    assert first.status_code == 200
    second = client.post("/audit/packs/pack-a/status", json={"status": "claimed", "note": "agent B"})
    assert second.status_code == 409
    assert second.json()["detail"]["status"] == "claimed" and "agent A" in second.json()["detail"]["status_note"]
    assert second.json()["detail"]["status_note"].startswith("```untrusted-repo-data")  # the holder wrote it
    assert load_pack(tmp_path, "pack-a")["status_note"] == "agent A"  # B wrote nothing
    forced = client.post("/audit/packs/pack-a/status", json={"status": "claimed", "note": "B", "force": True})
    assert forced.status_code == 200
    # explicit compare-and-set on any transition
    cas = client.post("/audit/packs/pack-a/status", json={"status": "wontfix", "expect_status": ["in_progress"]})
    assert cas.status_code == 409


def test_concurrent_claims_have_exactly_one_winner(tmp_path: Path) -> None:
    _seed(tmp_path, "pack-a")
    wins: list[str] = []

    def claim(name: str) -> None:
        try:
            update_pack_status(tmp_path, "pack-a", "claimed", name, expect=agent_pack.CLAIMABLE_STATUSES)
            wins.append(name)
        except PackStatusConflict:
            pass

    threads = [threading.Thread(target=claim, args=(f"agent-{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(wins) == 1 and load_pack(tmp_path, "pack-a")["status_note"] == wins[0]


BASE = "https://audit.example"


def _stub_world(tmp_path: Path, monkeypatch, *repos: str) -> dict[str, str]:
    """A config of *repos* whose briefings are the returned dict's texts; one with no text raises."""
    texts = {name: f"briefing of {name}" for name in repos}
    for name in repos:
        (tmp_path / "src" / name).mkdir(parents=True)
    cfg = SimpleNamespace(
        architecture_memory_path=str(tmp_path / "none.md"),
        repos=[SimpleNamespace(name=n, enabled=True, branch="dev", path=str(tmp_path / "src" / n)) for n in repos])
    monkeypatch.setattr("auditor.config.load_ecosystem_config", lambda: cfg)
    monkeypatch.setattr("auditor.repo_resolver.resolve_repo_path", lambda repo: Path(repo.path))
    monkeypatch.setattr("auditor.ecosystem_briefing.build_repo_briefing", lambda name, *a, **k: texts[name])
    return texts


def _emit_world(out: Path, **kw) -> list[str]:
    return [p.work_item_id for p in agent_pack.emit_world_model_packs(
        output_dir=out, public_base_url=BASE, include_ecosystem=False, include_memory=False, **kw)]


def _index(out: Path) -> dict:
    doc = json.loads((agent_pack.packs_dir(out) / "INDEX.json").read_text(encoding="utf-8"))
    doc.pop("updated_at")
    return doc


@pytest.mark.parametrize("path", ["gc", "emit", "guard", "world"])
def test_writers_patch_the_index_instead_of_rebuilding(tmp_path: Path, monkeypatch, path: str) -> None:
    from auditor import class_packs
    from auditor.contracts import Finding

    _seed(tmp_path, "pack-a")
    monkeypatch.setattr(agent_pack, "rebuild_index", lambda *a, **k: pytest.fail("full rebuild on a write path"))
    if path == "gc":
        closure = pack_gc.Closure("pack-a", "argus-cortex", "x.py", "t", "nightly", "not_rescanned", "gone")
        assert pack_gc.apply(tmp_path, [closure]) == 1
    elif path == "emit":
        f = Finding(id="f1", repo="argus-cortex", file_path="a.py", line=1, severity="HIGH", type="bug", title="t",
                    description="d", evidence="e", recommendation="r", source="llm")
        [emitted] = agent_pack.emit_packs_from_findings([f], output_dir=tmp_path)
    elif path == "world":  # what the refresh after every audited merge calls
        _stub_world(tmp_path, monkeypatch, "argus-cortex")
        assert _emit_world(tmp_path) == ["pack-world-argus-cortex"]
    else:
        pk = _mk_pack("pack-class-x")
        pk.kind = class_packs.KIND
        write_pack(pk, tmp_path)
        class_packs.record_guard(tmp_path, "pack-class-x", repo="r", commit="abcdef1000000000000000000000000000000000", proof_test="tests/t.py",
                                 fixtures=[])
    entries = {e["id"]: e for e in agent_pack.list_packs(tmp_path, limit=100)}
    assert "pack-a" in entries  # untouched entries survive the patch
    # ...and the write reached the index (a writer that skipped the index update fails here)
    if path == "gc":
        assert entries["pack-a"]["status"] == "obsolete"
    elif path == "emit":
        assert entries[emitted.work_item_id]["file_path"] == "a.py"
    elif path == "world":
        assert entries["pack-world-argus-cortex"]["layer"] == "world_model"
    else:
        assert entries["pack-class-x"]["status"] == "in_progress"  # guard recorded on an open class pack


def test_a_gc_write_that_raises_still_leaves_the_closed_pack_in_the_index(tmp_path: Path, monkeypatch) -> None:
    """A pack written closed must reach INDEX.json even when its write raises: the next pass only picks
    open packs out of the index, so an entry left saying "open" would never be repaired."""
    _seed(tmp_path, "pack-a", "pack-b")
    real_write, failed = agent_pack.write_pack, []

    def write_then_fail(pack, out, **kw):
        written = real_write(pack, out, **kw)
        if pack.work_item_id == "pack-b" and not failed:
            failed.append(pack.work_item_id)  # once: a retry would otherwise fail forever
            raise OSError("disk full after the pack was replaced")
        return written

    monkeypatch.setattr(agent_pack, "write_pack", write_then_fail)
    closures = [pack_gc.Closure(pid, "argus-cortex", "x.py", "t", "nightly", "not_rescanned", "gone")
                for pid in ("pack-a", "pack-b")]
    with pytest.raises(OSError):
        pack_gc.apply(tmp_path, closures)
    assert load_pack(tmp_path, "pack-b")["status"] == "obsolete"  # closed on disk
    entries = {e["id"]: e for e in agent_pack.list_packs(tmp_path, limit=100)}
    assert entries["pack-a"]["status"] == "obsolete" and entries["pack-b"]["status"] == "obsolete"


def test_a_world_emit_leaves_the_index_a_rebuild_would_write(tmp_path: Path, monkeypatch) -> None:
    texts = _stub_world(tmp_path, monkeypatch, "argus-cortex", "argus-lens")
    write_pack(_mk_pack("pack-a"), tmp_path)
    write_pack(_mk_pack("pack-b", repo="argus-lens"), tmp_path)
    update_pack_status(tmp_path, "pack-b", "claimed", "agent A")
    rebuild_index(tmp_path, public_base_url=BASE)

    def check() -> None:
        patched = _index(tmp_path)
        rebuild_index(tmp_path, public_base_url=BASE)
        assert patched == _index(tmp_path)

    _emit_world(tmp_path, repos=["argus-lens"])  # a new pack
    check()
    _emit_world(tmp_path)  # one new, one replaced
    check()
    texts["argus-lens"] = "a changed briefing"
    _emit_world(tmp_path, repos=["argus-lens"], run_id="r2")
    check()
    entries = {e["id"]: e for e in _index(tmp_path)["packs"]}
    assert set(entries) == {"pack-a", "pack-b", "pack-world-argus-cortex", "pack-world-argus-lens"}
    assert entries["pack-world-argus-lens"]["run_id"] == "r2"
    assert load_pack(tmp_path, "pack-world-argus-lens")["narrative"]["description"] == "a changed briefing"


@pytest.mark.parametrize("broken", [None, '{"packs": [', '{"packs": "x"}'])
def test_a_world_emit_repairs_a_missing_or_corrupt_index(tmp_path: Path, monkeypatch, broken: str | None) -> None:
    _stub_world(tmp_path, monkeypatch, "argus-cortex")
    write_pack(_mk_pack("pack-a"), tmp_path)
    if broken is not None:
        (agent_pack.packs_dir(tmp_path) / "INDEX.json").write_text(broken, encoding="utf-8")
    _emit_world(tmp_path)
    assert {e["id"] for e in _index(tmp_path)["packs"]} == {"pack-a", "pack-world-argus-cortex"}


def test_a_world_emit_locks_only_its_writes(tmp_path: Path, monkeypatch) -> None:
    """Briefings take seconds and the RAG send is a network call: a claim must not wait for either."""
    _stub_world(tmp_path, monkeypatch, "argus-cortex", "argus-lens")
    _seed(tmp_path, "pack-a")
    held = {"now": False}
    seen: list[tuple[str, bool]] = []
    real_lock = agent_pack.pack_lock

    @contextmanager
    def lock(out):
        with real_lock(out):
            seen.append(("lock", held["now"]))
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    def spy(name: str, real):
        def call(*a, **k):
            seen.append((name, held["now"]))
            return real(*a, **k)
        return call

    monkeypatch.setattr(agent_pack, "pack_lock", lock)
    monkeypatch.setattr(agent_pack, "write_pack", spy("write", agent_pack.write_pack))
    monkeypatch.setattr(agent_pack, "upsert_index_entries", spy("index", agent_pack.upsert_index_entries))
    monkeypatch.setattr(agent_pack, "ingest_packs_to_rag", spy("ingest", lambda *a, **k: {}))
    monkeypatch.setattr("auditor.ecosystem_briefing.build_repo_briefing", spy("briefing", lambda *a, **k: "text"))
    _emit_world(tmp_path, ingest_rag=True)
    assert seen == [("briefing", False), ("briefing", False), ("lock", False), ("write", True), ("write", True),
                    ("index", True), ("ingest", False)]


def test_a_briefing_that_raises_leaves_every_world_pack_as_it_was(tmp_path: Path, monkeypatch) -> None:
    texts = _stub_world(tmp_path, monkeypatch, "argus-cortex", "argus-lens")
    _seed(tmp_path, "pack-a")
    before = _index(tmp_path)
    del texts["argus-lens"]
    with pytest.raises(KeyError):
        _emit_world(tmp_path)
    assert load_pack(tmp_path, "pack-world-argus-cortex") is None and _index(tmp_path) == before


def test_rag_send_names_each_doc_once(tmp_path: Path, monkeypatch) -> None:
    sent: list[list[str]] = []
    monkeypatch.setattr("auditor.rag_client.post_documents", lambda docs, **kw: sent.append([d["id"] for d in docs]) or {})
    monkeypatch.setattr("auditor.rag_client.record_sent", lambda *a, **k: None)
    monkeypatch.setattr("auditor.rag_client.recorded_ids", lambda *a, **k: set())
    monkeypatch.setattr("auditor.rag_client.retire", lambda *a, **k: {})
    a1, a2 = _mk_pack("pack-a", title="first"), _mk_pack("pack-a", title="second")
    ingest_packs_to_rag([a1, a2], output_dir=tmp_path)
    assert sent and all(len(ids) == len(set(ids)) for ids in sent)
