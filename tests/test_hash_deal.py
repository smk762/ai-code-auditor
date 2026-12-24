"""``hash_int`` is injective in (salt, key). A key with no ':' still hashes as sha256("<salt>:<key>").

``band`` rejects a share list that would overlap or match nothing.
"""
from __future__ import annotations

import hashlib

import pytest

from auditor import comparisons, hash_deal
from auditor.hash_deal import hash_int


def _old(salt: str, key: str) -> int:
    return int(hashlib.sha256(f"{salt}:{key}".encode()).hexdigest(), 16)


def test_a_colon_in_the_key_does_not_share_another_salts_hash() -> None:
    """salt "s:a" / key "b" and salt "s" / key "a:b" used to both hash the bytes of "s:a:b"."""
    assert hash_int("s:a", "b") != hash_int("s", "a:b")
    # the redeal and the sample draw pass a derived salt; a key that embeds that suffix must not land on it
    assert hash_int("finders-2026-12", "may-see:abc") != hash_int("finders-2026-12:may-see", "abc")
    assert hash_int("outside-1", "draw:pack-r-1") != hash_int("outside-1:draw", "pack-r-1")
    # a key with no colon, derived salts included, is still the deal already running
    for salt, key in (
        ("s:a", "b"),
        ("finders-2026-12", "unit-0"),
        ("finders-2026-12:may-see", "abc"),
        ("finders-2026-12:delegate", "abc"),
        ("outside-1:draw", "pack-r-1"),
        ("", ""),
        ("salt", ""),
        ("", "key"),
    ):
        assert hash_int(salt, key) == _old(salt, key), (salt, key)
    pairs = [
        ("s:a", "b"),
        ("s", "a:b"),
        ("s", "a:b:c"),
        ("s:a:b", "c"),
        ("", ":"),
        (":", ""),
        (":", ":"),
        ("s", "may-see:abc"),
        ("finders-2026-12:may-see", "abc"),
        ("outside-1", "draw:pack-r-1"),
        ("outside-1:draw", "pack-r-1"),
    ]
    assert len({hash_int(s, k) for s, k in pairs}) == len(pairs)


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
