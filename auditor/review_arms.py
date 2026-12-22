"""The models that review code units, and how each one's requests are sent (#1636).

A :class:`Reviewer` is one model at one effort. The batch review may accept several (:func:`accepted`): a unit any of
them has a fresh review of is not sent again, and :func:`find` reads that review back whichever of them wrote it.

Every reviewer gets the same prompt text (``LLMClient.build_prompt_blocks``), screened for credentials, and its reply
goes through the same parser. Claude models go out as Message Batches, outside ones as ``auditor/outside_models.py``
sends them (``GeminiBatches``, ``xai_review``).
"""
from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass

from auditor import limits, model_scope
from auditor.contracts import CodeUnit
from auditor.job_models import Plan
from auditor.llm_cache import ReviewCache, legacy_review_key, normalise_code, review_key
from auditor.model_registry import REGISTRY
from auditor.providers import provider_of
from auditor.spend_ledger import get_ledger


@dataclass(frozen=True)
class Reviewer:
    model: str
    effort: str

    @property
    def provider(self) -> str:
        return provider_of(self.model)

    @property
    def outside(self) -> bool:
        return model_scope.provider_class(self.model) == model_scope.OUTSIDE

    def key(self, unit: CodeUnit, instructions: str, code: str | None = None) -> str:
        return review_key(provider=self.provider, model=self.model, effort=self.effort, instructions=instructions,
                          unit=unit, code=code)


def accepted(plan: Plan) -> tuple[Reviewer, ...]:
    """The reviewers whose fresh reviews count for the job: the ones it runs, the ones ``keep_reviews_by`` names, and
    a mix that a pinned model switched off. Without the last two, leaving a mix would pay for its reviews again."""
    entry = REGISTRY.jobs[plan.job]
    models = (*plan.models, *entry.keep_reviews_by, *(entry.mix.models if entry.mix else ()))
    return tuple(Reviewer(m, plan.effort) for m in dict.fromkeys(models))


@dataclass(frozen=True)
class Found:
    reviewer: Reviewer
    key: str
    response: str


def find(cache: ReviewCache, unit: CodeUnit, reviewers: Sequence[Reviewer], instructions: str) -> Found | None:
    """The newest fresh review of *unit* by any of *reviewers*, or None."""
    code = normalise_code(unit.raw_text, unit.language)
    best: tuple[float, Found] | None = None
    for r in reviewers:
        key = r.key(unit, instructions, code)
        legacy = () if r.outside else (legacy_review_key(provider=r.provider, model=r.model, effort=r.effort,
                                                         instructions=instructions, unit=unit),)
        hit = cache.entry(key, *legacy)
        if hit is not None and (best is None or hit[2] > best[0]):
            best = hit[2], Found(r, key, hit[0])
    return best[1] if best else None


# ── what an outside provider may spend a night ───────────────────────────────

NIGHT_S = 12 * 3600


def night_left(provider: str, lane: str, *, earlier: Sequence[str] = ()) -> float:
    """USD *provider*'s reviewers may still spend tonight: ``spend.finder_night_usd`` less what the lane spent with it
    in the last 12 hours and what it holds, *earlier* aside: the holds of an earlier night's batches, which were that
    night's spend. Its monthly cap and the lane's bind too, and count those (``SpendLedger.remaining``)."""
    cap = limits.usd(f"spend.finder_night_usd.{provider}")
    if cap is None:
        return 0.0
    ledger = get_ledger()
    spent = sum(r[7] for r in ledger.rows_since(time.time() - NIGHT_S) if r[1] == lane and provider_of(r[2]) == provider)
    return cap - spent - ledger.reserved(lane, provider=provider, exclude_keys=earlier)
