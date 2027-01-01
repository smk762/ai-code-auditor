"""A readiness result that is not a mapping is a no for the merge signal, not a crash (auditor/repo_readiness.py)."""
from __future__ import annotations

from auditor import repo_readiness


def test_a_truthy_non_mapping_readiness_result_is_a_no_not_a_crash() -> None:
    signal = repo_readiness.merge_signal(["legacy", "readiness", "file"])
    assert signal.ok is False
    assert signal.reason
