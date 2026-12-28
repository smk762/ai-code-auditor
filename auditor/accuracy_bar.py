"""When a model's resolve rate counts as proven for a severity tier, and which of two models is the more accurate.

One place for :mod:`auditor.rankings`, :mod:`auditor.eval_bot` and the standalone rankings in
:mod:`auditor.governance_surfaces`. Two questions, never one answer for both:

* **Proven** (:func:`proven`): the *bottom* of the 95% interval clears the tier's floor. Only a proven model is ranked
  first, recommended as primary, or given another model's share.
* **Not ruled out** (:func:`could_meet`): the *top* of the interval reaches the floor. Enough for a standby slot, whose
  job is to collect the sample that proves or refuses the model. Before 2026-12-28 this was read as proven: 15 of 32
  (47%) passed a 50% floor.

The floors are the owner's policy, not fitted to the models: LOW is higher because the packs are easier and most models
resolve them.
"""
from __future__ import annotations

ACCURACY_FLOORS: dict[str, float] = {"LOW": 0.60, "MEDIUM": 0.50, "HIGH": 0.50}
DEFAULT_ACCURACY_FLOOR = 0.60  # a row pooled across tiers is held to the strictest
# How far below another model's resolve rate a model may be and still take its share.
ACCURACY_DROP_TOLERANCE = 0.05


def floor_for(severity: str | None) -> float:
    return ACCURACY_FLOORS.get(str(severity or "").upper(), DEFAULT_ACCURACY_FLOOR)


def proven(ci_low: float, severity: str | None) -> bool:
    return ci_low >= floor_for(severity)


def could_meet(n_resolved: int, ci_high: float, severity: str | None) -> bool:
    return n_resolved > 0 and ci_high >= floor_for(severity)


def not_less_accurate(rate: float, than_rate: float) -> bool:
    return rate >= than_rate - ACCURACY_DROP_TOLERANCE
