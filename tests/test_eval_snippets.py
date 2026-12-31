"""An eval-bot snippet, applied to ``config/routing.yaml`` as it is, changes only what its proposal is about."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from auditor import agents_config, chancellor, eval_bot, governance_surfaces, rankings, task_routing
from auditor.profile import REPO_ROOT

OPUS_5 = ("claude-code:claude-opus-5.5", "claude-opus-5-5")
OPUS_8 = ("claude-code:claude-opus-5.6", "claude-opus-5-6")
CARBON = ("fix-loop:gemini-4-carbon", "gemini/gemini-4-carbon")
HAIKU = ("claude-code:claude-haiku-5.5", "claude-haiku-5-5")
LITE = ("fix-loop:gemini-3.5-flash-lite", "gemini/gemini-3.5-flash-lite")
HELIUM = ("fix-loop:gemini-helium", "gemini/gemini-helium")


LUNA = ("fix-loop:gpt-5.6-luna", "openrouter/openai/gpt-5.6-luna")
GROK = ("fix-loop:grok-4.7", "xai/grok-4.7")
FABLE = ("claude-code:claude-fable-5.2", "claude-fable-5-2")
CELLS = {"LOW": {LUNA: 75, HAIKU: 15, LITE: 10}, "MEDIUM": {HELIUM: 60, OPUS_8: 40},
         "HIGH": {OPUS_8: 80, GROK: 10, CARBON: 5, FABLE: 5}}


def _config(tmp_path: Path) -> Path:
    """The checked-in routing config with these cells in it, so a change of the real shares changes no test."""
    doc = yaml.safe_load((REPO_ROOT / "config" / "routing.yaml").read_text(encoding="utf-8"))
    for sev, cell in CELLS.items():
        doc["tasks"]["bug_security"][sev]["regular_share"] = [
            {"agent": agent, "model": model, "share_pct": pct} for (agent, model), pct in cell.items()]
    doc["last_resort"] = [{"agent": agent, "model": model} for agent, model in (CARBON, FABLE)]
    config = tmp_path / "config"
    config.mkdir()
    (config / "routing.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    return config


def _doc(config: Path) -> dict[str, Any]:
    return yaml.safe_load((config / "routing.yaml").read_text(encoding="utf-8"))


def _row(who: tuple[str, str], usd: float) -> dict[str, Any]:
    return {"agent": who[0], "model": who[1], "n_total": 100, "resolve_rate": 0.9, "resolve_ci_low": 0.8,
            "resolve_ci_high": 0.95, "success_rate": 0.9, "usd_per_resolved": usd, "cleanup_overhead_ratio": 0.0,
            "cleanup_usd": 0.0, "initial_usd": usd, "total_lifecycle_usd": usd * 90, "harm_events": 0,
            "circuit_tripped": False, "accuracy_proven": True}


def _propose(out: Path, config: Path, monkeypatch: pytest.MonkeyPatch, sev: str, kind: str,
             *rows: dict[str, Any]) -> list[dict[str, Any]]:
    report = {"summary": {}, "groups": [{"task_type": "bug_security", "severity": sev, "ranked_models": list(rows)}]}
    monkeypatch.setattr(rankings, "compute_rankings", lambda *a, **k: report)
    return [p for p in eval_bot.run_eval_bot(out, config_dir=config)["proposals"] if p["kind"] == kind]


def _apply(config: Path, snippet: str) -> dict[str, Any]:
    """The routing config with *snippet*'s keys put in, once both of its loaders have accepted it."""
    doc = _doc(config)
    for task, tiers in yaml.safe_load(snippet)["tasks"].items():
        for tier, change in tiers.items():
            doc["tasks"][task][tier].update(change)
    applied = config / "applied.yaml"
    applied.write_text(yaml.safe_dump(doc), encoding="utf-8")
    agents_config.load_routing_config(applied)
    # What the pack loop makes of it for the router: a standby arm has a `weight` there, and a trial names its task.
    routed = {**copy.deepcopy(doc), "trials": []}
    for tiers in routed["tasks"].values():
        for cell in tiers.values():
            for arm in cell["standby"]:
                arm.pop("share_pct")
    task_routing.parse_routing_config(routed)
    return doc


def _shares(doc: dict[str, Any], sev: str) -> dict[str, float]:
    return {a["model"]: a["share_pct"] for a in doc["tasks"]["bug_security"][sev]["regular_share"]}


@pytest.mark.parametrize(("sev", "kind", "cheap", "dear", "keeps"), [
    ("HIGH", "promote_to_regular_share", OPUS_5, CARBON, 0.5),  # a model with no share of its own yet
    ("LOW", "rebalance_regular_share", HAIKU, LITE, 0.2),  # one that has some already
])
def test_applying_a_share_snippet_keeps_every_other_model_of_the_cell(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sev: str, kind: str, cheap: tuple[str, str],
        dear: tuple[str, str], keeps: float) -> None:
    config = _config(tmp_path)
    (found,) = _propose(tmp_path, config, monkeypatch, sev, kind, _row(cheap, 0.1), _row(dear, 1.0))
    before, applied = _doc(config), _apply(config, found["proposed_yaml_snippet"])
    was, now = _shares(before, sev), _shares(applied, sev)
    moved = was[dear[1]] * (1 - keeps)
    assert now == pytest.approx({**was, dear[1]: was[dear[1]] - moved, cheap[1]: was.get(cheap[1], 0) + moved})
    applied["tasks"]["bug_security"][sev]["regular_share"] = before["tasks"]["bug_security"][sev]["regular_share"]
    assert applied == before
    assert f"moves {moved:g} points" in found["rationale"]


def test_a_stopped_arm_that_is_promoted_starts_again_and_the_others_keep_their_stop(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    doc = _doc(config)
    arms = doc["tasks"]["bug_security"]["HIGH"]["regular_share"]
    arms[0]["share_pct"] = 70
    arms[1]["stop"] = arms[3]["stop"] = "2026-12-20"
    arms.append({"agent": OPUS_5[0], "model": OPUS_5[1], "share_pct": 10, "stop": "2026-12-20"})
    (config / "routing.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (found,) = _propose(tmp_path, config, monkeypatch, "HIGH", "promote_to_regular_share", _row(OPUS_5, 0.1), _row(OPUS_8, 1.0))
    after = {a["model"]: a for a in _apply(config, found["proposed_yaml_snippet"])["tasks"]["bug_security"]["HIGH"]["regular_share"]}
    assert (after[OPUS_5[1]]["share_pct"], after[OPUS_8[1]]["share_pct"]) == (45, 35) and "stop" not in after[OPUS_5[1]]
    assert sorted(a["model"] for a in after.values() if "stop" in a) == sorted((arms[1]["model"], arms[3]["model"]))


@pytest.mark.parametrize("kind", ["promote_to_regular_share", "rebalance_regular_share"])
def test_a_last_resort_model_is_not_proposed_below_high(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """The loader refuses one as an arm of a MEDIUM cell, however cheap it was there."""
    assert _propose(tmp_path, _config(tmp_path), monkeypatch, "MEDIUM", kind, _row(CARBON, 0.1), _row(HELIUM, 1.0)) == []


def test_a_seeded_standby_pool_loads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    doc = _doc(config)
    doc["tasks"]["bug_security"]["MEDIUM"]["standby"] = []
    (config / "routing.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (seed,) = _propose(tmp_path, config, monkeypatch, "MEDIUM", "seed_proving_ground")
    assert len(_apply(config, seed["proposed_yaml_snippet"])["tasks"]["bug_security"]["MEDIUM"]["standby"]) == 1


def _offered(out: Path) -> list[str]:
    src = chancellor.DefaultChancellorSources(out, mirrors={})
    return [str(p["proposal_id"]) for p in src.read_eval_proposals()]


@pytest.mark.parametrize("why", ["changed after it was made", "leaves out the cell's other models"])
def test_a_proposal_its_cell_no_longer_fits_is_not_offered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    """The cell changed, or the proposal is from before snippets kept the whole cell. The next run offers it again."""
    config = _config(tmp_path)
    monkeypatch.setattr(eval_bot, "REPO_ROOT", tmp_path)  # where the readers look for config/

    def run() -> dict[str, Any]:
        (found,) = _propose(tmp_path, config, monkeypatch, "HIGH", "promote_to_regular_share",
                            _row(OPUS_5, 0.1), _row(CARBON, 1.0))
        return found

    pid = run()["proposal_id"]
    assert pid in _offered(tmp_path)
    path = tmp_path / eval_bot.PROPOSALS_FILENAME
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["proposals"] = [p for p in saved["proposals"] if p["proposal_id"] == pid]
    if why.startswith("changed"):
        saved["proposals"][0]["replaces"][0]["share_pct"] = 60
    else:
        del saved["proposals"][0]["replaces"]
    path.write_text(json.dumps(saved), encoding="utf-8")

    (row,) = governance_surfaces.get_eval_proposals(tmp_path)["proposals"]
    assert row["status"] == "superseded" and why in row["superseded_because"]
    assert _offered(tmp_path) == []
    assert run()["proposal_id"] == pid and pid in _offered(tmp_path)

    path.write_text(json.dumps(saved), encoding="utf-8")
    eval_bot.reject(tmp_path, pid, reason="Opus 5.5 is being retired soon", recorded_by="cli")
    assert [p["status"] for p in eval_bot.load_proposals(tmp_path)["proposals"]] == ["rejected"]


def test_an_empty_replaces_list_matches_an_empty_cell(tmp_path: Path) -> None:
    config = _config(tmp_path)
    doc = _doc(config)
    doc["tasks"]["bug_security"]["LOW"]["regular_share"] = []
    (config / "routing.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    proposal = {
        "kind": "promote_to_regular_share",
        "task_type": "bug_security",
        "severity": "LOW",
        "proposed_yaml_snippet": "tasks: {}",
        "replaces": [],
    }

    (result,) = eval_bot.with_decisions(tmp_path, [proposal], config_dir=config)
    assert "superseded_because" not in result and result.get("status") != "superseded"


def test_a_saved_superseded_status_is_worked_out_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    (found,) = _propose(tmp_path, config, monkeypatch, "HIGH", "promote_to_regular_share", _row(OPUS_5, 0.1), _row(CARBON, 1.0))
    (row,) = eval_bot.with_decisions(tmp_path, [{**found, "status": "superseded", "superseded_because": "x"}], config_dir=config)
    assert row == found


def test_non_dict_routes_key_does_not_discard_tasks_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(tmp_path)
    doc = _doc(config)
    doc["routes"] = ["not-a-dict"]
    (config / "routing.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (found,) = _propose(tmp_path, config, monkeypatch, "HIGH", "promote_to_regular_share", _row(OPUS_5, 0.1), _row(CARBON, 1.0))
    assert found["proposed_yaml_snippet"]
    assert "tasks" in yaml.safe_load(found["proposed_yaml_snippet"])
