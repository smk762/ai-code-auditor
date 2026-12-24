"""``auditor.hash_deal.band`` rejects a share list that would overlap or match nothing."""
from __future__ import annotations

import pytest

from auditor import comparisons, hash_deal


def test_a_negative_or_non_finite_share_is_rejected_before_bands_are_laid() -> None:
    # [0.5, -0.2, 0.7] used to lay band 2 over band 0; the overlap went to whichever band came first.
    with pytest.raises(ValueError, match="finite and non-negative"):
        hash_deal.band([0.5, -0.2, 0.7], 0.4)
    # A later bad share must fail even when *p* already sits in an earlier band.
    with pytest.raises(ValueError, match="finite and non-negative"):
        hash_deal.band([10.0, -1.0], 3.0)
    for shares in ([float("nan")], [float("inf")], [float("-inf")], [50.0, float("nan")]):
        with pytest.raises(ValueError, match="finite and non-negative"):
            hash_deal.band(shares, 0.0)


def test_a_misconfigured_comparison_deal_fails_instead_of_skewing_the_split() -> None:
    """Arm shares reach ``band`` from ``comparisons.deal`` with no second check."""
    negative = comparisons.Comparison(
        "bad", "LOW", "salt",
        (comparisons.Arm("a", "m-a", 50.0), comparisons.Arm("b", "m-b", -20.0)))
    missing = comparisons.Comparison(
        "bad", "LOW", "salt",
        (comparisons.Arm("a", "m-a", float("nan")), comparisons.Arm("b", "m-b", 50.0)))
    with pytest.raises(ValueError, match="finite and non-negative"):
        comparisons.deal(negative, "pack-1")
    with pytest.raises(ValueError, match="finite and non-negative"):
        comparisons.deal(missing, "pack-1")


def test_valid_percentage_shares_still_deal() -> None:
    # Shares are percentages of 0-100, not fractions of 1: a total above 1 is a normal deal.
    assert hash_deal.band([10, 20], 9.99) == 0
    assert hash_deal.band([10, 20], 10.0) == 1
    assert hash_deal.band([10, 20], 30.0) is None
    assert hash_deal.band([0.0, 10.0], 0.0) == 1  # a zero share is an empty band, not an error
    assert hash_deal.band([], 1.0) is None
