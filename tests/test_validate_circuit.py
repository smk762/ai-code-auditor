"""The timeout circuit (auditor/validate_circuit.py): after validate.timeout_breaker_runs timed-out runs on one base
commit, validate_patch refuses that repo on that commit at once, until the commit changes or a person clears it."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, validate_circuit, validator
from auditor.contracts import ValidationResult
from tests.test_evidence import FIX, NEW_TEST, _git, _head

SHA, OTHER = "a" * 40, "b" * 40


def _timeouts(out, sha=SHA, n=1, **kw) -> list[bool]:
    return [validate_circuit.record(out, "r", sha, timed_out_run=True, timeout_s=1200, **kw) for _ in range(n)]


def test_it_opens_after_k_timeouts_on_one_commit_and_names_the_way_past(tmp_path, set_limits) -> None:
    set_limits({"validate.timeout_breaker_runs": 2})
    assert _timeouts(tmp_path) == [False] and validate_circuit.refusal(tmp_path, "r", SHA) == ""
    assert _timeouts(tmp_path) == [True]  # this run opened it
    why = validate_circuit.refusal(tmp_path, "r", SHA)
    assert "timed out 2 run(s)" in why and "validate.test_timeout_s" in why and "circuits/clear" in why
    assert validate_circuit.refusal(tmp_path, "r", OTHER) == "" and validate_circuit.refusal(tmp_path, "s", SHA) == ""
    assert [e["sha"] for e in validate_circuit.open_circuits(tmp_path)] == [SHA]


def test_a_finished_run_resets_the_count(tmp_path) -> None:
    _timeouts(tmp_path)
    validate_circuit.record(tmp_path, "r", SHA, timed_out_run=False, timeout_s=1200)
    assert _timeouts(tmp_path) == [False]  # counting from one again: one slow night is not a slow suite


def test_a_new_dev_tip_closes_it_and_a_pinned_commit_keeps_its_own(tmp_path) -> None:
    _timeouts(tmp_path, n=2)
    _timeouts(tmp_path, sha="c" * 40, n=2, pinned=True)  # awaiting-evidence pins a PR's merge base
    assert validate_circuit.refusal(tmp_path, "r", SHA)
    validate_circuit.record(tmp_path, "r", OTHER, timed_out_run=False, timeout_s=1200)  # dev moved on
    assert validate_circuit.refusal(tmp_path, "r", SHA) == ""
    assert validate_circuit.refusal(tmp_path, "r", "c" * 40)


def test_a_dev_tip_timeout_on_a_pinned_sha_does_not_drop_its_count(tmp_path, set_limits) -> None:
    """A merge base is often the current dev tip, so the same SHA is counted pinned and then unpinned.
    A later tip timeout must not clear pinned, or the next tip move drops the count and an open circuit."""
    set_limits({"validate.timeout_breaker_runs": 2})
    _timeouts(tmp_path, pinned=True)
    _timeouts(tmp_path)  # same SHA, this time as the dev tip
    [counted] = [e for e in validate_circuit.entries(tmp_path) if e["sha"] == SHA]
    assert counted["pinned"] is True and counted["timeouts"] == 2
    assert validate_circuit.refusal(tmp_path, "r", SHA)
    validate_circuit.record(tmp_path, "r", OTHER, timed_out_run=False, timeout_s=1200)  # dev moved on
    assert validate_circuit.refusal(tmp_path, "r", SHA)
    [kept] = [e for e in validate_circuit.entries(tmp_path) if e["sha"] == SHA]
    assert kept["pinned"] is True and kept["timeouts"] == 2 and kept.get("opened_at")


def test_a_person_clears_it(tmp_path) -> None:
    _timeouts(tmp_path, n=2)
    [gone] = validate_circuit.clear(tmp_path, "r", by="person")
    assert gone["sha"] == SHA and gone["cleared_by"] == "person"
    assert validate_circuit.refusal(tmp_path, "r", SHA) == "" and validate_circuit.clear(tmp_path, "r", by="x") == []


def test_only_a_test_run_out_of_time_counts() -> None:
    assert validate_circuit.timed_out(["tests timed out after 1200s"])
    assert validate_circuit.timed_out(["Validation timed out after 600s"])
    assert not validate_circuit.timed_out(["FAILED tests/test_x.py::test_y"]) and not validate_circuit.timed_out([])


def test_a_timed_out_patched_run_never_starts_a_base_run(tmp_path) -> None:
    """A timeout has no failures to compare, so _against_base returns at once: never a second full run."""
    calls: list = []
    res = ValidationResult(passed=False, tool="pytest", duration_ms=1200_000,
                           errors=["tests timed out after 1200s"], raw_output="")
    out = validator._against_base(tmp_path, tmp_path, lambda: calls.append("base") or tmp_path, Path("py"), 1200,
                                  res, ".", [])
    assert out is res and calls == []


# ── the route ───────────────────────────────────────────────────────────────

def test_a_patch_refused_on_the_first_tests_leaves_the_count_alone(mono, monkeypatch, set_limits) -> None:
    """The whole suite never ran, so nothing says it finishes in time now."""
    from auditor import audit_api

    set_limits({"validate.timeout_breaker_runs": 2})
    client = TestClient(audit_api.app)
    timeout = ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["tests timed out after 900s"],
                               raw_output="")
    refused = ValidationResult(passed=False, tool="pytest", duration_ms=1, errors=["E"], raw_output="FAILED t.py::t",
                               stopped_first=True)
    for result in (timeout, refused, timeout):
        monkeypatch.setattr(validator, "validate_patch_tree", lambda *a, _r=result, **k: _r)
        r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": FIX + NEW_TEST, "pack_id": mono["pack"]})
        assert r.status_code == 200 and not r.json()["passed"], r.text
    [counted] = validate_circuit.entries(mono["out"])
    assert counted["timeouts"] == 2 and counted["opened_at"]


def _timing_out(monkeypatch) -> list:
    runs: list = []

    def run(root, python, timeout_s, only=None):
        runs.append(timeout_s)
        return "ran", ValidationResult(passed=False, tool="pytest", duration_ms=timeout_s * 1000,
                                       errors=[f"tests timed out after {timeout_s}s"], raw_output="")

    monkeypatch.setattr(validator, "_run_project_tests", run)
    return runs


def test_the_route_opens_the_circuit_refuses_fast_and_closes_on_a_new_commit(mono, monkeypatch,
                                                                             set_limits) -> None:
    from auditor.audit_api import app

    set_limits({"validate.timeout_breaker_runs": 2, "validate.test_timeout_s": 900})
    runs = _timing_out(monkeypatch)
    client = TestClient(app)

    def post(**extra) -> dict:
        r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": FIX + NEW_TEST,
                                                       "pack_id": mono["pack"], **extra})
        assert r.status_code == 200, r.text
        return r.json()

    first = post(timeout_s=5000)  # asked for more than the limit: clamped to it
    assert not first["passed"] and runs == [900] and first["errors"] == ["tests timed out after 900s"]
    assert post()["errors"] == ["tests timed out after 900s"] and runs == [900, 900]

    started = time.monotonic()
    refused = post()
    assert time.monotonic() - started < 30 and runs == [900, 900]  # no suite run at all
    assert refused["circuit"] == "open" and refused["skipped"] and not refused["passed"]
    assert "timed out 2 run(s)" in refused["skipped_reason"] and refused["base_sha"]
    assert validate_circuit.refusal(mono["out"], "mono", refused["base_sha"])
    health = client.get("/audit/health").json()
    assert health["validate_circuits_open"] == [f"mono@{refused['base_sha'][:12]}"]
    assert [e["sha"] for e in client.get("/audit/validate/circuits.json").json()["open"]] == [refused["base_sha"]]

    repo = Path(mono["out"]).parent / "mono"
    (repo / "README.md").write_text("a new dev commit\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "dev moves on")
    again = post()
    assert again.get("circuit") is None and runs == [900, 900, 900]  # a new base commit runs again
    assert again["base_sha"] != refused["base_sha"]


def test_the_route_keeps_a_pinned_circuits_count_when_the_dev_tip_times_out_on_the_same_sha(
        mono, monkeypatch, set_limits) -> None:
    """validate_patch pins when the request sends base_ref. The merge base is often the dev tip, so the next
    unpinned timeout is the same SHA; a later tip move must not drop that circuit."""
    from auditor.audit_api import app

    set_limits({"validate.timeout_breaker_runs": 2, "validate.test_timeout_s": 900})
    runs = _timing_out(monkeypatch)
    client = TestClient(app)
    repo = Path(mono["out"]).parent / "mono"
    pinned = _head(repo)

    def post(**extra) -> dict:
        r = client.post("/audit/validate_patch", json={"repo": "mono", "patch": FIX + NEW_TEST, **extra})
        assert r.status_code == 200, r.text
        return r.json()

    first = post(base_ref=pinned)
    assert first["base_sha"] == pinned and first.get("circuit") is None and runs == [900]
    second = post()  # same commit, as the dev tip
    assert second["base_sha"] == pinned and runs == [900, 900]
    assert validate_circuit.refusal(mono["out"], "mono", pinned)

    (repo / "README.md").write_text("dev moves on\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "dev moves on")
    moved = post()  # new tip: this record drops an entry a tip timeout unmarked as pinned
    assert moved["base_sha"] != pinned and runs == [900, 900, 900]

    started = time.monotonic()
    still = post(base_ref=pinned)
    assert time.monotonic() - started < 30 and runs == [900, 900, 900]  # refused before another suite run
    assert still["circuit"] == "open" and still["base_sha"] == pinned and still["skipped"]
    assert "timed out 2 run(s)" in still["skipped_reason"]


def test_only_a_person_clears_it_through_the_api(mono, monkeypatch) -> None:
    from auditor.audit_api import app

    validate_circuit.record(mono["out"], "mono", SHA, timed_out_run=True, timeout_s=1200)
    validate_circuit.record(mono["out"], "mono", SHA, timed_out_run=True, timeout_s=1200)
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared-secret")
    client = TestClient(app)
    work = agent_tokens.add("claude-code", "work")
    r = client.post("/audit/validate/circuits/clear", headers={"X-API-Token": work}, json={"repo": "mono"})
    assert r.status_code == 403 and validate_circuit.refusal(mono["out"], "mono", SHA)
    r = client.post("/audit/validate/circuits/clear", headers={"X-API-Token": "shared-secret"}, json={"repo": "mono"})
    assert r.status_code == 200 and [e["sha"] for e in r.json()["cleared"]] == [SHA]
    assert validate_circuit.refusal(mono["out"], "mono", SHA) == ""


@pytest.mark.parametrize("asked,ran", [(None, 1200), (300, 300), (99999, 1200)])
def test_the_route_clamps_to_the_configured_limit(mono, monkeypatch, asked, ran) -> None:
    from auditor.audit_api import app

    runs = _timing_out(monkeypatch)
    body = {"repo": "mono", "patch": FIX + NEW_TEST, **({"timeout_s": asked} if asked else {})}
    assert TestClient(app).post("/audit/validate_patch", json=body).status_code == 200
    assert runs == [ran]


def test_circuit_lock_stays_beside_the_state_file(tmp_path: Path) -> None:
    # pack-ai-code-auditor-bb9e04e161
    validate_circuit.record(tmp_path, "r", SHA, timed_out_run=True, timeout_s=1200)
    lock = tmp_path / "validate_circuit.json.lock"
    assert lock.exists() and not lock.is_symlink()
    assert lock.resolve().parent == tmp_path.resolve()
    assert not (tmp_path.parent / "validate_circuit.json.lock").exists()


def test_circuit_lock_rejects_a_symlink_that_leaves_the_state_dir(tmp_path: Path) -> None:
    """The lock must not follow a planted symlink out of the state directory.

    A source check for the token "safe_join" passes if that word is only in a comment, and says
    nothing about where the lock file is opened. The input is the lock path itself: a symlink at
    ``validate_circuit.json.lock`` pointing outside the state dir. ``record`` (what the
    validate_patch route calls) must refuse that path or replace it with a regular file inside the
    state dir, and must not write the target.
    """
    from argus_cortex.fs import PathRefused

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "escaped.lock"
    secret.write_text("untouched")
    stat_before = secret.stat()
    state = tmp_path / "state"
    state.mkdir()
    planted = state / "validate_circuit.json.lock"
    planted.symlink_to(secret)
    try:
        validate_circuit.record(state, "benign_repo", SHA, timed_out_run=True, timeout_s=1200)
    except PathRefused:
        refused = True
    else:
        refused = False
    assert secret.read_text() == "untouched"
    assert secret.stat().st_mtime == stat_before.st_mtime
    assert secret.stat().st_atime == stat_before.st_atime
    assert not (outside / "validate_circuit.json.lock").exists()
    assert not (tmp_path.parent / "validate_circuit.json.lock").exists()
    if not refused:
        assert planted.is_file() and not planted.is_symlink()
        assert planted.resolve().is_relative_to(state.resolve())
    else:
        assert planted.is_symlink()  # refusal happens before the link is replaced
