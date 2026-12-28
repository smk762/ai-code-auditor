"""``auditor/protected_paths.py``: one list of the files an agent may not change on its own say, read by every gate."""
from __future__ import annotations

import fnmatch
from dataclasses import replace
from pathlib import Path

import pytest

from auditor import autonomy, person_packs, pr_labeller, pr_labels, pre_merge_review
from auditor import protected_paths as pp

ROOT = Path(__file__).resolve().parents[1]
GROUPS = (pp.MERGE_POLICY, pp.JUDGES, pp.AGENT_TEXT, pp.LOOP_CONTROLS)


def _rank(path: str, tmp_path: Path) -> str:
    """What decide answers an agent pinned at merge in every tier, as a person's grant makes it."""
    pin = {"repo": "*", "agent": "*", "tier": "*", "rank": "merge", "reason": "granted"}
    cfg = replace(autonomy.load_config(), ceiling="merge", overrides=(pin,))
    return autonomy.decide("ai-code-auditor", agent="a:b", tier="LOW", paths=[path], title="tidy up",
                           output_dir=tmp_path, cfg=cfg).rank


@pytest.mark.parametrize("path", pp.JUDGES)
def test_a_judge_is_never_merged_by_the_server_and_is_labelled(path: str, tmp_path: Path) -> None:
    assert _rank(path, tmp_path) == "pr"
    assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up")
    assert pre_merge_review.why_needed(base="dev", body="", author_is_bot=False, additions=1, paths=[path],
                                       title="tidy up", min_lines=400)


@pytest.mark.parametrize("path", ["auditor/pr_labels.py", "auditor/pr_labeller.py", "auditor/pr_card.py",
                                  "auditor/pr_state.py"])
def test_what_writes_a_prs_labels_and_card_is_labelled(path: str) -> None:
    assert pr_labels.TOUCHES_HARNESS in pr_labeller.sensitive([path], "tidy up")


def test_an_ordinary_file_still_merges_at_that_rank(tmp_path: Path) -> None:
    assert _rank("auditor/work.py", tmp_path) == "merge"
    assert not pr_labeller.sensitive(["auditor/work.py"], "tidy up")


def test_the_list_protects_itself() -> None:
    assert autonomy.policy_reason(["auditor/protected_paths.py"])
    assert person_packs.person_only({"file_path": "auditor/protected_paths.py"})  # nor may the loop work on it


def test_every_protected_module_exists() -> None:
    """A renamed module would leave a glob that holds nothing."""
    named = {g for group in GROUPS for g in group if g.startswith(("auditor/", "config/", "ecosystem/", "scripts/")) and "*" not in g}
    # optional or made on the host, so not in the repo
    missing = {g for g in named if not (ROOT / g).is_file()} - {"config/prompts.yaml"}
    assert not missing


def test_each_gate_is_built_from_the_one_list() -> None:
    assert autonomy.POLICY_PATHS == (*pp.MERGE_POLICY, *pp.JUDGES)
    assert pr_labeller.HARNESS_PATHS == pp.AGENT_TEXT
    assert person_packs.HARNESS_PATHS == tuple(f"*{p}" for p in pp.LOOP_CONTROLS)
    for p in pp.LOOP_CONTROLS:
        assert person_packs.person_only({"file_path": f"/host/r/{p}"}), p
        assert any(fnmatch.fnmatch(p, g) for g in person_packs.HARNESS_PATHS)
