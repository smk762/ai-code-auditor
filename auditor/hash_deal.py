"""The one hash deal: ``sha256("<salt>:<id>")`` places an id in 0-100, and an arm's share is a band of that range.

Pack comparisons (``auditor/comparisons.py``) and model mixes (``auditor/job_models.py``) both deal from here. The
salt and the id alone decide a deal, so it is the same on every retry, night and host, and anyone with the id can
check it. Changing anything in this file moves work between arms in the middle of a comparison.
"""
from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence

BAND_POINTS = 10000  # a point is sha256 mod this, / 100, in percent


def hash_int(salt: str, key: str) -> int:
    return int(hashlib.sha256(f"{salt}:{key}".encode()).hexdigest(), 16)


def point(salt: str, key: str) -> float:
    """*key*'s point in 0-100 (100 excluded)."""
    return hash_int(salt, key) % BAND_POINTS / 100


def band(shares: Sequence[float], p: float) -> int | None:
    """The index of the band *p* falls in, the bands laid end to end in the order given; None past the last.

    Each share must be finite and non-negative. A negative share would move the edge backwards and overlap an
    earlier band; NaN or infinity would match nothing. Shares are percentages of the 0-100 point range.
    """
    widths: list[float] = []
    for share in shares:
        width = float(share)
        if not math.isfinite(width) or width < 0:
            raise ValueError(f"share must be finite and non-negative, got {share!r}")
        widths.append(width)
    edge = 0.0
    for i, share in enumerate(widths):
        lo, edge = edge, edge + share
        if lo <= p < edge:
            return i
    return None
