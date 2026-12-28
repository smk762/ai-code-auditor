"""A local model in a comparison's fixed sample (#2551): the sample names its packs, and nothing else gives it one."""
from __future__ import annotations

import json
from typing import Any

import pytest

from auditor import (
    agents_config,
    comparison_report,
    comparison_sample,
    comparisons,
    fix_loop,
    pack_loop,
    task_routing,
)
from tests.test_local_models import MODEL
from tests.test_pack_loop import _e, _index
from tests.test_pack_loop_hand_over import PLAIN, Night
from tests.test_side_by_side import NAME, _compare

HAIKU = "claude-haiku-5-5"
QWEN = "fix-loop:qwen3.6-35b-a3b"
ARMS = f'''    arms:
      - {{agent: "claude-code:claude-haiku-5.5", model: {HAIKU}}}
      - {{agent: "{QWEN}", model: "{MODEL}"}}
'''
ROUTING = f"""version: 1
tasks:
  bug_security:
    LOW:
      salt: s
      standby_pct: 0
      regular_share:
        - {{agent: "claude-code:claude-haiku-5.5", model: {HAIKU}, share_pct: 100}}
trials:
  - name: {NAME}
    tier: LOW
    sample: samples/{NAME}.json
{ARMS}"""


def _packs(n: int) -> list[dict[str, Any]]:
    return [_e(f"p{i}", severity="LOW", title=PLAIN, file_path=f"pkg/f{i}.py") for i in range(n)]


@pytest.fixture(params=["comparisons", "task_routing"])
def night(request, tmp_path, monkeypatch, set_limits, set_comparisons) -> Night:
    """A drawn sample of 3 packs an arm, from a repo that never opted in to outside models."""
    monkeypatch.setattr("auditor.model_scope.opted_in", lambda _repo, **_k: False)
    got = Night(tmp_path, monkeypatch)
    set_limits({"spend.pack_loop_night_usd.anthropic": 10})
    set_comparisons(f"comparisons:\n  - name: {NAME}\n    tier: LOW\n{ARMS}")
    _index(got.out, _packs(30))
    doc = comparison_sample.draw(got.out, NAME, 3)
    assert not doc["short"]
    samples = comparisons.config_file().parent / "samples"
    samples.mkdir(exist_ok=True)
    (samples / f"{NAME}.json").write_text(json.dumps(doc))
    set_comparisons(f"comparisons:\n  - name: {NAME}\n    tier: LOW\n    sample: samples/{NAME}.json\n{ARMS}")
    routing = samples.parent / "routing.yaml"
    routing.write_text(ROUTING)
    monkeypatch.setenv(task_routing.ROUTING_CONFIG_ENV, str(routing))
    monkeypatch.setenv(pack_loop.ROUTING_MODE_ENV, request.param)
    got.dealt = doc["arms"]
    return got


def _pick(night: Night, pid: str) -> pack_loop.Pick:
    [pick], _ = pack_loop.select(night.out, ids=[pid])
    return pick


def test_only_a_pack_the_sample_deals_the_local_arm_may_go_to_it(night) -> None:
    mine, haikus = night.dealt[QWEN], night.dealt["claude-code:claude-haiku-5.5"]
    unnamed = next(f"p{i}" for i in range(30) if f"p{i}" not in {*mine, *haikus})
    assert pack_loop.route(_pick(night, mine[0])).model == MODEL
    for pid in (haikus[0], unnamed):
        assert pack_loop.arm_hold_code(MODEL, _pick(night, pid))[0] == "budget"
    # one answer kept for a repo or a model would give the local model packs nobody named, or none
    index = json.loads((night.out / "agent_packs" / "INDEX.json").read_text())["packs"]
    dealt = comparison_report.dealt(index, comparisons.load())
    assert sorted(e["id"] for e in dealt["arm"][(NAME, QWEN)]) == sorted(mine) and not dealt["held"]


def test_a_compare_run_works_the_local_arms_packs_free_and_the_nightly_leaves_them(night, monkeypatch) -> None:
    monkeypatch.setattr(fix_loop, "run_pack", lambda **_k: {
        "total_cost_usd": 0, "num_turns": 2, "usage": {"input_tokens": 5}, "result": "RESULT: blocked"})
    entries = [e for e in _packs(30) if e["id"] in night.dealt[QWEN]]
    assert night.run(entries).outcomes == []  # no budget for a local model: they wait for the run by hand
    _index(night.out, _packs(30))
    price = comparison_report.sample(night.out, NAME, 3)["arms"][1]
    assert (price["expected_usd"], price["worst_usd"]) == (0, 0)
    got = _compare(night)
    assert got["lanes"]["local"]["sessions"] == 3 and got["lanes"]["anthropic"]["sessions"] == 3
    assert got["spent"]["local"] == 0
    assert comparison_sample.plan(night.out, NAME)["complete"]
    # its one try had, each goes on to the tier's model rather than waiting for the local one for good
    for pid in night.dealt[QWEN]:
        r = pack_loop.route(_pick(night, pid))
        assert r.model == HAIKU and r.comparison != NAME


def test_the_checked_in_trial_is_the_same_in_both_configs() -> None:
    c = comparisons.by_name("low-local-1")
    assert c is not None and c.sample_ids
    [t] = [t for t in agents_config.load_routing_config().trials if t.name == c.name]
    assert (t.tier, str(t.start), t.sample) == (c.tier, str(c.start), c.sample)
    assert [(a.agent, a.model) for a in t.arms] == [(a.agent, a.model) for a in c.arms]
