"""The one hash deal: ``sha256("<salt>:<id>")`` places an id in 0-100, and an arm's share is a band of that range.

Pack comparisons (``auditor/comparisons.py``) and model mixes (``auditor/job_models.py``) both deal from here. The
salt and the id alone decide a deal, so it is the same on every retry, night and host, and anyone with the id can
check it. Changing anything in this file moves work between arms in the middle of a comparison. An id that contains
``:`` is hashed from a length-prefixed encoding instead, so it cannot spell another salt's deal; an id with no ``:``
is unchanged.
"""
from __future__ import annotations

import base64
import hashlib
import math
from collections.abc import Sequence

BAND_POINTS = 10000  # a point is sha256 mod this, / 100, in percent


def _deal_bytes(salt: str, key: str) -> bytes:
    """Bytes hashed for ``(salt, key)``, injectively.

    A key with no ``:`` stays ``f"{salt}:{key}"``. The last colon is the split, so a salt may contain ``:`` (a
    derived salt is ``f"{salt}:may-see"`` or ``f"{salt}:draw"``) and every deal already run keeps its arm. A key
    that itself contains ``:`` would make that one string two ways (``"s:a"`` / ``"b"`` and ``"s"`` / ``"a:b"``),
    so those are length-prefixed and base64-encoded: base64 has no ``:``, so it cannot meet the old form.
    """
    if ":" not in key:
        return f"{salt}:{key}".encode()
    return base64.b64encode(f"{len(salt)}:{salt}:{key}".encode())


def hash_int(salt: str, key: str) -> int:
    return int(hashlib.sha256(_deal_bytes(salt, key)).hexdigest(), 16)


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
