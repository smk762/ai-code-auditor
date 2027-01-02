"""A repro decision keeps the source of the tests it rested on (#261), so a fidelity label judges the test
the bar ran, not a later copy of it."""
from __future__ import annotations

import hashlib
import tracemalloc
from pathlib import Path

from auditor import evidence, repro_fidelity
from auditor import trust_metrics as tm
from auditor.agent_pack import AgentCodingPack, load_pack, record_validation_attempt, write_pack
from tests.test_agent_pack import _mk_pack
from tests.test_evidence import FIX, NEW_TEST, _post

MARK = "UNIQUE_TEST_SOURCE_MARK"


def _write(root: Path, files: dict[str, str | bytes]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text if isinstance(text, bytes) else text.encode())


# ── what is kept ─────────────────────────────────────────────────────────────

def test_the_repro_tests_files_come_first_and_the_caps_hold(tmp_path: Path) -> None:
    big = b"def test_big():\n    pass\n" + b"#" * (evidence.SOURCE_FILE_BYTES * 2)
    _write(tmp_path, {"tests/test_a.py": "def test_a():\n    pass\n", "tests/test_b.py": "def test_b():\n    pass\n",
                      "tests/test_c.py": "def test_c():\n    pass\n", "tests/test_big.py": big})
    changed = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_big.py"]
    got = evidence.repro_test_sources(tmp_path, ["tests/test_big.py::test_big"], changed)
    assert [g["path"] for g in got] == ["tests/test_big.py", "tests/test_a.py", "tests/test_b.py"]
    assert len(got) == evidence.SOURCE_FILES
    first = got[0]
    assert first["repro"] and not got[1]["repro"]
    assert first["truncated"] and len(first["source"].encode()) == evidence.SOURCE_FILE_BYTES
    assert first["sha256"] == hashlib.sha256(big).hexdigest()  # of the whole file, not the cut


def test_a_huge_test_file_is_hashed_without_holding_it(tmp_path: Path) -> None:
    size = 64 << 20
    _write(tmp_path, {"tests/test_huge.py": b""})
    with (tmp_path / "tests/test_huge.py").open("r+b") as fh:
        fh.truncate(size)  # sparse: takes no disk
    tracemalloc.start()
    try:
        got = evidence.repro_test_sources(tmp_path, [], ["tests/test_huge.py"])
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert got[0]["truncated"] and got[0]["sha256"] == hashlib.sha256(bytes(size)).hexdigest()
    assert peak < size // 8


def test_a_vitest_id_is_matched_to_its_file_and_an_escaping_path_is_skipped(tmp_path: Path) -> None:
    _write(tmp_path, {"web/src/sum.test.ts": "it('adds', () => {})\n"})
    (tmp_path.parent / "outside.test.ts").write_text("secret\n")
    got = evidence.repro_test_sources(tmp_path, ["src/sum.test.ts::adds"],
                                      ["web/src/sum.test.ts", "../outside.test.ts", "/etc/passwd"])
    assert [(g["path"], g["repro"]) for g in got] == [("web/src/sum.test.ts", True)]


def test_a_vitest_id_prefers_the_changed_project_file_and_refuses_to_guess(tmp_path: Path) -> None:
    """A root file of the same relative path doesn't win over the changed project file, and two projects'
    matches name no file rather than the first one (#a5840e0abf)."""
    _write(tmp_path, {"src/x.test.ts": "root\n", "packages/a/src/x.test.ts": "a\n", "packages/b/src/x.test.ts": "b\n"})
    got = evidence.repro_test_sources(tmp_path, ["src/x.test.ts::t"], ["packages/a/src/x.test.ts"])
    assert [(g["path"], g["repro"]) for g in got] == [("packages/a/src/x.test.ts", True)]
    both = ["packages/a/src/x.test.ts", "packages/b/src/x.test.ts"]
    got = evidence.repro_test_sources(tmp_path, ["src/x.test.ts::t"], both)
    assert [(g["path"], g["repro"]) for g in got] == [(p, False) for p in both]


def test_decide_keeps_the_changed_paths_classified_and_capped() -> None:
    changed = [f"app/m{i}.py" for i in range(evidence.CHANGED_PATHS + 5)] + ["tests/test_m.py", "README.md"]
    d = evidence.decide({"kind": "nightly", "narrative": {"finding_type": "contract"}}, tool="pytest",
                        changed=changed, repro=None, tests={"passed": 1})
    assert d.evidence["changed"] == {"tests": 1, "non_code": 1, "code": evidence.CHANGED_PATHS + 5}
    assert d.evidence["changed_paths"]["tests"] == ["tests/test_m.py"]
    assert len(d.evidence["changed_paths"]["code"]) == evidence.CHANGED_PATHS


# ── through validate_patch ───────────────────────────────────────────────────

def test_a_repro_resolution_stores_the_test_it_ran_and_the_response_leaves_it_out(mono) -> None:
    body = _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    assert body["pack"]["status"] == "resolved" and body["pack"]["evidence"] == "repro"
    assert "repro_sources" not in body["evidence"]  # the agent wrote the test; it doesn't need it back
    ev = load_pack(mono["out"], mono["pack"])["verification"]["evidence"]
    [src] = ev["repro_sources"]
    assert src["path"] == "svc/tests/test_calc.py" and src["repro"] and "def test_add" in src["source"]
    assert ev["changed_paths"] == {"tests": ["svc/tests/test_calc.py"], "non_code": [], "code": ["svc/app/calc.py"]}


def test_a_decision_that_is_not_repro_stores_no_source(mono) -> None:
    _post(patch=FIX, pack_id=mono["pack"])  # no test: unverified
    ev = load_pack(mono["out"], mono["pack"])["verification"]["evidence"]
    assert ev["kind"] == "none" and "repro_sources" not in ev


def test_the_attempt_history_does_not_grow_with_the_source(mono) -> None:
    _post(patch=FIX + NEW_TEST, pack_id=mono["pack"])
    [attempt] = load_pack(mono["out"], mono["pack"])["verification"]["attempts"]
    assert attempt["evidence"] == "repro" and "def test_add" not in str(attempt)


# ── carried, never spread ────────────────────────────────────────────────────

def _resolved_with_source(out: Path, pid: str = "pack-a") -> dict:
    write_pack(_mk_pack(pid), out)
    data = load_pack(out, pid)
    data["status"] = "resolved"
    data.setdefault("verification", {})["evidence"] = {
        "kind": "repro", "at": "2026-12-03T00:00:00+00:00", "base_sha": "abc1234",
        "repro": {"repro": ["tests/test_x.py::test_x"]},
        "repro_sources": [{"path": "tests/test_x.py", "sha256": "0" * 64, "repro": True, "truncated": False,
                           "source": f"def test_x():\n    assert {MARK}\n"}]}
    write_pack(AgentCodingPack.from_dict(data), out)
    return load_pack(out, pid)


def test_a_rescan_keeps_the_source_byte_for_byte(tmp_path: Path) -> None:
    before = _resolved_with_source(tmp_path)["verification"]["evidence"]
    write_pack(_mk_pack("pack-a"), tmp_path)  # the repo audit re-emits the finding
    assert load_pack(tmp_path, "pack-a")["verification"]["evidence"] == before


def test_rag_the_index_briefs_and_attempts_never_carry_the_source(tmp_path: Path) -> None:
    pack = AgentCodingPack.from_dict(_resolved_with_source(tmp_path))
    assert MARK not in pack.to_rag_text()
    assert MARK not in str(pack.to_index_entry(path=""))
    assert MARK not in pack.to_brief_md()
    record_validation_attempt(tmp_path, "pack-a", {"outcome": "resolved", "evidence": "repro"})
    assert MARK not in str(load_pack(tmp_path, "pack-a")["verification"]["attempts"])
    # The public wiki export reads no packs at all.
    root = Path(__file__).resolve().parent.parent
    assert "verification" not in (root / "wiki" / "public.py").read_text()


# ── the fidelity queue reads it first ────────────────────────────────────────

def test_the_queue_shows_the_stored_source_and_says_so(tmp_path: Path) -> None:
    p = tm.pack_view(_resolved_with_source(tmp_path))
    [item] = repro_fidelity.queue_items([p], mirrors={}, commits={})
    assert item["source"] == "evidence" and item["note"] == ""
    assert item["tests"] == [{"id": "tests/test_x.py::test_x", "source": f"def test_x():\n    assert {MARK}"}]


def test_a_resolution_from_before_261_falls_back_and_says_where_from(tmp_path: Path) -> None:
    data = _resolved_with_source(tmp_path)
    del data["verification"]["evidence"]["repro_sources"]
    [item] = repro_fidelity.queue_items([tm.pack_view(data)], mirrors={}, commits={})
    assert item["source"] == "none" and item["tests"] == [] and "test ids only" in item["note"]


def test_a_stored_ts_test_is_shown_whole(tmp_path: Path) -> None:
    data = _resolved_with_source(tmp_path)
    ev = data["verification"]["evidence"]
    ev["repro"] = {"repro": ["src/sum.test.ts::adds", "src/sum.test.ts::adds twice"]}
    ev["repro_sources"] = [{"path": "web/src/sum.test.ts", "source": "it('adds', () => {})\n", "repro": True}]
    [item] = repro_fidelity.queue_items([tm.pack_view(data)], mirrors={}, commits={})
    assert item["source"] == "evidence"
    assert item["tests"] == [{"id": "src/sum.test.ts::adds", "source": "it('adds', () => {})\n"}]  # the file once


def test_a_test_path_from_the_patch_never_reads_outside_the_tree(tmp_path: Path) -> None:
    """The paths come from an untrusted patch (#261): a symlink out of the tree, a `..` path, an absolute path or
    a file that isn't there is skipped, and its bytes never reach the stored evidence. Added for the surviving
    mutants of #527's mutmut run."""
    tree, secret = tmp_path / "tree", tmp_path / "suite.env"
    (tree / "tests").mkdir(parents=True)
    secret.write_text("ANTHROPIC_API_KEY=sk-secret\n")
    (tree / "tests" / "test_link.py").symlink_to(secret)
    (tree / "tests" / "test_ok.py").write_text("def test_ok():\n    pass\n")
    changed = ["tests/test_link.py", "../suite.env", str(secret), "tests/test_gone.py", "tests/test_ok.py"]
    ids = ["tests/test_link.py::test_x", "../suite.env::t", f"{secret}::t", "tests/test_gone.py::t"]
    got = evidence.repro_test_sources(tree, ids, changed)
    assert [s["path"] for s in got] == ["tests/test_ok.py"]
    assert "sk-secret" not in repr(got)


def test_test_ids_name_a_file_only_inside_the_tree() -> None:
    tree = Path(__file__).resolve().parents[1]
    assert evidence._test_file_of("/etc/passwd::t", [], tree) is None
    assert evidence._test_file_of("../x/test_a.py::t", ["../x/test_a.py"], tree) is None
    assert evidence._test_file_of("tests/test_not_there.py::t", [], tree) is None
    assert evidence._test_file_of("tests/test_repro_test_source.py::t", [], tree) == "tests/test_repro_test_source.py"


def test_a_source_exactly_at_the_limit_is_not_truncated(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_bytes(b"#" * evidence.SOURCE_FILE_BYTES)
    (tmp_path / "test_b.py").write_bytes(b"#" * (evidence.SOURCE_FILE_BYTES + 1))
    got = {s["path"]: s["truncated"] for s in evidence.repro_test_sources(tmp_path, [], ["test_a.py", "test_b.py"])}
    assert got == {"test_a.py": False, "test_b.py": True}
