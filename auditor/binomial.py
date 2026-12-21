"""Exact (Clopper-Pearson) bounds on a rate measured as k events in n trials (#271), stdlib only.

A gate's point rate says little on a small sample: 0 failures in 6 runs bounds the true failure rate only
below about 40%. Each bound here is one-sided at ``conf``, so 0 of n gives an upper bound of
``1 - (1 - conf) ** (1 / n)``, the rule of three's ~3/n at 95%. The pair is therefore a two-sided interval
at ``2 * conf - 1`` (90% for the default), whose upper end is the 95% one-sided bound a zero-tolerance gate
would be judged on.
"""
from __future__ import annotations

import math

CONF = 0.95


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (modified Lentz)."""
    tiny, eps = 1e-300, 1e-15
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 5000):
        m2 = 2 * m
        for aa in (m * (b - m) * x / ((qam + m2) * (a + m2)),
                   -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))):
            d = 1.0 + aa * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + aa / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < eps:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """The regularized incomplete beta function I_x(a, b): the Beta(a, b) CDF at x."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def _beta_ppf(q: float, a: float, b: float) -> float:
    """The x where the Beta(a, b) CDF reaches q, by bisection (the CDF is monotone)."""
    lo, hi = 0.0, 1.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if betainc(a, b, mid) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def interval(k: int, n: int, conf: float = CONF) -> tuple[float, float]:
    """(lower, upper) bounds on the true rate behind k of n, each one-sided at conf."""
    if n <= 0 or not 0 <= k <= n:
        raise ValueError(f"need 0 <= k <= n and n > 0, got k={k} n={n}")
    lo = 0.0 if k == 0 else _beta_ppf(1.0 - conf, k, n - k + 1)
    hi = 1.0 if k == n else _beta_ppf(conf, k + 1, n - k)
    return lo, hi


def n_to_bound(bad: int, limit: float = 0.05, conf: float = CONF, cap: int = 10_000_000) -> int | None:
    """The smallest n whose upper bound on the bad rate falls under limit, if every trial from here on is good
    and bad stay at bad. None past cap."""
    def under(n: int) -> bool:
        return interval(bad, n, conf)[1] < limit

    lo, hi = bad, max(bad + 1, 1)  # under(lo) is False, or lo is below every useful n
    while not under(hi):
        if hi >= cap:
            return None
        lo, hi = hi, min(hi * 2, cap)  # the last probe is cap itself, so an answer in (cap/2, cap] is found
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if mid > bad and under(mid):
            hi = mid
        else:
            lo = mid
    return hi
