"""Tests for deterministic owner_repo and repo ordering in extraction candidates."""
from __future__ import annotations

from auditor.contracts import CodeUnit
from patterns.pattern_proposer import propose_extraction_candidates

SIGNALS = {
    "ast_similarity_score": 0.9,
    "embedding_similarity_score": 0.9,
    "signature_compatibility_score": 0.9,
    "similarity_score": 1.0,
}


def test_owner_repo_is_deterministic_regardless_of_input_ordering() -> None:
    units_1 = [
        CodeUnit(id="repo-z:foo", repo="repo-z", file_path="/m/repo-z/foo.py", symbol="foo", kind="function", language="python", start_line=1, end_line=3),
        CodeUnit(id="repo-a:foo", repo="repo-a", file_path="/m/repo-a/foo.py", symbol="foo", kind="function", language="python", start_line=1, end_line=3),
    ]
    units_2 = [
        CodeUnit(id="repo-a:foo", repo="repo-a", file_path="/m/repo-a/foo.py", symbol="foo", kind="function", language="python", start_line=1, end_line=3),
        CodeUnit(id="repo-z:foo", repo="repo-z", file_path="/m/repo-z/foo.py", symbol="foo", kind="function", language="python", start_line=1, end_line=3),
    ]

    cluster_1 = {
        "symbol": "foo",
        "domain": "shared-logic",
        "repos": ["repo-z", "repo-a"],
        "units": units_1,
        "signals": SIGNALS,
    }
    cluster_2 = {
        "symbol": "foo",
        "domain": "shared-logic",
        "repos": ["repo-a", "repo-z"],
        "units": units_2,
        "signals": SIGNALS,
    }

    res_1 = propose_extraction_candidates([cluster_1], [], {})
    res_2 = propose_extraction_candidates([cluster_2], [], {})

    assert len(res_1) == 1
    assert len(res_2) == 1

    assert res_1[0]["proposed_library"]["owner_repo"] == "repo-a"
    assert res_2[0]["proposed_library"]["owner_repo"] == "repo-a"
    assert res_1[0]["repos_involved"] == ["repo-a", "repo-z"]
    assert res_2[0]["repos_involved"] == ["repo-a", "repo-z"]
    assert res_1[0]["id"] == res_2[0]["id"]


def test_a_cluster_listing_one_repo_twice_is_not_cross_repo() -> None:
    units = [
        CodeUnit(id="repo-a:foo", repo="repo-a", file_path="/m/repo-a/foo.py", symbol="foo", kind="function", language="python", start_line=1, end_line=3),
    ]
    cluster = {
        "symbol": "foo",
        "domain": "shared-logic",
        "repos": ["repo-a", "repo-a"],
        "units": units,
        "signals": SIGNALS,
    }
    res = propose_extraction_candidates([cluster], [], {})
    assert len(res) == 0
