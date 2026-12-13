"""#268: a pack resolves through validate_patch, with evidence. A direct "resolved" is refused unless a person gives
a reason, and every such override is counted by the evidence.direct_resolve gate.

Before this, any caller with the API token could resolve a pack with a note: 411 of 3,342 resolutions in 30 days, all
invisible to the evidence gates. Permissions are enforced in the one writer, not in the instructions agents read."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auditor.agent_pack  # ValidatedPass is looked up at call time: these files must load on dev
from auditor import trust_metrics as tm
from auditor.agent_pack import (
    MIN_OVERRIDE_CHARS,
    OVERRIDE_PREFIX,
    DirectResolveRefused,
    load_pack,
    rebuild_index,
    update_pack_status,
    write_pack,
)
from auditor.trust_eval import build_gates
from tests.test_agent_pack import _client, _mk_pack

REASON = "fixed on dev by a16cf0c6, checked by hand"


def _seed(out: Path, pid: str = "pack-a") -> None:
    write_pack(_mk_pack(pid, kind="nightly"), out)
    rebuild_index(out)


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    _seed(tmp_path)
    return _client(tmp_path, monkeypatch)


# ── the writer ───────────────────────────────────────────────────────────────

def test_the_writer_refuses_a_resolve_without_evidence_or_a_reason_and_writes_nothing(tmp_path: Path) -> None:
    _seed(tmp_path)
    for reason in ("", "x" * (MIN_OVERRIDE_CHARS - 1)):
        with pytest.raises(DirectResolveRefused, match="base_ref"):
            update_pack_status(tmp_path, "pack-a", "resolved", "Already fixed on dev", override_reason=reason)
    assert load_pack(tmp_path, "pack-a")["status"] == "open"


def test_an_override_is_recorded_with_its_reason_and_validate_patch_needs_none(tmp_path: Path) -> None:
    _seed(tmp_path)
    out = update_pack_status(tmp_path, "pack-a", "resolved", "from the pack page", override_reason=REASON)
    assert out["status"] == "resolved" and out["status_note"] == f"{OVERRIDE_PREFIX}{REASON} (from the pack page)"
    _seed(tmp_path, "pack-b")
    out = update_pack_status(tmp_path, "pack-b", "resolved", "validate_patch passed (repo=r, tool=pytest)",
                             via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id="pack-b"))
    assert out["status_note"] == "validate_patch passed (repo=r, tool=pytest)"


def test_a_pass_built_for_another_pack_resolves_nothing(tmp_path: Path) -> None:
    """A ValidatedPass is evidence for the pack validate_patch ran for, not for any pack a caller names with it."""
    _seed(tmp_path)
    _seed(tmp_path, "pack-b")
    with pytest.raises(DirectResolveRefused, match="pack-b"):
        update_pack_status(tmp_path, "pack-a", "resolved", "validate_patch passed",
                           via_validate_patch=auditor.agent_pack.ValidatedPass("r", pack_id="pack-b"))
    assert load_pack(tmp_path, "pack-a")["status"] == "open"


@pytest.mark.parametrize("claim", [True, 1, "true", {"passed": True}])
def test_a_plain_flag_or_request_value_is_not_proof_of_validation(tmp_path: Path, claim: object) -> None:
    """Only the record validate_patch builds (``ValidatedPass``) skips the bar: a bool, string or dict a caller
    forwards from request input can't resolve a pack, and nothing is written."""
    _seed(tmp_path)
    with pytest.raises((DirectResolveRefused, TypeError)):
        update_pack_status(tmp_path, "pack-a", "resolved", "trust me", via_validate_patch=claim)
    assert load_pack(tmp_path, "pack-a")["status"] == "open"


def test_other_statuses_are_unaffected(tmp_path: Path) -> None:
    _seed(tmp_path)
    for st in ("claimed", "in_progress", "open", "wontfix", "obsolete", "unverified"):
        assert update_pack_status(tmp_path, "pack-a", st, "n")["status"] == st


# ── the route (what a curl from an agent hits) ───────────────────────────────

def test_the_status_route_refuses_a_direct_resolve_and_says_how_to_prove_it(client, tmp_path: Path) -> None:
    r = client.post("/audit/packs/pack-a/status", json={"status": "resolved", "note": "Already fixed on dev by abc123"})
    assert r.status_code == 422
    assert "validate_patch" in r.json()["detail"] and "base_ref" in r.json()["detail"]
    assert load_pack(tmp_path, "pack-a")["status"] == "open"
    r = client.post("/audit/packs/pack-a/status", json={"status": "resolved", "override_reason": REASON})
    assert r.status_code == 200 and r.json()["status_note"].startswith(OVERRIDE_PREFIX)
    assert client.post("/audit/packs/pack-a/status", json={"status": "wontfix", "note": "false positive"}).status_code == 200


def test_the_cli_goes_through_the_same_writer() -> None:
    src = (Path(__file__).resolve().parents[1] / "cli.py").read_text()
    block = src[src.index("elif args.set_status:"):src.index("elif args.pack_id:")]
    assert "override_reason=args.override_reason" in block and "DirectResolveRefused" in block
    assert "via_validate_patch" not in block  # the CLI never claims a validate_patch result


def test_agent_instructions_point_at_validate_patch_for_an_already_fixed_pack(tmp_path: Path) -> None:
    from auditor import pack_awareness, work

    _seed(tmp_path)
    prompt = work.handoff(tmp_path, "argus-cortex", ["pack-a"], base_url="http://h")["prompt"]
    assert "already fixed on dev, prove it" in prompt and "base_ref" in prompt and 'Never set "resolved"' in prompt
    assert "base_ref" in Path(pack_awareness.__file__).read_text()


# ── the metric and the gate ──────────────────────────────────────────────────

def _pv(pid: str, note: str, days_ago: float, now: datetime) -> tm.PackView:
    return tm.pack_view({"work_item_id": pid, "kind": "nightly", "status": "resolved", "repo": {"name": "r"},
                         "status_history": [{"status": "resolved", "note": note,
                                             "at": (now - timedelta(days=days_ago)).isoformat()}]})


def test_overrides_are_counted_from_the_refusal_on_and_only_in_the_window() -> None:
    now = tm.DIRECT_RESOLVE_REFUSED_AT + timedelta(days=10)
    packs = [_pv("v1", "validate_patch passed (repo=r, tool=pytest)", 1, now),
             _pv("o1", OVERRIDE_PREFIX + REASON, 2, now),
             _pv("m1", "closed by the extraction sync", 3, now),
             _pv("old", "Already fixed on dev", 12, now)]  # before the refusal shipped: not counted
    events = tm.resolution_events(packs)
    assert {e["pack_id"]: e["method"] for e in events} == {
        "v1": "validator:pytest", "o1": "override", "m1": "manual", "old": "manual"}
    d = tm.direct_resolve_window(events, now, 14)
    assert (d["resolutions"], d["overrides"], d["manual"], d["override_ids"]) == (3, 1, 1, ["o1"])
    assert tm.false_resolve_metric(events, now=now)["direct"] == d


@pytest.mark.parametrize("overrides, n, status", [(1, 20, "pass"), (2, 20, "fail"), (0, 19, "insufficient")])
def test_the_direct_resolve_gate(overrides: int, n: int, status: str) -> None:
    g = {x.id: x for x in build_gates({"false_resolve": {"direct": {"days": 14, "resolutions": n, "overrides": overrides}}},
                                      None)}
    assert g["evidence.direct_resolve"].status == status
    assert not g["evidence.direct_resolve"].informational  # in the exit criteria


def test_the_refusal_date_is_when_direct_resolves_stopped() -> None:
    assert tm.DIRECT_RESOLVE_REFUSED_AT == datetime(2026, 12, 1, tzinfo=UTC)
    from auditor import agent_pack
    assert agent_pack.OVERRIDE_PREFIX == tm.OVERRIDE_PREFIX  # one prefix, written and read
