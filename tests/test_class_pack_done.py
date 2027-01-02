"""When a class pack is done (#771 task 2): every repo with open findings in its class has a proven guard or a
recorded exemption. A guard in one repo, or a validate_patch pass, records progress and never resolves it; the
re-evaluation reopens a class pack resolved under the old rule while repos are still uncovered."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import class_packs as cp
from auditor.agent_pack import (
    AgentCodingPack,
    load_pack,
    packs_dir,
    update_pack_status,
    write_pack,
)

PID = "pack-class-fail-open"
SHA = "a" * 40


def child(out: Path, pid: str, repo: str, *, cls: str = "fail_open", status: str = "open") -> None:
    d = packs_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{pid}.yaml").write_text(json.dumps({
        "work_item_id": pid, "kind": "nightly", "status": status, "priority": {"severity": "HIGH", "score": 0.7},
        "repo": {"name": repo}, "location": {"file_path": "app/a.py", "line": 3, "code_snippet": ""},
        "narrative": {"title": f"{pid} allows the request when the check errors"},
        "governance": {"finding_class": {"id": cls, "guard": "helper"}}}))


def three_repos(out: Path) -> None:
    for repo in ("r1", "r2", "r3"):
        child(out, f"{repo}-a", repo)
    child(out, "r1-b", "r1")
    cp.emit(out)


def prove(out: Path, *repos: str, status: str = "proven") -> None:
    """Record a guard for each repo and mark it proven (the nightly proof is tested in test_class_packs)."""
    for repo in repos:
        cp.record_guard(out, PID, repo=repo, commit=SHA, proof_test="tests/test_guard.py", fixtures=[])
    data = load_pack(out, PID)
    for repo in repos:
        data["governance"]["class_guard"][repo]["proof"] = {"status": status, "dev_sha": SHA}
    write_pack(AgentCodingPack.from_dict(data, fallback_id=PID), out, preserve_status=False)


def recorded_open_findings(out: Path) -> dict[str, int]:
    """Open findings per repo, read from the child packs the class pack lists (the store the nightly counts)."""
    gov = load_pack(out, PID)["governance"]
    counts: dict[str, int] = {}
    for cid in gov.get("children") or []:
        child_pack = load_pack(out, cid)
        if child_pack is None or child_pack.get("status", "open") not in cp.ACTIVE:
            continue
        repo = str((child_pack.get("repo") or {}).get("name") or "")
        if repo:  # a readable child with no repo is not a repo, same as the nightly
            counts[repo] = counts.get(repo, 0) + 1
    return counts


def nightly(out: Path, monkeypatch) -> dict:
    monkeypatch.setattr("auditor.pack_gc.mirror_paths", lambda *_: {})
    monkeypatch.setattr(cp, "_scans_by_repo", lambda *_: {})
    return cp.run(out, runner=lambda *a: pytest.fail("a proven guard is not proven again"))


def test_a_guard_in_one_of_three_repos_records_progress_and_does_not_resolve(tmp_path: Path, monkeypatch) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1")
    counts = recorded_open_findings(tmp_path)
    assert counts == {"r1": 2, "r2": 1, "r3": 1}
    c = cp.coverage(load_pack(tmp_path, PID)["governance"], counts)
    assert (c["covered"], c["remaining"], c["done"]) == (["r1"], ["r2", "r3"], False)
    assert c["repos"]["r1"]["helper_import"] is None  # the field waits for a reference helper (#771 task 3)

    nightly(tmp_path, monkeypatch)
    data = load_pack(tmp_path, PID)
    assert data["status"] == "in_progress"
    cov = data["governance"]["class_coverage"]
    assert (cov["n_covered"], cov["n_total"], cov["remaining"]) == (1, 3, ["r2", "r3"])
    brief = AgentCodingPack.from_dict(data).to_brief_md()
    assert "1 of 3 repos" in brief and "r2" in brief.split("## Coverage", 1)[1]

    # A validate_patch pass in one repo is progress, never the class pack's resolution.
    after = update_pack_status(tmp_path, PID, "resolved", "validate_patch passed (repo=r1, tool=pytest, evidence=tests)",
                               via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=PID))
    assert after["status"] == "in_progress" and "1 of 3 repos" in after["status_note"]


def test_guards_in_all_three_repos_resolve_it(tmp_path: Path, monkeypatch) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1", "r2")
    nightly(tmp_path, monkeypatch)
    assert load_pack(tmp_path, PID)["status"] == "in_progress"
    prove(tmp_path, "r3", status="pending")  # recorded, not proven: not covered yet
    nightly(tmp_path, monkeypatch)
    assert load_pack(tmp_path, PID)["status"] == "in_progress"
    prove(tmp_path, "r3")
    nightly(tmp_path, monkeypatch)
    data = load_pack(tmp_path, PID)
    assert data["status"] == "resolved" and data["status_note"].startswith("class coverage complete: 3 of 3 repos")


def test_a_recorded_exemption_counts_as_covered(tmp_path: Path, monkeypatch) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1", "r2")
    with pytest.raises(ValueError, match="reason"):
        cp.record_exemption(tmp_path, PID, repo="r3", reason="no")
    with pytest.raises(ValueError, match="no open findings"):
        cp.record_exemption(tmp_path, PID, repo="r9", reason="r9 has none of these findings at all")
    cp.record_exemption(tmp_path, PID, repo="r3", reason="r3 is being retired this month; its findings go with it")
    data = load_pack(tmp_path, PID)
    counts = recorded_open_findings(tmp_path)
    assert counts == {"r1": 2, "r2": 1, "r3": 1}
    c = cp.coverage(data["governance"], counts)
    assert c["done"] and c["repos"]["r3"]["exempt"].startswith("r3 is being retired")
    nightly(tmp_path, monkeypatch)
    assert load_pack(tmp_path, PID)["status"] == "resolved"


def test_recheck_reopens_a_resolved_class_pack_with_uncovered_repos(tmp_path: Path) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1")
    data = load_pack(tmp_path, PID)
    pack = AgentCodingPack.from_dict(data, fallback_id=PID)
    pack.apply_status("resolved", "validate_patch passed (repo=r1, tool=pytest, evidence=tests)")  # the old rule
    write_pack(pack, tmp_path, preserve_status=False)

    dry = cp.recheck_resolved(tmp_path, dry_run=True)
    assert [(r["pack"], r["covered"], r["total"], r["remaining"]) for r in dry["reopen"]] == \
        [(PID, 1, 3, ["r2", "r3"])]
    assert load_pack(tmp_path, PID)["status"] == "resolved"  # the dry run changes nothing

    done = cp.recheck_resolved(tmp_path)
    assert [r["pack"] for r in done["reopen"]] == [PID]
    data = load_pack(tmp_path, PID)
    assert data["status"] == "open" and data["status_note"].startswith("class coverage incomplete: 1 of 3 repos")
    assert cp.recheck_resolved(tmp_path, dry_run=True)["reopen"] == []  # nothing resolved is left uncovered


def test_recheck_keeps_a_covered_class_pack_and_a_persons_override(tmp_path: Path) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1", "r2", "r3")
    update_pack_status(tmp_path, PID, "resolved", override_reason="a person decided this class is done here")
    assert cp.recheck_resolved(tmp_path, dry_run=True)["reopen"] == []
    other = "pack-class-ssrf"
    for repo in ("r1", "r2"):
        child(tmp_path, f"s-{repo}", repo, cls="ssrf")
    cp.emit(tmp_path)
    update_pack_status(tmp_path, other, "resolved", override_reason="a person decided this class is done here")
    rep = cp.recheck_resolved(tmp_path, dry_run=True)
    assert rep["reopen"] == [] and [k["pack"] for k in rep["kept_override"]] == [other]


def test_explicit_null_child_status_is_treated_as_open(tmp_path: Path) -> None:
    """A child file with ``"status": null`` is an open finding, not closed.

    pack-ai-code-auditor-72ae844c2a: ``dict.get("status", "open")`` only defaults when the key is
    absent, so an explicit null was not in ACTIVE and ``recheck_resolved`` left a resolved class
    pack covered while that child was still open.
    """
    three_repos(tmp_path)
    data = load_pack(tmp_path, PID)
    pack = AgentCodingPack.from_dict(data, fallback_id=PID)
    pack.apply_status("resolved", "validate_patch passed (repo=r1, tool=pytest, evidence=tests)")
    write_pack(pack, tmp_path, preserve_status=False)
    for pid, repo in (("r1-a", "r1"), ("r1-b", "r1"), ("r3-a", "r3")):
        child(tmp_path, pid, repo, status="resolved")
    # emit rewrites children as YAML; plant the producer file the job actually reads, with an explicit null.
    (packs_dir(tmp_path) / "r2-a.yaml").write_text(json.dumps({
        "work_item_id": "r2-a", "kind": "nightly", "status": None,
        "priority": {"severity": "HIGH", "score": 0.7}, "repo": {"name": "r2"},
        "location": {"file_path": "app/a.py", "line": 3, "code_snippet": ""},
        "narrative": {"title": "r2-a allows the request when the check errors"},
        "governance": {"finding_class": {"id": "fail_open", "guard": "helper"}}}))
    assert load_pack(tmp_path, "r2-a")["status"] is None

    done = cp.recheck_resolved(tmp_path)
    assert [r["pack"] for r in done["reopen"]] == [PID]
    assert done["reopen"][0]["remaining"] == ["r2"] and done["reopen"][0]["open_findings"] == 1
    data = load_pack(tmp_path, PID)
    assert data["status"] == "open" and "r2" in data["status_note"]


def test_recheck_leaves_a_resolved_class_pack_with_no_open_findings(tmp_path: Path) -> None:
    three_repos(tmp_path)
    data = load_pack(tmp_path, PID)
    pack = AgentCodingPack.from_dict(data, fallback_id=PID)
    pack.apply_status("resolved", "validate_patch passed (repo=r1, tool=pytest, evidence=tests)")
    write_pack(pack, tmp_path, preserve_status=False)
    for pid, repo in (("r1-a", "r1"), ("r1-b", "r1"), ("r2-a", "r2"), ("r3-a", "r3")):
        child(tmp_path, pid, repo, status="resolved")
    rep = cp.recheck_resolved(tmp_path, dry_run=True)
    assert rep["reopen"] == [] and [c["pack"] for c in rep["covered"]] == [PID]


def test_a_pass_on_a_resolved_class_pack_leaves_a_persons_override(tmp_path: Path) -> None:
    three_repos(tmp_path)
    prove(tmp_path, "r1")
    update_pack_status(tmp_path, PID, "resolved", override_reason="a person decided this class is done here")
    after = update_pack_status(tmp_path, PID, "resolved", "validate_patch passed (repo=r1, tool=pytest, evidence=tests)",
                               via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id=PID),
                               verification_updates={"evidence": {"kind": "tests"}})
    assert after["status"] == "resolved" and after["status_note"].startswith("manual override: ")
    assert after["verification"]["evidence"]["kind"] == "tests"
    assert [k["pack"] for k in cp.recheck_resolved(tmp_path, dry_run=True)["kept_override"]] == [PID]


def test_the_api_reports_the_status_a_class_pack_got(tmp_path: Path, monkeypatch) -> None:
    from auditor import api_evidence

    three_repos(tmp_path)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(api_evidence, "_load_pack_for_repo", lambda pid, repo: (load_pack(tmp_path, pid), ""))
    monkeypatch.setattr("auditor.agent_pack.refresh_pack_rag", lambda *a, **k: None)
    out = api_evidence._resolve_pack_after_validation(PID, repo="r1", tool="pytest")
    assert out["updated"] and out["status"] == "in_progress"


def test_a_guard_that_covers_nothing_does_not_complete_the_class() -> None:
    """Only guards accepted by the coverage predicate can provide progress."""
    valid_guard = {"commit": SHA, "proof_test": "tests/test_guard.py", "proof": {"status": "proven"}}

    empty_repo = {"class_guard": {"": valid_guard}}
    assert cp.coverage(empty_repo, {})["done"] is False

    missing_helper_import = {
        "guard_type": "helper", "reference_helper": "shared.guard", "class_guard": {"r1": valid_guard},
    }
    assert cp.coverage(missing_helper_import, {})["done"] is False


def test_an_exemption_without_a_reason_does_not_complete_the_class(tmp_path: Path, monkeypatch) -> None:
    """A stored exemption with an empty reason covers nothing, so it must not mark the class done.

    ``record_exemption`` refuses a blank reason, but the nightly run reads ``class_exemptions`` as already
    stored and resolves the pack when ``coverage`` says done. An empty reason used to satisfy ``bool(exempt)``.
    """
    three_repos(tmp_path)
    for pid, repo in (("r1-a", "r1"), ("r1-b", "r1"), ("r2-a", "r2"), ("r3-a", "r3")):
        child(tmp_path, pid, repo, status="resolved")
    data = load_pack(tmp_path, PID)
    pack = AgentCodingPack.from_dict(data, fallback_id=PID)
    pack.governance["class_exemptions"] = {"r1": {"reason": ""}}
    pack.apply_status("in_progress", "exemption stored without a reason")
    write_pack(pack, tmp_path, preserve_status=False)

    gov = load_pack(tmp_path, PID)["governance"]
    assert (gov.get("class_exemptions") or {}).get("r1", {}).get("reason", "") == ""
    # Nothing open, no proven guard, and the only exemption has no reason: not done, and it covers nothing.
    empty = cp.coverage(gov, {})
    assert empty["done"] is False and empty["covered"] == [] and empty["remaining"] == []

    nightly(tmp_path, monkeypatch)
    after = load_pack(tmp_path, PID)
    assert after["status"] == "in_progress"
    assert after["governance"]["class_coverage"]["done"] is False

    # A reason still completes a class with nothing left open; an empty repo key still covers nothing.
    reasoned = {**gov, "class_exemptions": {"r1": {"reason": "r1 is retired; its findings go with it"}}}
    assert cp.coverage(reasoned, {})["done"] is True
    blank_repo = {**gov, "class_exemptions": {"": {"reason": "nowhere for a guard to go, and no repo"}}}
    assert cp.coverage(blank_repo, {})["done"] is False and cp.coverage(blank_repo, {"": 1})["covered"] == []


def test_an_empty_child_pack_is_not_counted_under_the_empty_repo_key(tmp_path: Path) -> None:
    """A readable child that loads as ``{}`` has no repo, so it is not a repo.

    ``load_pack`` already returns None for a missing or unreadable file, and that case is skipped
    above. ``if repo or not child_pack`` then treated a readable empty mapping as unread and counted
    it under ``""``, while a populated child with no repo name was skipped. The two must agree.
    """
    three_repos(tmp_path)
    (packs_dir(tmp_path) / "empty-child.yaml").write_text("{}")
    norepo = "norepo-child"
    (packs_dir(tmp_path) / f"{norepo}.yaml").write_text(json.dumps({
        "work_item_id": norepo, "kind": "nightly", "status": "open",
        "priority": {"severity": "HIGH", "score": 0.7}, "repo": {"name": ""},
        "location": {"file_path": "app/a.py", "line": 3, "code_snippet": ""},
        "narrative": {"title": "a finding with no repo"},
        "governance": {"finding_class": {"id": "fail_open", "guard": "helper"}}}))
    data = load_pack(tmp_path, PID)
    data["governance"]["children"] = [*data["governance"]["children"], "empty-child", norepo]
    (packs_dir(tmp_path) / f"{PID}.yaml").write_text(json.dumps(data))

    assert recorded_open_findings(tmp_path) == {"r1": 2, "r2": 1, "r3": 1}
