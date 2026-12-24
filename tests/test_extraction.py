"""Extraction candidates become work only when approved (auditor/extraction.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from auditor import extraction as ex
from auditor.agent_pack import (
    AgentCodingPack,
    list_packs,
    load_pack,
    pack_lock,
    rebuild_index,
    update_pack_status,
    write_pack,
)


@pytest.fixture(autouse=True)
def _no_rag(monkeypatch):
    monkeypatch.setenv("AI_AUDIT_PACK_RAG_INGEST", "0")


def _cand(cid: str, units: list[tuple[str, str, str]], **kw) -> dict:
    return {"id": cid, "title": f"Extract {units[0][2]}", "extraction_score": 0.9,
            "repos_involved": sorted({r for r, _, _ in units}),
            "source_units": [{"repo": r, "path": f"/home/smk/mirrors/{r}/{p}", "symbols": [s]} for r, p, s in units],
            **kw}


SHA = [("argus-atlas", "src/argus_atlas/hashing.py", "sha256_bytes"),
       ("argus-mint", "src/argus_mint/cards.py", "sha256_hex"),
       ("argus-curator", "src/argus_curator/consent.py", "_sha256"),
       ("argus-echo", "engines/qwen/tests/test_checkpoints.py", "_sha")]
NOW = [("agent-composer", "app/util.py", "_now"), ("argus-forge", "src/f/t.py", "_now")]


@pytest.fixture
def world(tmp_path: Path) -> dict:
    """A reports dir with two candidates, mirrors holding the copies, and a decisions file."""
    out, mirrors = tmp_path / "reports", tmp_path / "mirrors"
    out.mkdir()
    for repo, path, sym in SHA + NOW:
        f = mirrors / repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"def {sym}(b):\n    return b\n")
    cands = [_cand("ext-shar-005", SHA), _cand("ext-shar-002", NOW)]
    (out / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": cands}))
    paths = {r: str(mirrors / r) for r, _, _ in SHA + NOW}
    return {"out": out, "mirrors": mirrors, "paths": paths, "decisions": tmp_path / "rules" / "d.json"}


def _approve(w: dict, cid: str = "ext-shar-005", **kw) -> dict:
    return ex.decide(w["out"], cid, "approved", repo_paths=w["paths"], path=w["decisions"], **kw)


# ── ids ──────────────────────────────────────────────────────────────────────

def test_ids_follow_the_units_not_the_rank(tmp_path: Path) -> None:
    first = [_cand("ext-shar-001", SHA), _cand("ext-shar-002", NOW)]
    ex.stabilize_ids(first, tmp_path)
    ids = {c["title"]: c["id"] for c in first}
    assert all(i.startswith("ext-") and "shar" not in i for i in ids.values())
    # next night: ranked the other way round, positional ids swapped, one copy migrated away
    second = [_cand("ext-shar-001", NOW), _cand("ext-shar-002", SHA[:3])]
    ex.stabilize_ids(second, tmp_path)
    assert {c["title"]: c["id"] for c in second} == ids


def test_a_decision_keeps_its_id_and_a_different_cluster_gets_a_new_one(tmp_path: Path) -> None:
    decisions = {"ext-shar-005": {"status": "approved", "all_units": ex.units_of(_cand("x", SHA))}}
    cands = [_cand("ext-shar-009", SHA[1:]), _cand("ext-shar-005", NOW)]
    ex.stabilize_ids(cands, tmp_path, decisions)
    assert cands[0]["id"] == "ext-shar-005"
    assert cands[1]["id"] not in ("ext-shar-005", "ext-shar-009")
    assert json.loads((tmp_path / ex.IDS_FILE).read_text())["ids"]["ext-shar-005"]


def test_the_same_units_twice_get_distinct_ids(tmp_path: Path) -> None:
    cands = [_cand("a", NOW), _cand("b", NOW)]
    ex.stabilize_ids(cands, tmp_path)
    assert cands[0]["id"] != cands[1]["id"]


def test_units_are_repo_relative_and_tolerate_odd_shapes() -> None:
    c = {"source_units": [{"repo": "r", "path": "/m/r/a.py", "symbols": "parse"}, "junk",
                          {"repo": "r", "path": "/m/r/a.py", "symbols": ["parse"]}, {"path": "no-repo.py"}]}
    assert ex.units_of(c) == [{"repo": "r", "path": "a.py", "symbol": "parse"}]


# ── decisions ────────────────────────────────────────────────────────────────

def test_approving_writes_a_pack_listing_the_suggested_copies(world: dict) -> None:
    out = _approve(world, target_module="argus_cortex.hashing", note="atlas's is canonical")
    assert out == {"id": "ext-shar-005", "decision": "approved", "pack_id": "pack-ext-shar-005",
                   "status": "open", "left": 3, "copies": 3, "done": False}
    pack = load_pack(world["out"], "pack-ext-shar-005")
    assert pack["kind"] == "extraction" and pack["repo"]["name"] == "argus-cortex"
    copies = pack["governance"]["extraction"]["copies"]
    assert {c["repo"] for c in copies} == {"argus-atlas", "argus-mint", "argus-curator"}  # the test helper is left out
    assert "argus_cortex.hashing" in pack["narrative"]["description"]
    assert "atlas's is canonical" in pack["narrative"]["description"]
    assert [e["id"] for e in list_packs(world["out"], kind="extraction")] == ["pack-ext-shar-005"]
    saved = ex.load_decisions(world["decisions"])["ext-shar-005"]
    assert saved["status"] == "approved" and len(saved["all_units"]) == 4


def test_progress_counts_a_removed_copy_as_gone_and_an_unreadable_one_as_unknown(world: dict) -> None:
    (world["mirrors"] / "argus-mint/src/argus_mint/cards.py").write_text("from argus_cortex.hashing import sha256\n")
    (world["mirrors"] / "argus-curator/src/argus_curator/consent.py").write_text("def broken(:\n")
    _approve(world)
    states = {c["repo"]: c["state"] for c in
              load_pack(world["out"], "pack-ext-shar-005")["governance"]["extraction"]["copies"]}
    assert states == {"argus-atlas": "left", "argus-mint": "gone", "argus-curator": "unknown"}


def test_progress_treats_an_unreadable_copy_as_unknown(world: dict, monkeypatch) -> None:
    target = (world["mirrors"] / "argus-atlas/src/argus_atlas/hashing.py").resolve()
    orig = Path.exists

    def exists(self: Path) -> bool:
        if self.resolve() == target:
            raise PermissionError("denied")
        return orig(self)

    monkeypatch.setattr(Path, "exists", exists)
    _approve(world)
    states = {c["repo"]: c["state"] for c in
              load_pack(world["out"], "pack-ext-shar-005")["governance"]["extraction"]["copies"]}
    assert states["argus-atlas"] == "unknown"


def test_chosen_units_must_belong_to_the_candidate_and_reach_outside_the_target(world: dict) -> None:
    with pytest.raises(ValueError, match="not units"):
        _approve(world, units=["argus-atlas:nope.py:x"])
    with pytest.raises(ValueError, match="outside the target"):
        _approve(world, units=["argus-atlas:src/argus_atlas/hashing.py:sha256_bytes"], target_repo="argus-atlas")
    with pytest.raises(ValueError, match="module"):
        _approve(world, target_module="argus_cortex; rm -rf")
    for bad in (".", ".."):  # pack-ai-code-auditor-69088dd087: path components, not repo names
        with pytest.raises(ValueError, match="repo name"):
            _approve(world, target_repo=bad)
    assert ex.decide(world["out"], "ext-nope", "approved", path=world["decisions"]) is None
    assert not world["decisions"].exists()


def test_dismissing_closes_the_pack_and_approving_again_reopens_it(world: dict) -> None:
    _approve(world)
    out = ex.decide(world["out"], "ext-shar-005", "dismissed", note="different hash inputs", path=world["decisions"])
    assert out["status"] == "wontfix"
    assert load_pack(world["out"], "pack-ext-shar-005")["status"] == "wontfix"
    _approve(world)
    assert load_pack(world["out"], "pack-ext-shar-005")["status"] == "open"


def test_a_decision_never_moves_a_pack_an_agent_holds(world: dict) -> None:
    _approve(world)
    update_pack_status(world["out"], "pack-ext-shar-005", "claimed", "agent-1")
    with pytest.raises(ex.DecisionConflict, match="claimed"):
        ex.decide(world["out"], "ext-shar-005", "dismissed", path=world["decisions"])
    with pytest.raises(ex.DecisionConflict):
        ex.withdraw(world["out"], "ext-shar-005", path=world["decisions"])
    assert load_pack(world["out"], "pack-ext-shar-005")["status"] == "claimed"
    assert ex.load_decisions(world["decisions"])["ext-shar-005"]["status"] == "approved"
    # re-approving (say, a new note) keeps the claim
    _approve(world, note="also argus-realms")
    assert load_pack(world["out"], "pack-ext-shar-005")["status"] == "claimed"


def test_withdrawing_makes_it_a_proposal_again(world: dict) -> None:
    _approve(world)
    assert ex.withdraw(world["out"], "ext-shar-005", path=world["decisions"])["pack_status"] == "obsolete"
    assert ex.load_decisions(world["decisions"]) == {}
    assert ex.withdraw(world["out"], "ext-shar-005", path=world["decisions"]) is None


def test_a_decision_outlives_its_candidate(world: dict) -> None:
    _approve(world)
    (world["out"] / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": []}))
    assert ex.decide(world["out"], "ext-shar-005", "approved", path=world["decisions"])["status"] == "open"


# ── nightly sync ─────────────────────────────────────────────────────────────

def _old_pack(out: Path, pid: str, status: str = "open") -> None:
    pack = AgentCodingPack(work_item_id=pid, kind="extraction", priority={"severity": "HIGH", "score": 0.9},
                           repo={"name": "argus-atlas"}, location={}, narrative={"title": pid}, impact={},
                           governance={}, verification={}, repair={}, provenance={})
    with pack_lock(out):
        write_pack(pack, out)
        rebuild_index(out)
    if status != "open":
        update_pack_status(out, pid, status, "agent")


def test_sync_closes_unapproved_open_packs_and_refreshes_approved_ones(world: dict) -> None:
    out = world["out"]
    _old_pack(out, "pack-ext-shar-101")
    _old_pack(out, "pack-ext-shar-102", "claimed")
    _approve(world)
    (world["mirrors"] / "argus-mint/src/argus_mint/cards.py").unlink()
    res = ex.sync_packs(out, world["paths"], path=world["decisions"])
    assert res == {"refreshed": 1, "closed": 1, "resolved": 0, "left": {"pack-ext-shar-005": 2}}
    assert load_pack(out, "pack-ext-shar-101")["status"] == "obsolete"
    assert load_pack(out, "pack-ext-shar-102")["status"] == "claimed"  # someone's work: untouched
    assert load_pack(out, "pack-ext-shar-005")["status"] == "open"
    assert load_pack(out, "pack-ext-shar-005")["governance"]["extraction"]["left"] == 2


def test_sync_with_no_decisions_file_only_closes(world: dict) -> None:
    _old_pack(world["out"], "pack-ext-shar-101")
    assert ex.sync_packs(world["out"], {}, path=world["decisions"])["closed"] == 1


def test_a_malformed_decisions_file_raises_instead_of_reading_as_none(tmp_path: Path) -> None:
    bad = tmp_path / "d.json"
    bad.write_text(json.dumps({"decisions": ["not", "a", "map"]}))
    with pytest.raises(ValueError):
        ex.load_decisions(bad)


def test_sync_resolves_a_pack_once_every_copy_is_gone_and_never_on_unknown(world: dict) -> None:
    _approve(world)
    update_pack_status(world["out"], "pack-ext-shar-005", "in_progress", "PRs open")
    for repo, path, _ in SHA[:2]:
        (world["mirrors"] / repo / path).write_text("from argus_cortex.hashing import sha256\n")
    (world["mirrors"] / SHA[2][0] / SHA[2][1]).write_text("def broken(:\n")  # unreadable: unknown
    assert ex.sync_packs(world["out"], world["paths"], path=world["decisions"])["resolved"] == 0
    assert load_pack(world["out"], "pack-ext-shar-005")["status"] == "in_progress"
    (world["mirrors"] / SHA[2][0] / SHA[2][1]).write_text("from argus_cortex.hashing import sha256\n")
    assert ex.sync_packs(world["out"], world["paths"], path=world["decisions"])["resolved"] == 1
    pack = load_pack(world["out"], "pack-ext-shar-005")
    assert pack["status"] == "resolved" and "every copy is gone" in pack["status_note"]


# ── groups (#545 task 1) ─────────────────────────────────────────────────────
# The shapes below are the ones the suite's own report holds, each marked by hand with what a
# person deciding should see: "drop" (test code only), a group name (one decision with the others
# of that name), or "alone".

WIRE = ("argus-cortex", "src/argus_cortex/wire.py"), ("argus-puppet", "src/argus_puppet/models.py")
FORK = ("argus-echo", "engines/miso/server.py"), ("voluptas", "Miso/server.py")
MARKED: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("wire", [(*WIRE[0], "Coverage"), (*WIRE[1], "Coverage")]),
    ("fork", [(*FORK[0], "_clamp"), (*FORK[1], "_clamp")]),
    ("wire", [(*WIRE[0], "_check_bbox"), (*WIRE[1], "_check_bbox")]),
    # one more file than the fork pair: a different set of copies, so a different decision
    ("alone", [(*FORK[0], "_Cap"), (*FORK[1], "_Cap"), ("argus-echo", "engines/qwen/server.py", "_Cap")]),
    ("drop", [("argus-cortex", "tests/test_schema_compat.py", "_minor"),
              ("argus-iris", "tests/test_schema_compat.py", "_minor")]),
    ("drop", [("argus-echo", "engines/miso/test_lock.py", "_Slow"), ("voluptas", "Miso/lock_test.py", "_Slow"),
              ("argus-mask", "conftest.py", "_Slow")]),
    ("fork", [(*FORK[0], "Storage"), (*FORK[1], "Storage")]),
    # a script, or one copy outside the tests: not test-only, a person decides
    ("alone", [("argus-proof", "scripts/demo_tape.py", "TapeError"), ("argus-quarry", "scripts/demo_tape.py", "TapeError")]),
    ("alone", [("argus-proof", "src/argus_proof/http.py", "_origin"), ("agent-composer", "tests/test_x.py", "_origin")]),
    ("alone", [("argus-cortex", "src/argus_cortex/net.py", "_resolve"), ("argus-puppet", "src/argus_puppet/weights.py", "_resolve")]),
]


def _marked() -> list[dict]:
    return [_cand(f"ext-shar-{i:03d}", units) for i, (_, units) in enumerate(MARKED)]


def _keys(c: dict) -> set[str]:
    return {ex.unit_key(u) for u in ex.units_of(c)}


def test_grouping_asks_what_a_person_marked_and_loses_no_copy(tmp_path: Path) -> None:
    out = ex.group_candidates(_marked(), tmp_path)
    want: dict[str, set[str]] = {}
    for i, (mark, units) in enumerate(MARKED):
        if mark != "drop":
            want.setdefault(mark if mark != "alone" else f"alone-{i}", set()).update(_keys(_cand("x", units)))
    assert sorted(map(sorted, map(_keys, out))) == sorted(map(sorted, want.values()))  # 10 candidates, 6 decisions
    assert len(out) == 6
    wire = next(c for c in out if "Coverage" in str(c["source_units"]))
    # a group names its members, each with its own copies: nothing is hidden inside it
    assert [g["title"] for g in wire["grouped"]] == ["Extract Coverage", "Extract _check_bbox"]
    assert sorted(k for g in wire["grouped"] for k in g["units"]) == sorted(_keys(wire))
    assert wire["title"] == "Extract 2 symbols shared by argus-cortex/wire.py and argus-puppet/models.py (2 repos)"
    assert "Coverage, _check_bbox" in wire["rationale"][1]
    assert all("grouped" not in c for c in out if len(_keys(c)) == 2 and c is not wire)
    # the dropped ones can be read back, and every copy in them is test code
    dropped = json.loads((tmp_path / ex.DROPPED_FILE).read_text())
    assert (dropped["reported"], dropped["kept"], len(dropped["test_only"])) == (10, 6, 2)
    assert {k for d in dropped["test_only"] for k in d["units"]} == {
        k for mark, units in MARKED if mark == "drop" for k in _keys(_cand("x", units))}


def test_a_merged_file_lists_each_symbol_once_when_one_unit_repeats_it(tmp_path: Path) -> None:
    # group_candidates merges candidates that share one set of files. A unit whose symbols list
    # names the same symbol twice must not keep both copies.
    files = [("argus-cortex", "src/argus_cortex/wire.py"), ("argus-puppet", "src/argus_puppet/models.py")]
    repeated = _cand("ext-a", [(*files[0], "Coverage"), (*files[1], "Coverage")])
    repeated["source_units"][0]["symbols"] = ["Coverage", "Coverage", "_check_bbox"]
    other = _cand("ext-b", [(*files[0], "_check_bbox"), (*files[1], "_check_bbox")])
    other["source_units"][1]["symbols"] = ["_check_bbox", "_check_bbox"]
    out = ex.group_candidates([repeated, other], tmp_path)
    assert len(out) == 1
    # The merged unit keeps the first copy's path (absolute mirror path), keyed by file name.
    by_file = {u["path"].rsplit("/", 1)[-1]: u["symbols"] for u in out[0]["source_units"]}
    assert by_file["wire.py"] == ["Coverage", "_check_bbox"]
    assert by_file["models.py"] == ["Coverage", "_check_bbox"]


def test_a_candidate_a_decision_covers_is_never_merged_or_dropped(tmp_path: Path) -> None:
    cands = _marked()
    decisions = {"ext-old": {"status": "approved", "all_units": ex.units_of(cands[0])},
                 "ext-test": {"status": "dismissed", "all_units": ex.units_of(cands[4])}}
    out = ex.stabilize_ids(ex.group_candidates(cands, tmp_path, decisions), tmp_path, decisions)
    by_id = {c["id"]: c for c in out}
    assert _keys(by_id["ext-old"]) == _keys(cands[0]) and "grouped" not in by_id["ext-old"]
    assert _keys(by_id["ext-test"]) == _keys(cands[4])  # decided before the drop: its decision still finds it
    assert not any("Coverage" in str(c["source_units"]) for c in out if c["id"] != "ext-old")


def test_a_group_keeps_its_id_and_its_decision_as_members_come_and_go(tmp_path: Path) -> None:
    first = ex.stabilize_ids(ex.group_candidates(_marked(), tmp_path), tmp_path)
    fork = next(c for c in first if "Storage" in str(c["source_units"]))
    decisions = {fork["id"]: {"status": "approved", "all_units": ex.units_of(fork), "units": ex.units_of(fork)[:1]}}
    later = _marked() + [_cand("ext-shar-099", [(*FORK[0], "_fade"), (*FORK[1], "_fade")])]
    second = ex.stabilize_ids(ex.group_candidates(later, tmp_path, decisions), tmp_path, decisions)
    again = next(c for c in second if "Storage" in str(c["source_units"]))
    assert again["id"] == fork["id"] and len(again["grouped"]) == 3
    assert {c["id"] for c in first} <= {c["id"] for c in second}


def test_a_copy_the_target_already_has_is_flagged_and_is_never_a_copy_to_replace(world: dict) -> None:
    out = ex.stabilize_ids(ex.group_candidates(_marked(), world["out"]), world["out"])
    flagged = {c["title"]: c["import_from"] for c in out if c.get("import_from")}
    assert flagged == {
        "Extract 2 symbols shared by argus-cortex/wire.py and argus-puppet/models.py (2 repos)":
            {"repo": "argus-cortex", "paths": ["src/argus_cortex/wire.py"]},
        "Extract _resolve": {"repo": "argus-cortex", "paths": ["src/argus_cortex/net.py"]}}
    wire = next(c for c in out if c["title"].startswith("Extract 2 symbols"))
    assert wire["rationale"][0].startswith("argus-cortex already has this in src/argus_cortex/wire.py: import it")
    assert "_check_bbox" in wire["rationale"][0] and "Coverage" not in wire["rationale"][0]  # only the private name
    # a test in the target is not a copy to import from
    assert "import_from" not in ex.mark_import(_cand("x", [("argus-cortex", "tests/test_a.py", "f"), ("argus-mint", "a.py", "f")]))

    for repo, path in WIRE:
        f = world["mirrors"] / repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("class Coverage: ...\ndef _check_bbox(b): ...\n")
    world["paths"].update({r: str(world["mirrors"] / r) for r, _ in WIRE})
    (world["out"] / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": out}))
    res = _approve(world, wire["id"])
    assert (res["copies"], res["left"]) == (2, 2)  # puppet's two; cortex's are the ones to keep
    pack = load_pack(world["out"], res["pack_id"])
    assert {c["repo"] for c in pack["governance"]["extraction"]["copies"]} == {"argus-puppet"}
    assert "argus-cortex already has this logic in `argus-cortex/src/argus_cortex/wire.py`" in pack["narrative"]["description"]
    assert pack["location"]["file_path"] == "src/argus_cortex/wire.py"
    (world["mirrors"] / WIRE[1][0] / WIRE[1][1]).write_text("from argus_cortex.wire import Coverage\n")
    assert ex.sync_packs(world["out"], world["paths"], path=world["decisions"])["resolved"] == 1
    assert (world["mirrors"] / WIRE[0][0] / WIRE[0][1]).read_text().startswith("class Coverage")  # read, never written


def test_a_member_decided_alone_stays_apart_once_the_rest_is_decided_as_a_group(tmp_path: Path) -> None:
    def reported() -> list[dict]:
        return [_cand(f"x-{s}", [(*FORK[0], s), (*FORK[1], s)]) for s in ("a", "b", "c", "d", "e")]

    decisions = {"ext-own": {"status": "dismissed", "all_units": ex.units_of(reported()[0])}}
    first = ex.stabilize_ids(ex.group_candidates(reported(), tmp_path, decisions), tmp_path, decisions)
    group = next(c for c in first if c["id"] != "ext-own")
    assert len(group["grouped"]) == 4
    decisions[group["id"]] = {"status": "approved", "all_units": ex.units_of(group)}
    # the group's decision covers nearly every copy in these files, and still not the one dismissed alone
    second = ex.stabilize_ids(ex.group_candidates(reported(), tmp_path, decisions), tmp_path, decisions)
    assert {c["id"]: _keys(c) for c in second} == {c["id"]: _keys(c) for c in first}
    assert _keys(next(c for c in second if c["id"] == "ext-own")) == _keys(reported()[0])


def test_a_candidate_the_proposer_cut_short_is_never_dropped_as_test_only(tmp_path: Path) -> None:
    from auditor.contracts import CodeUnit
    from patterns.pattern_proposer import propose_extraction_candidates

    def cluster(symbol: str, paths: list[tuple[str, str]]) -> dict:
        units = [CodeUnit(id=f"{r}:{p}:{symbol}", repo=r, file_path=f"/home/smk/mirrors/{r}/{p}", symbol=symbol,
                          kind="function", language="python", start_line=1, end_line=3) for r, p in paths]
        return {"symbol": symbol, "domain": "shared-logic", "repos": sorted({r for r, _ in paths}), "units": units,
                "signals": {"ast_similarity_score": 0.9, "embedding_similarity_score": 0.9,
                            "signature_compatibility_score": 0.9, "similarity_score": 1.0}}

    tests = [(f"argus-r{i}", "tests/test_schema_compat.py") for i in range(10)]
    # the eleventh copy is the one a service runs, and the proposer lists ten
    cut = cluster("_minor", [*tests, ("argus-cortex", "src/argus_cortex/schema.py")])
    whole = cluster("_major", tests)
    out = ex.group_candidates(propose_extraction_candidates([cut, whole], None, [], {}), tmp_path)
    assert [ex.units_of(c)[0]["symbol"] for c in out] == ["_minor"]
    assert all(ex.only_tests({**c, "units_total": 0}) for c in out)  # going by the listed copies alone, a test helper
    dropped = json.loads((tmp_path / ex.DROPPED_FILE).read_text())["test_only"]
    assert [d["title"] for d in dropped] == ["Extract _major (10 repos)"]


def test_merged_units_total_counts_shared_files_once(tmp_path: Path) -> None:
    from auditor.contracts import CodeUnit
    from patterns.pattern_proposer import propose_extraction_candidates

    def cluster(symbol: str, paths: list[tuple[str, str]]) -> dict:
        units = [CodeUnit(id=f"{r}:{p}:{symbol}", repo=r, file_path=f"/home/smk/mirrors/{r}/{p}", symbol=symbol,
                          kind="function", language="python", start_line=1, end_line=3) for r, p in paths]
        return {"symbol": symbol, "domain": "shared-logic", "repos": sorted({r for r, _ in paths}), "units": units,
                "signals": {"ast_similarity_score": 0.9, "embedding_similarity_score": 0.9,
                            "signature_compatibility_score": 0.9, "similarity_score": 1.0}}

    proposed = propose_extraction_candidates(
        [cluster("Coverage", list(WIRE)), cluster("_check_bbox", list(WIRE))], None, [], {})
    [merged] = ex.group_candidates(proposed, tmp_path)
    assert len(merged["source_units"]) == 2
    assert merged["units_total"] == 2

    test_files = [("argus-cortex", "tests/test_schema_compat.py"), ("argus-iris", "tests/test_schema_compat.py")]
    test_cands = propose_extraction_candidates(
        [cluster("_minor", test_files), cluster("_helper", test_files)], None, [], {})
    decisions = {"ext-g": {"status": "approved",
                           "all_units": [u for c in test_cands for u in ex.units_of(c)]}}
    [merged_tests] = ex.group_candidates(test_cands, tmp_path, decisions)
    assert merged_tests["units_total"] == 2
    assert ex.only_tests(merged_tests)

    ten_tests = [(f"argus-r{i}", "tests/test_schema_compat.py") for i in range(10)]
    cut_files = [*ten_tests, ("argus-cortex", "src/argus_cortex/schema.py")]
    cut_cands = propose_extraction_candidates(
        [cluster("_cut_a", cut_files), cluster("_cut_b", cut_files)], None, [], {})
    [merged_cut] = ex.group_candidates(cut_cands, tmp_path)
    assert len(merged_cut["source_units"]) == 10
    assert merged_cut["units_total"] == 11
    assert not ex.only_tests(merged_cut)


def test_an_import_brief_keeps_the_module_the_approver_named() -> None:
    copies = [{"repo": "argus-puppet", "path": "src/argus_puppet/models.py", "symbol": "Coverage", "state": "left"}]
    decision = {"title": "Extract Coverage", "symbol": "Coverage", "target_repo": "argus-cortex",
                "target_has": [{"repo": "argus-cortex", "path": "src/argus_cortex/wire.py", "symbol": "Coverage"}]}
    plain = ex.build_pack("ext-w", decision, copies).narrative
    assert "Replace each copy below with an import from it." in plain["description"]
    assert plain["recommendation"].startswith("Import it from `argus-cortex/src/argus_cortex/wire.py`")
    named = ex.build_pack("ext-w", {**decision, "target_module": "argus_cortex.geometry"}, copies).narrative
    assert "already has this logic in `argus-cortex/src/argus_cortex/wire.py`" in named["description"]
    assert "Replace each copy below with an import from `argus_cortex.geometry`." in named["description"]
    assert "make it importable from `argus_cortex.geometry`" in named["description"]
    assert named["recommendation"].startswith("Import it from `argus_cortex.geometry`")


def test_a_ticked_test_helper_in_the_target_is_still_a_copy_to_replace(world: dict) -> None:
    units = [("argus-cortex", "src/argus_cortex/hashing.py", "_sha"), ("argus-cortex", "tests/helpers.py", "_sha"),
             ("argus-mint", "src/argus_mint/cards.py", "_sha")]
    for repo, path, sym in units:
        f = world["mirrors"] / repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"def {sym}(b):\n    return b\n")
    world["paths"].update({r: str(world["mirrors"] / r) for r, _, _ in units})
    (world["out"] / "extraction_candidates.yaml").write_text(yaml.safe_dump({"candidates": [_cand("ext-t", units)]}))
    res = _approve(world, "ext-t", units=[ex.unit_key({"repo": r, "path": p, "symbol": s}) for r, p, s in units])
    pack = load_pack(world["out"], res["pack_id"])
    # the copy to keep is left out; the helper a person ticked is not dropped with it
    assert {f"{c['repo']}/{c['path']}" for c in pack["governance"]["extraction"]["copies"]} == {
        "argus-cortex/tests/helpers.py", "argus-mint/src/argus_mint/cards.py"}
    assert pack["location"]["file_path"] == "src/argus_cortex/hashing.py"
    assert "already has this logic in `argus-cortex/src/argus_cortex/hashing.py`" in pack["narrative"]["description"]


def test_candidates_with_no_readable_copy_are_kept_as_they_are(tmp_path: Path) -> None:
    bare = [{"id": "x-1", "title": "Extract a", "source_units": []}, {"id": "x-2", "title": "Extract b"}]
    out = ex.group_candidates(bare + _marked()[:1], tmp_path)
    assert [c["title"] for c in out] == ["Extract a", "Extract b", "Extract Coverage"]
    assert json.loads((tmp_path / ex.DROPPED_FILE).read_text())["test_only"] == []
