"""The cross-repo gate counts distinct repos, not list entries (patterns/pattern_proposer.py)."""
from __future__ import annotations

from auditor.contracts import CodeUnit
from patterns.pattern_proposer import propose_extraction_candidates

SIGNALS = {"ast_similarity_score": 0.9, "embedding_similarity_score": 0.9, "signature_compatibility_score": 0.9,
           "similarity_score": 1.0}


def _single_repo_duplicate_cluster() -> dict:
    # Two units, both in argus-cull, listed twice in repos: one repo, not two.
    units = [CodeUnit(id=f"argus-cull:dup{i}", repo="argus-cull", file_path=f"/m/argus-cull/dup{i}.py",
                      symbol="dup", kind="function", language="python", start_line=1, end_line=3)
             for i in range(2)]
    return {"symbol": "dup", "domain": "shared-logic", "repos": ["argus-cull", "argus-cull"], "units": units,
            "signals": SIGNALS}


def test_a_cluster_listing_one_repo_twice_is_not_cross_repo() -> None:
    assert propose_extraction_candidates([_single_repo_duplicate_cluster()], None, [], {}) == []
