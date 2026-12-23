"""The trust flow (``auditor/trust_flow.py``): the packs agents claimed, and the merge route's own answer for each."""
from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from auditor import action_record, agent_usage, merge_grants, merge_trust, repo_readiness, suspension, trust_flow, usage_store
from auditor import autonomy as au
from tests.test_autonomy import CC, cfg

CURSOR = "cursor:grok-4.7"
NOW = datetime.now(UTC)


def rec(n: int, kind: str, pack: str, *, agent: str = CC, tier: str = "LOW", repo: str = "a", cls: str = "",
        path: str = "a/x.py", outcome: str = "done", success: bool = True, ms: int = 1) -> dict[str, Any]:
    return {"at": (NOW - timedelta(days=2) + timedelta(minutes=n)).isoformat(timespec="seconds"), "id": f"request:{n}",
            "agent": agent, "model": None, "tier": tier, "security": False, "action_type": kind, "repo": repo,
            "pack_id": pack, "finding_class": cls, "path": path, "outcome": outcome, "success": success,
            "error_class": None, "tokens_in": None, "tokens_out": None, "usd": None, "cost_basis": None,
            "billing": "unknown", "duration_ms": ms, "request_id": str(n), "session_id": None, "origin": None,
            "source": "action_log"}


def store(out: Path, records: list[dict[str, Any]], index: Sequence[dict[str, Any]] = ()) -> None:
    stamp = NOW.isoformat(timespec="seconds")
    (out / usage_store.RECORDS_NAME).write_text(json.dumps(
        {"generated_at": stamp, "window_days": 7, "since": stamp, "until": stamp, "records": records}))
    (out / "agent_packs").mkdir(exist_ok=True)
    (out / "agent_packs" / "INDEX.json").write_text(json.dumps({"packs": list(index)}))


@pytest.fixture
def merging(monkeypatch: pytest.MonkeyPatch) -> None:
    """The server has a merge identity, and every repo's CI counts but ``dark``'s."""
    monkeypatch.setenv("AI_AUDIT_MERGE_TOKEN", "not-a-real-token")
    monkeypatch.setattr(merge_trust, "github_slug", lambda repo: f"o/{repo}")
    monkeypatch.setattr(repo_readiness, "ci_merge_signal", lambda repo, out=None, now=None: repo_readiness.MergeSignal(
        repo != "dark", "" if repo != "dark" else "red"))


def _mergers(doc: dict[str, Any]) -> dict[tuple[str, str], dict[str, int]]:
    got: dict[tuple[str, str], dict[str, int]] = {}
    for f in doc["flows"]:
        got.setdefault((f["agent"], f["tier"]), {})[f["merger"]] = f["packs"]
    return got


def test_who_merges_is_the_merge_routes_answer(tmp_path: Path, merging: None) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {
        f"{CC}/LOW": {"agent": CC, "tier": "LOW", "rank": "merge", "reason": "earned"}}}))
    grant = merge_grants.add(agent=CURSOR, repos=["a"], reason="a trial of small fixes in one repo", by="robin",
                             expires=NOW + timedelta(days=2), tier_ceiling="LOW", output_dir=tmp_path)
    store(tmp_path, [
        rec(1, "claim", "p1"),  # earned
        rec(2, "claim", "p2", cls="fail_open"),  # a sensitive class
        rec(3, "claim", "p3", path="db/migrations/1.py"),  # a sensitive path
        rec(4, "claim", "p4"),  # a sensitive title
        rec(5, "claim", "p5", path="config/autonomy.yaml"),  # the merge policy
        rec(12, "claim", "p8", path=".github/workflows/ci.yml"),  # the merge App may not change a workflow
        rec(6, "claim", "p6", repo="dark"),  # a repo whose CI is no merge signal
        rec(7, "claim", "p7", tier="MEDIUM"),  # no rank in this tier
        rec(8, "claim", "c1", agent=CURSOR), rec(9, "claim", "c2", agent=CURSOR, repo="b"),  # the grant's repo, another
        rec(10, "claim", "c3", agent=CURSOR, tier="MEDIUM"),  # above the grant's tier
        rec(11, "claim", "c4", agent=CURSOR, cls="secret_exposure"),  # a grant never covers a sensitive change
    ], [{"id": "p4", "title": "Can drop the table", "severity": "LOW", "repo": "a", "status": "open", "kind": "nightly"}])
    doc = trust_flow.build(tmp_path, cfg=cfg())
    assert _mergers(doc) == {
        (CC, "LOW"): {"earned": 1, "person": 6}, (CC, "MEDIUM"): {"person": 1},
        (CURSOR, "LOW"): {f"grant:{grant['id']}": 1, "person": 2}, (CURSOR, "MEDIUM"): {"person": 1}}
    assert sum(doc["reasons"]["person"].values()) == 10
    assert [g["id"] for g in doc["grants"]] == [grant["id"]]
    assert doc["open"] == {"LOW": 1, "MEDIUM": 0, "HIGH": 0}


def test_without_a_merge_identity_nothing_is_the_servers(tmp_path: Path, merging: None,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {
        f"{CC}/LOW": {"agent": CC, "tier": "LOW", "rank": "merge", "reason": "earned"}}}))
    for name in ("AI_AUDIT_MERGE_TOKEN", "AI_AUDIT_MERGE_APP_ID", "AI_AUDIT_MERGE_APP_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    store(tmp_path, [rec(1, "claim", "p1")])
    assert _mergers(trust_flow.build(tmp_path, cfg=cfg())) == {(CC, "LOW"): {"person": 1}}


def test_a_suspended_class_opens_no_pr(tmp_path: Path, merging: None, monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"id": "s1", "repo": "a", "finding_class": "race", "agent": CC, "reason": "two reverts"}
    monkeypatch.setattr(suspension, "active", lambda out=None: [row])
    monkeypatch.setattr(suspension, "covering", lambda repo, cls, agent, output_dir=None: row if cls == "race" else None)
    store(tmp_path, [rec(1, "claim", "p1", cls="race"), rec(2, "claim", "p2", cls="leak")])
    assert _mergers(trust_flow.build(tmp_path, cfg=cfg())) == {(CC, "LOW"): {"no_pr": 1, "person": 1}}


def test_a_claim_counts_once_per_agent_with_its_last_result(tmp_path: Path, merging: None) -> None:
    store(tmp_path, [
        rec(1, "claim", "p1"), rec(2, "release", "p1"), rec(3, "claim", "p1"), rec(4, "validate", "p1", outcome="resolved"),
        rec(5, "session", "p1", outcome="open"),  # says nothing about a result already left
        rec(6, "claim", "p1", agent=CURSOR), rec(7, "wontfix", "p1", agent=CURSOR),
        rec(8, "claim", "p2"), rec(9, "validate", "p2", outcome="failed", success=False),
        rec(10, "claim", "p3", success=False, outcome="refused"),  # another agent holds it
        rec(11, "claim", "p4", agent="token"),  # the shared token names no agent
        rec(12, "validate", "p5", outcome="resolved"),  # validated without a claim
    ])
    doc = trust_flow.build(tmp_path, cfg=cfg())
    none = dict.fromkeys(trust_flow.RESULTS, 0)
    assert doc["results"] == [{"agent": CC, "tier": "LOW", **none, "resolved": 1, "none": 1},
                              {"agent": CURSOR, "tier": "LOW", **none, "wontfix": 1}]
    assert sum(f["packs"] for f in doc["flows"]) == 3 == sum(doc["repos"].values()) and doc["shared_token_packs"] == 1


def test_a_session_counts_from_its_end_not_its_start(tmp_path: Path, merging: None) -> None:
    """The record puts a session at its start, before the claim the session makes."""
    store(tmp_path, [rec(1, "session", "p1", outcome="open", ms=20 * 60_000), rec(2, "claim", "p1")])
    assert [r["returned"] for r in trust_flow.build(tmp_path, cfg=cfg())["results"]] == [1]


def test_a_later_result_sorts_after_its_claim_whatever_the_timestamp_form(client: TestClient, tmp_path: Path,
                                                                          merging: None) -> None:
    """A result known later must follow its claim even when the stored stamps differ only in form.

    An offset, a ``Z`` suffix and fractional seconds string-sort apart from the instant they name, so the raw
    ``at`` would put this result before the claim and drop it (``GET /audit/trust/flow.json``)."""
    claim_utc = (NOW - timedelta(hours=3)).replace(microsecond=0)
    result_utc = claim_utc + timedelta(minutes=30)
    # +01:00 makes the earlier claim's clock read later than the Z-form result that follows it
    claim_at = (claim_utc + timedelta(hours=1)).isoformat(timespec="seconds").replace("+00:00", "+01:00")
    result_at = result_utc.isoformat(timespec="microseconds").replace("+00:00", "Z")
    assert result_at < claim_at
    store(tmp_path, [
        {**rec(1, "claim", "p1"), "at": claim_at},
        {**rec(2, "validate", "p1", outcome="resolved"), "at": result_at},
    ])
    none = dict.fromkeys(trust_flow.RESULTS, 0)
    assert client.get("/audit/trust/flow.json").json()["results"] == [
        {"agent": CC, "tier": "LOW", **none, "resolved": 1}]


def test_a_pack_another_packs_run_resolved_takes_its_own_status(tmp_path: Path, merging: None) -> None:
    """One validate_patch run over several packs is recorded on the first alone."""
    def entry(pack: str, status: str, at: datetime) -> dict[str, Any]:
        return {"id": pack, "status": status, "status_updated_at": at.isoformat(), "severity": "LOW", "repo": "a",
                "kind": "nightly"}

    before, after = NOW - timedelta(days=1), NOW + timedelta(hours=1)
    store(tmp_path, [
        rec(1, "claim", "p1"), rec(2, "claim", "p2"), rec(3, "validate", "p1", outcome="resolved"),
        rec(4, "claim", "p3"),  # settled after the record: whose result it is isn't known
        rec(5, "claim", "p4"), rec(6, "claim", "p4", agent=CURSOR),  # the last to claim it holds the result
    ], [entry("p1", "resolved", before), entry("p2", "resolved", before), entry("p3", "resolved", after),
        entry("p4", "wontfix", before)])
    none = dict.fromkeys(trust_flow.RESULTS, 0)
    assert trust_flow.build(tmp_path, cfg=cfg())["results"] == [
        {"agent": CC, "tier": "LOW", **none, "resolved": 2, "none": 2},
        {"agent": CURSOR, "tier": "LOW", **none, "wontfix": 1}]


def test_an_agent_with_no_history_shows_the_rank_decide_answers(tmp_path: Path, merging: None) -> None:
    suspension.suspend(reason="everything stops while we look into it", by="robin", output_dir=tmp_path)
    store(tmp_path, [rec(1, "claim", "p1")])
    doc = trust_flow.build(tmp_path, cfg=cfg())
    assert doc["ranks"] == [{"agent": CC, "tier": t, "rank": "report"} for t in ("LOW", "MEDIUM", "HIGH")]
    assert _mergers(doc) == {(CC, "LOW"): {"no_pr": 1}}


def test_the_route_filters_by_repo_and_parses_no_pack(client: TestClient, tmp_path: Path, merging: None,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.get("/audit/trust/flow.json").status_code == 404
    store(tmp_path, [rec(1, "claim", "p1"), rec(2, "claim", "p2", repo="b", tier="HIGH")])
    for module, name in ((agent_usage, "load_pack_records"), (action_record, "records")):
        monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("built in the API process"))
    whole, one = (client.get("/audit/trust/flow.json", params=p).json() for p in ({}, {"repo": "b"}))
    assert sum(f["packs"] for f in whole["flows"]) == 2
    assert [(f["tier"], f["packs"]) for f in one["flows"]] == [("HIGH", 1)] and one["repos"] == whole["repos"]


def unit(agent: str, tier: str, **counts: int) -> dict[str, Any]:
    return {"agent": agent, "tier": tier, "rank": "pr", "n": 30, "run": 0, "prs": 0, "pending": 0, "unproven": 0,
            "harms": 0, "not_counted": 0, **counts}


def test_earned_counts_the_clean_run_apart_from_the_work_claimed(client: TestClient, tmp_path: Path) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {
        "a/LOW": unit(CC, "LOW", prs=40, run=25, pending=5, unproven=2, harms=1),
        "b/LOW": unit(CURSOR, "LOW", prs=100, run=1, pending=99),
        "c/HIGH": unit(CC, "HIGH"),
        "unknown/LOW": unit("unknown", "LOW", not_counted=7),
    }}))
    got = client.get("/audit/trust/earned.json").json()
    assert [(u["agent"], u["tier"], u["run"], u["pending"], u["earlier"]) for u in got["units"]] == [
        (CC, "LOW", 25, 5, 7), (CURSOR, "LOW", 1, 99, 0)]
    assert got["mature_days"] == 7 and got["unnamed_prs"] == 7 and "claimed" in got["note"]


def test_range_keeps_the_last_day_or_week_of_the_record_and_refuses_the_rest(client: TestClient, tmp_path: Path,
                                                                             merging: None) -> None:
    store(tmp_path, [rec(1, "claim", "old"), {**rec(2, "claim", "new"), "at": (NOW - timedelta(hours=2)).isoformat()}])
    path = tmp_path / usage_store.RECORDS_NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "since": (NOW - timedelta(days=7)).isoformat()}))
    got = {r: client.get("/audit/trust/flow.json", params={"range": r}).json() for r in ("day", "week")}
    assert [sum(f["packs"] for f in got[r]["flows"]) for r in ("day", "week")] == [1, 2]
    assert got["day"]["range"] == "day" and got["day"]["record"]["since"] > got["week"]["record"]["since"]
    assert client.get("/audit/trust/flow.json", params={"range": "month"}).status_code == 422


def test_a_record_without_a_readable_end_still_answers_the_range_asked(client: TestClient, tmp_path: Path,
                                                                      merging: None) -> None:
    store(tmp_path, [rec(1, "claim", "old"), {**rec(2, "claim", "new"), "at": (NOW - timedelta(hours=2)).isoformat()}])
    path = tmp_path / usage_store.RECORDS_NAME
    path.write_text(json.dumps({**json.loads(path.read_text()), "until": "not a time"}))
    day = client.get("/audit/trust/flow.json", params={"range": "day"}).json()
    assert day["range"] == "day" and sum(f["packs"] for f in day["flows"]) == 1


def test_the_repo_counts_are_those_of_the_range_asked(client: TestClient, tmp_path: Path, merging: None) -> None:
    store(tmp_path, [rec(1, "claim", "old", repo="gone"),
                     {**rec(2, "claim", "new", repo="here"), "at": (NOW - timedelta(hours=2)).isoformat()}])
    got = {r: client.get("/audit/trust/flow.json", params={"range": r}).json()["repos"] for r in ("day", "week")}
    assert got == {"day": {"here": 1}, "week": {"gone": 1, "here": 1}}


def test_a_state_that_is_not_what_it_should_be_answers_with_the_detail_not_a_bare_500(client: TestClient,
                                                                                    tmp_path: Path) -> None:
    for state in ([], {"units": {"x": {"tier": "LOW"}}}, {"units": []}):
        (tmp_path / au.STATE_NAME).write_text(json.dumps(state))
        r = client.get("/audit/trust/earned.json")
        assert r.status_code == 500 and "autonomy state is invalid" in r.json()["detail"], state


def test_the_maturing_period_falls_back_to_the_policys_not_the_built_in_one(client: TestClient, tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / au.STATE_NAME).write_text(json.dumps({"units": {}}))
    monkeypatch.setattr(au, "load_config", lambda *a, **k: au.Config(mature_days=14))
    assert client.get("/audit/trust/earned.json").json()["mature_days"] == 14


def test_shared_token_claim_does_not_hide_settled_status_from_named_claimant(tmp_path: Path, merging: None) -> None:
    """pack-ai-code-auditor-09d5cf8474: a later shared-token claim must not overwrite the named claimant's fallback."""
    store(tmp_path, [
        rec(1, "claim", "p1", agent=CC),
        rec(2, "claim", "p1", agent="token"),
    ], [{"id": "p1", "severity": "LOW", "repo": "a", "status": "resolved", "kind": "nightly",
         "status_updated_at": (NOW - timedelta(days=1)).isoformat(timespec="seconds")}])
    doc = trust_flow.build(tmp_path, cfg=cfg())
    none = dict.fromkeys(trust_flow.RESULTS, 0)
    assert doc["results"] == [{"agent": CC, "tier": "LOW", **none, "resolved": 1}]
    assert doc["shared_token_packs"] == 1
