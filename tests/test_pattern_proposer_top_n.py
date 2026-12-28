import pytest

from patterns.pattern_proposer import propose_patterns


def test_negative_top_n_is_rejected():
    scores = {"a": 3, "b": 2, "c": 1}
    with pytest.raises(ValueError):
        propose_patterns(scores, top_n=-1)
