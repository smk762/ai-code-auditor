"""Readiness packs (#545): one per (repo, failed check), idempotent, capped, resolved by the check passing on dev,
and moved by nothing the report couldn't read. No LLM, no network."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from auditor import limits
from auditor import readiness_packs as rp
from auditor import repo_readiness as rr
from auditor.agent_pack import AgentCodingPack, list_packs, load_pack, write_pack
from auditor.repo_readiness import FAIL, PASS, UNKNOWN

SHA = "e" * 40


def _check(cid: str, status: str, detail: str = "") -> dict:
    c = next(x for x in rr.CHECKS if x.id == cid)
    return {"id": cid, "level": c.level, "label": c.label, "status": status, "detail": detail or f"{cid} says {status}"}


def _write_report(out: Path, repos: dict[str, dict[str, str] | None]) -> None:
    """*repos*: repo → {check: status}, or None for a repo the report couldn't read (no checks)."""
    rows = {}
    for repo, checks in repos.items():
        if checks is None:
            rows[repo] = {"level": None, "name": "unknown", "reason": "no mirror for this repo", "checks": []}
        else:
            rows[repo] = {"dev_sha": SHA, "level": 2, "checks": [_check(c, s) for c, s in checks.items()]}
    out.mkdir(parents=True, exist_ok=True)
    (out / rr.REPORT_NAME).write_text(json.dumps({"generated_at": datetime.now(UTC).isoformat(), "repos": rows}))


def _snapshot(out: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted((out / "agent_packs").glob("*.yaml"))}


def _status(out: Path, repo: str, check: str) -> str | None:
    d = load_pack(out, rp.pack_id(repo, check))
    return None if d is None else str(d.get("status") or "open")


@pytest.fixture
def caps(monkeypatch):
    values: dict = {"readiness.packs_max_active": 30, "readiness.packs_max_per_repo": 5,
                    "readiness.pack_checks_held": ()}
    real_count, real_words = limits.count, limits.words
    monkeypatch.setattr(limits, "count", lambda key: values[key] if key in values else real_count(key))
    monkeypatch.setattr(limits, "words", lambda key: values[key] if key in values else real_words(key))
    return values


def test_a_failed_check_is_one_pack_however_many_nights_it_fails(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL, "linter": FAIL, "readme": PASS}})
    first = rp.sync_packs(tmp_path)
    assert first["open"] == 2
    ids = sorted(e["id"] for e in list_packs(tmp_path, kind=rp.KIND, limit=100))
    assert ids == ["pack-ready-demo-ci-tests", "pack-ready-demo-linter"]
    before = _snapshot(tmp_path)
    again = rp.sync_packs(tmp_path)
    assert again["open"] == 0 and again["refresh"] == 2
    assert _snapshot(tmp_path) == before  # nothing it says changed, so nothing is rewritten
    assert sorted(e["id"] for e in list_packs(tmp_path, kind=rp.KIND, limit=100)) == ids
    pack = load_pack(tmp_path, "pack-ready-demo-ci-tests")
    assert pack["kind"] == "readiness" and pack["repo"]["name"] == "demo"
    assert pack["narrative"]["finding_type"] == "readiness"  # not a bug: no repro asked of it


def test_a_check_that_passes_resolves_its_pack_with_the_commit_it_passed_on(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL, "linter": FAIL, "ci_green": FAIL}})
    rp.sync_packs(tmp_path)
    held = AgentCodingPack.from_dict(load_pack(tmp_path, rp.pack_id("demo", "linter")))
    held.apply_status("claimed", "an agent")
    write_pack(held, tmp_path, preserve_status=False)
    _write_report(tmp_path, {"demo": {"ci_tests": PASS, "linter": PASS, "ci_green": UNKNOWN}})
    got = rp.sync_packs(tmp_path)
    assert got["resolve"] == 2
    for check in ("ci_tests", "linter"):
        d = load_pack(tmp_path, rp.pack_id("demo", check))
        assert d["status"] == "resolved" and SHA[:12] in d["status_note"]
        assert d["verification"]["evidence"]["kind"] == "readiness" and d["verification"]["evidence"]["dev_sha"] == SHA
    assert _status(tmp_path, "demo", "ci_green") == "open"  # unknown resolves nothing


def test_unknown_or_an_unread_repo_opens_resolves_and_closes_nothing(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL}, "other": {"linter": FAIL}})
    rp.sync_packs(tmp_path)
    before = _snapshot(tmp_path)
    _write_report(tmp_path, {"demo": {"ci_tests": UNKNOWN, "ci_green": UNKNOWN}, "other": None})
    got = rp.sync_packs(tmp_path)
    assert got["open"] == got["resolve"] == got["obsolete"] == 0
    assert _snapshot(tmp_path) == before
    assert _status(tmp_path, "demo", "ci_green") is None


def test_a_pack_whose_check_left_a_read_repo_is_obsolete(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL}, "gone": {"linter": FAIL}})
    rp.sync_packs(tmp_path)
    _write_report(tmp_path, {"demo": {"readme": PASS}})
    assert rp.sync_packs(tmp_path)["obsolete"] == 1
    assert _status(tmp_path, "demo", "ci_tests") == "obsolete"
    assert _status(tmp_path, "gone", "linter") == "open"  # absent from the report reads as unread


def test_a_claimed_pack_whose_check_left_a_read_repo_is_obsolete(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL}})
    rp.sync_packs(tmp_path)
    pid = rp.pack_id("demo", "ci_tests")
    data = load_pack(tmp_path, pid)
    pack = AgentCodingPack.from_dict(data, fallback_id=pid)
    pack.apply_status("claimed", "working")
    write_pack(pack, tmp_path, preserve_status=False)
    _write_report(tmp_path, {"demo": {"readme": PASS}})
    assert rp.sync_packs(tmp_path)["obsolete"] == 1
    assert _status(tmp_path, "demo", "ci_tests") == "obsolete"


def test_a_pack_this_sync_obsoletes_does_not_count_against_the_active_caps(tmp_path: Path, caps) -> None:
    """An active pack a read repo's report no longer has is retired tonight, so it must not keep a
    max_active or max_per_repo slot. An open pack on a repo the report didn't read is not obsolete
    and still holds its slot."""
    caps["readiness.packs_max_active"] = 1
    caps["readiness.packs_max_per_repo"] = 1
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL}})
    assert rp.sync_packs(tmp_path)["open"] == 1
    _write_report(tmp_path, {"demo": {"linter": FAIL}})
    got = rp.sync_packs(tmp_path)
    assert got["obsolete"] == 1 and got["waiting"] == 0 and got["open"] == 1
    assert _status(tmp_path, "demo", "ci_tests") == "obsolete"
    assert _status(tmp_path, "demo", "linter") == "open"

    fresh = rp.pack_id("demo", "linter")
    report = {"repos": {"demo": {"dev_sha": SHA, "checks": [_check("linter", FAIL)]}}}
    claimed = {rp.pack_id("demo", "ci_tests"): {"status": "claimed", "repo": {"name": "demo"}}}
    held = rp.plan(report, claimed, max_active=1, max_per_repo=1)
    assert held["obsolete"] == [rp.pack_id("demo", "ci_tests")] and held["open"] == [fresh] and held["waiting"] == []
    unread = {rp.pack_id("gone", "ci_tests"): {"status": "open", "repo": {"name": "gone"}}}
    blocked = rp.plan(report, unread, max_active=1, max_per_repo=1)
    assert blocked["obsolete"] == [] and blocked["open"] == [] and blocked["waiting"] == [fresh]


def test_a_missing_empty_or_partial_report_closes_nothing() -> None:
    existing = {rp.pack_id(repo, "ci_tests"): {"status": "open", "repo": {"name": repo}} for repo in ("a", "b")}
    for report in (None, {}, {"repos": {}}, {"repos": {"c": {"dev_sha": SHA, "checks": [_check("ci_tests", FAIL)]}}}):
        assert rp.plan(report, existing, max_active=30, max_per_repo=5)["obsolete"] == [], report


def test_failing_again_reopens_a_resolved_pack_but_never_a_wontfix(tmp_path: Path, caps) -> None:
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL, "linter": FAIL}})
    rp.sync_packs(tmp_path)
    _write_report(tmp_path, {"demo": {"ci_tests": PASS, "linter": PASS}})
    rp.sync_packs(tmp_path)
    no = AgentCodingPack.from_dict(load_pack(tmp_path, rp.pack_id("demo", "linter")))
    no.apply_status("wontfix", "a person: this repo has no code to lint")
    write_pack(no, tmp_path, preserve_status=False)
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL, "linter": FAIL}})
    assert rp.sync_packs(tmp_path)["open"] == 1
    d = load_pack(tmp_path, rp.pack_id("demo", "ci_tests"))
    assert d["status"] == "open" and "fails on dev again" in d["status_note"]
    assert [h["status"] for h in d["status_history"]][-2:] == ["resolved", "open"]
    assert _status(tmp_path, "demo", "linter") == "wontfix"


def test_the_caps_bound_what_opens_and_the_merge_signal_goes_first() -> None:
    report = {"repos": {r: {"dev_sha": SHA, "checks": [_check(c, FAIL) for c in
                                                       ("readme", "linter", "branch_rules", "ci_green", "ci_tests")]}
                        for r in ("a", "b", "c")}}
    p = rp.plan(report, {}, max_active=4, max_per_repo=2)
    # every repo gets its first pack before any gets a second, and the first are what make CI a merge signal
    assert p["open"][:3] == [rp.pack_id(r, "ci_tests") for r in ("a", "b", "c")]
    assert p["open"][3] == rp.pack_id("a", "ci_green")
    assert len(p["waiting"]) == 15 - 4
    # packs already active count against both caps
    existing = {rp.pack_id("a", "readme"): {"status": "claimed", "repo": {"name": "a"}},
                rp.pack_id("a", "linter"): {"status": "open", "repo": {"name": "a"}}}
    p = rp.plan(report, existing, max_active=4, max_per_repo=2)
    assert p["open"] == [rp.pack_id("b", "ci_tests"), rp.pack_id("c", "ci_tests")]
    assert rp.plan(report, {}, max_active=0, max_per_repo=2)["open"] == []


def test_a_dry_run_writes_nothing_and_a_sync_moves_no_other_pack(tmp_path: Path, caps) -> None:
    finding = {"work_item_id": "pack-bug", "kind": "nightly", "status": "open", "repo": {"name": "demo"},
               "location": {"file_path": "app.py", "line": 1}, "narrative": {"title": "Bug"}}
    (tmp_path / "agent_packs").mkdir(parents=True)
    (tmp_path / "agent_packs" / "pack-bug.yaml").write_text(yaml.safe_dump(finding))
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL, "linter": FAIL}})
    before = _snapshot(tmp_path)
    got = rp.sync_packs(tmp_path, dry_run=True)
    assert got["open"] == 2 and got["would_open"] == [rp.pack_id("demo", "ci_tests"), rp.pack_id("demo", "linter")]
    assert _snapshot(tmp_path) == before  # no pack written (listing packs may build the index)
    synced = rp.sync_packs(tmp_path)
    assert synced["open"] == got["open"] == 2  # the real sync opens what the dry run said it would
    after = _snapshot(tmp_path)
    assert after["pack-bug.yaml"] == before["pack-bug.yaml"]
    opened = {f"{rp.pack_id('demo', check)}.yaml" for check in ("ci_tests", "linter")}
    assert set(after) == set(before) | opened  # those two packs, and no other
    for name in opened:
        assert (tmp_path / "agent_packs" / name).is_file()


def test_every_check_has_guidance() -> None:
    assert set(rp.GUIDE) == {c.id for c in rr.CHECKS}


def test_no_report_is_skipped_and_the_nightly_step_never_raises(tmp_path: Path, monkeypatch) -> None:
    assert rp.sync_packs(tmp_path) == {"skipped": "no readiness report"}

    def boom(*a, **k):
        raise RuntimeError("bad")

    monkeypatch.setattr(rp, "sync_packs", boom)
    assert rp.sync_quietly(tmp_path) == {"error": "bad"}


def test_a_held_check_is_reported_but_opens_no_pack(tmp_path: Path, caps) -> None:
    report = {"repos": {"a": {"dev_sha": SHA, "checks": [_check(c, FAIL) for c in
                                                       ("ci_type_check", "coverage_threshold", "linter")]}}}
    p = rp.plan(report, {}, max_active=10, max_per_repo=10, held=("ci_type_check", "coverage_threshold"))
    assert p["open"] == [rp.pack_id("a", "linter")]
    assert p["held"] == sorted(rp.pack_id("a", c) for c in ("ci_type_check", "coverage_threshold"))
    # the checked-in default holds what #545 task 5 settles, and names real checks
    held = tuple(limits.load()["readiness.pack_checks_held"])  # the checked-in file, not the fixture
    assert set(held) == {"type_checker", "ci_type_check", "coverage_threshold"} <= {c.id for c in rr.CHECKS}
    # a held check's existing pack still resolves when the check passes
    _write_report(tmp_path, {"demo": {"ci_type_check": FAIL}})
    write_pack(rp.build_pack("demo", _check("ci_type_check", FAIL), SHA), tmp_path)
    caps["readiness.pack_checks_held"] = held
    _write_report(tmp_path, {"demo": {"ci_type_check": PASS}})
    assert rp.sync_packs(tmp_path)["resolve"] == 1 and _status(tmp_path, "demo", "ci_type_check") == "resolved"


def test_a_refreshed_pack_re_sends_its_rag_entry(tmp_path: Path, caps, monkeypatch) -> None:
    """A pack rewritten with new check text must also refresh its RAG doc, or agents keep the old text."""
    _write_report(tmp_path, {"demo": {"ci_tests": FAIL}})
    rp.sync_packs(tmp_path)
    sent: list[dict] = []
    monkeypatch.setattr("auditor.agent_pack.refresh_pack_rag", lambda out, updated: sent.append(updated))
    report = json.loads((tmp_path / rr.REPORT_NAME).read_text())
    report["repos"]["demo"]["checks"][0]["detail"] = "fresh detail from tonight"
    (tmp_path / rr.REPORT_NAME).write_text(json.dumps(report))
    again = rp.sync_packs(tmp_path)
    assert again["refresh"] == 1 and again["open"] == 0
    pid = rp.pack_id("demo", "ci_tests")
    assert [s["work_item_id"] for s in sent] == [pid]
    assert sent[0]["governance"]["readiness"]["detail"] == "fresh detail from tonight"
