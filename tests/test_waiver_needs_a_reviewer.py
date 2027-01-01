"""A bug or security pack's waiver needs a human reviewer (pack-ai-code-auditor-3454d406d9).

The alwaysApply rule an agent reads told it to add `"evidence_waiver":"<why>"` whenever no test could
exercise the finding, with nothing limiting who approves it: an agent could waive its own evidence and
the pack resolved. The flow served to every repo, and the copy installed in argus-cortex, both say now
that a waiver for a bug or security pack resolves only after a person signs off on the reason.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from auditor import pack_awareness as pa

ROOT = Path(__file__).resolve().parents[1]
CORTEX_RULE = (ROOT / "tests" / "fixtures" / "pack_awareness_drift" / "argus-cortex" / pa.RULE_RELPATH)
# The same stale copy in another suite repo (pack-ai-code-auditor-df547b5b2c), and this repo's own rule.
IRIS_RULE = (ROOT / "tests" / "fixtures" / "pack_awareness_drift" / "argus-iris" / pa.RULE_RELPATH)
ECHO_RULE = (ROOT / "tests" / "fixtures" / "pack_awareness_drift" / "argus-echo" / pa.RULE_RELPATH)
OWN_RULE = ROOT / ".cursor" / "rules" / "agent-coding-packs.mdc"


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_served_flow_bars_an_agent_from_waiving_its_own_bug_or_security_evidence() -> None:
    flat = _flat(pa.render_flow("argus-cortex"))
    assert "do not waive your own evidence" in flat
    assert 'for a bug or security pack, `"evidence_waiver":"<why>"` resolves it only after a human reviewer' in flat


def test_this_repos_agent_notes_bar_it_too() -> None:
    """AGENTS.md said a waiver "resolves it anyway", with no exception (pack-ai-code-auditor-ce9231e648)."""
    flat = _flat((ROOT / "AGENTS.md").read_text(encoding="utf-8"))
    assert "For a bug or security pack do not waive your own evidence" in flat
    assert "The waiver is sent only once they accept the reason." in flat


def test_the_copy_installed_in_argus_cortex_says_the_same() -> None:
    flat = _flat(CORTEX_RULE.read_text(encoding="utf-8"))
    assert "do not waive your own evidence" in flat
    assert 'for a bug or security pack, `"evidence_waiver":"<why>"` resolves it only after a human reviewer' in flat


@pytest.mark.parametrize("rule", [IRIS_RULE, ECHO_RULE, OWN_RULE], ids=["argus-iris-copy", "argus-echo-copy", "this-repo-rule"])
def test_a_self_issued_waiver_is_not_offered_as_a_way_to_close_a_bug_or_security_pack(rule: Path) -> None:
    """`"evidence_waiver":"<why>"` beside "recorded and counted" alone let an agent close a pack unaided."""
    flat = _flat(rule.read_text(encoding="utf-8"))
    assert "do not waive your own evidence" in flat
    assert "for a bug or security pack" in flat
    assert "resolves it only after a human reviewer" in flat
