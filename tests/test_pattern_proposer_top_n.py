import pytest

from patterns.pattern_proposer import propose_patterns


def test_negative_top_n_is_rejected():
    scores = {"a": 3, "b": 2, "c": 1}
    with pytest.raises(ValueError):
        propose_patterns(scores, top_n=-1)


def test_a_proposal_claims_no_risk_level_nobody_worked_out():
    """Only a count comes in, so the patterns page must not read as if someone had judged the change."""
    proposals = list(propose_patterns({"re": 30, "requests": 2}))
    assert proposals
    for proposal in proposals:
        assert proposal.risk_assessment.startswith("Not assessed")
