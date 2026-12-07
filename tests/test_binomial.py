"""``auditor.binomial``: exact bounds and the sample size that brings a bound under a limit."""
from __future__ import annotations

from auditor import binomial


def test_an_answer_between_half_cap_and_cap_is_found() -> None:
    # pack-ai-code-auditor-33577fa7bc: the doubling search gave up as soon as it overshot cap, so an answer in
    # (cap/2, cap] came back None. n_to_bound(0) is 59; the probes go 32 then 64 > 60.
    assert binomial.n_to_bound(0) == 59
    assert binomial.n_to_bound(0, cap=60) == 59
    assert binomial.n_to_bound(0, cap=59) == 59
    assert binomial.n_to_bound(0, cap=58) is None
