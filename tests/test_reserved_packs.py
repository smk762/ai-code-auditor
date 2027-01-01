"""A pack a comparison's fixed sample waits for is kept for its arm: other agents aren't handed it and can't claim it."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auditor import agent_tokens, audit_api, clear_packs, comparisons
from auditor.agent_pack import rebuild_index, write_pack
from tests.test_agent_pack import _mk_pack

HAIKU, SONNET, OPUS = (f"claude-code:claude-{m}" for m in ("haiku-5.5", "sonnet-5.5", "opus-5.6"))
CONFIG = f"""comparisons:
  - name: low-t
    tier: LOW
    sample: samples/low-t.json
    arms:
      - {{agent: "{HAIKU}", model: claude-haiku-5-5}}
      - {{agent: "{SONNET}", model: claude-sonnet-5-5}}
"""


@pytest.fixture
def held(tmp_path: Path, monkeypatch, set_comparisons) -> dict[str, str]:
    """Four packs of one repo: each arm's one sampled pack, by its agent, and ``free``, which no sample names."""
    set_comparisons("comparisons: []\n")
    by_index: dict[int, str] = {}
    for i in range(40):  # the hash deals the arm, so look for a pack of each
        by_index.setdefault(comparisons.hash_int("low-t", f"pack-{i}") % 2, f"pack-{i}")
    got = {HAIKU: by_index[0], SONNET: by_index[1], "free": "pack-free"}
    for pid in got.values():
        write_pack(_mk_pack(pid, kind="nightly"), tmp_path)
    rebuild_index(tmp_path)
    samples = comparisons.config_file().parent / "samples"
    samples.mkdir(exist_ok=True)
    (samples / "low-t.json").write_text(json.dumps(
        {"comparison": "low-t", "tier": "LOW", "salt": "low-t", "arms": {a: [got[a]] for a in (HAIKU, SONNET)}}))
    set_comparisons(CONFIG)
    monkeypatch.setenv("AI_AUDIT_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("AI_AUDIT_API_TOKEN", "shared")
    return got


def _repo(out: Path) -> str:
    return str(json.loads((out / "agent_packs" / "INDEX.json").read_text())["packs"][0]["repo"])


def _handoff(**params) -> dict:
    return TestClient(audit_api.app).get("/audit/work/handoff", params=params).json()


def _claim(agent: str, pid: str, status: str = "claimed", **body):
    api = TestClient(audit_api.app, raise_server_exceptions=False)
    token = _claim.tokens.setdefault(agent, None) or agent_tokens.add(agent, "work")
    _claim.tokens[agent] = token
    return api.post(f"/audit/packs/{pid}/status", headers={"X-API-Token": token}, json={"status": status, **body})


@pytest.fixture(autouse=True)
def _fresh_tokens() -> None:
    _claim.tokens = {}


def test_the_bundle_leaves_a_reserved_pack_out_and_says_so(tmp_path, held) -> None:
    got = TestClient(audit_api.app).get("/audit/packs/bundle", params={"repo": _repo(tmp_path)}).json()
    assert [p["work_item_id"] for p in got["specialists"]] == [held["free"]]
    assert set(got["reserved"]) == {held[HAIKU], held[SONNET]} and HAIKU in got["reserved"][held[HAIKU]]


def test_a_hand_off_skips_it_with_the_reason_and_the_loops_own_keeps_it(tmp_path, held) -> None:
    repo, ids = _repo(tmp_path), ",".join([held[HAIKU], held["free"]])
    person = _handoff(repo=repo, ids=ids)
    assert person["ids"] == [held["free"]] and "low-t" in person["skipped"][0]["why"]
    assert "take_reserved" not in person["prompt"]  # no agent is taught to pass it by default
    loop = _handoff(repo=repo, ids=ids, loop=1)
    assert set(loop["ids"]) == {held[HAIKU], held["free"]} and '"take_reserved":true' in loop["prompt"]
    assert "claim any other pack without them" in loop["prompt"]  # a pack of the same file may be another arm's
    assert _handoff(ids=ids)["ids"] == [held["free"]]  # any number of repos


def test_only_its_own_arm_claims_it_unless_the_pack_was_named(held) -> None:
    for status in ("claimed", "in_progress"):
        r = _claim(OPUS, held[HAIKU], status)
        assert r.status_code == 409 and r.json()["detail"]["reserved_for"] == HAIKU, r.text
    assert _claim(SONNET, held[HAIKU]).status_code == 409  # the other arm's session would lose it too
    assert _claim(HAIKU, held[HAIKU]).status_code == 200
    assert _claim(OPUS, held["free"]).status_code == 200
    assert _claim(OPUS, held[SONNET], take_reserved=True).status_code == 200
    assert _claim(OPUS, held[SONNET], "in_progress").status_code == 200  # its holder's next step


def test_it_is_free_once_its_arm_has_had_its_try_or_stopped(tmp_path, held, set_comparisons) -> None:
    runs = tmp_path / "pack_loop"
    runs.mkdir(exist_ok=True)
    (runs / "2026-12-28.jsonl").write_text(json.dumps(
        {"comparison": "low-t", "pick": {"id": held[HAIKU]}, "agent": HAIKU, "model": "claude-haiku-5-5",
         "started": True, "turns": 5, "cost_usd": 0.02, "status_after": "open"}) + "\n")
    assert set(clear_packs.reserved(tmp_path, held.values())) == {held[SONNET]}
    set_comparisons(CONFIG.replace("model: claude-sonnet-5-5", "model: claude-sonnet-5-5, stop: 2026-12-01"))
    assert clear_packs.reserved(tmp_path, held.values()) == {}


def test_a_config_that_cant_be_read_stops_no_claim(tmp_path, held, set_comparisons, caplog) -> None:
    set_comparisons("comparisons: [oops")
    assert clear_packs.reserved(tmp_path, [held[HAIKU]]) == {}
    assert "no pack is held" in caplog.text
    assert _claim(OPUS, held[HAIKU]).status_code == 200
