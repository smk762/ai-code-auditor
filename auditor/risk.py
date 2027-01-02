"""Risk tiers and security packs: one definition for the pack loop's model routing and for trust ranks (#546).

A pack's **tier** comes from its severity: ``LOW`` (LOW, INFO), ``MEDIUM`` and ``HIGH`` (HIGH, CRITICAL). The pack
loop routes HIGH to Opus, MEDIUM to Sonnet and LOW to the Haiku/Sonnet trial (``pack_loop.route``); trust ranks are
earned per agent and tier (``auditor/autonomy.py``). A severity that names no tier counts as HIGH: the pack loop
sends it to the most capable model, and ranks hold it to the hardest bar. A PR resolving packs of several tiers
counts in its highest (:func:`highest`).

A **security pack** is one of :data:`SECURITY_CLASSES`, or one whose title says :data:`SECURITY_TITLE`. The pack
loop gives it Opus whatever its severity; autonomy treats it as sensitive, so a person merges it at every rank.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal, TypeGuard, get_args

Tier = Literal["LOW", "MEDIUM", "HIGH"]
TIERS: tuple[Tier, ...] = get_args(Tier)  # lowest first
SEVERITIES: dict[Tier, tuple[str, ...]] = {"LOW": ("LOW", "INFO"), "MEDIUM": ("MEDIUM",), "HIGH": ("CRITICAL", "HIGH")}
UNKNOWN_SEVERITY_TIER: Tier = "HIGH"

SECURITY_CLASSES = frozenset({"injection", "fail_open", "secret_exposure", "path_traversal", "ssrf", "info_leak"})
SECURITY_TITLE = re.compile(r"\b(auth\w*|login|password|credential\w*|secrets?|tokens?|permissions?|privilege\w*|"
                            r"role checks?|csrf|xss|injection|traversal|ssrf|signatures?|replay|sandbox\w*)\b",
                            re.IGNORECASE)

BugSecuritySubclass = Literal[
    "concurrency_async",
    "boundary_validation",
    "resource_lifecycle",
    "test_repair",
    "general",
]
BUG_SECURITY_SUBCLASSES: tuple[BugSecuritySubclass, ...] = get_args(BugSecuritySubclass)
SPECIALIZED_BUG_SECURITY_SUBCLASSES: tuple[BugSecuritySubclass, ...] = tuple(
    s for s in BUG_SECURITY_SUBCLASSES if s != "general"
)

_CONCURRENCY_ASYNC_CLASSES = frozenset({"race_condition", "blocking_io_async", "stale_state"})
_BOUNDARY_VALIDATION_CLASSES = frozenset({
    "missing_validation",
    "undecodable_input",
    "path_traversal",
    "ssrf",
    "injection",
    "fail_open",
    "untrusted_instructions",
})
_RESOURCE_LIFECYCLE_CLASSES = frozenset({"resource_leak", "unbounded_resource", "missing_timeout"})
_TEST_REPAIR_CLASSES = frozenset({"test_quality"})


def classify_bug_security_subclass(finding_class: str) -> BugSecuritySubclass:
    """Deterministic ``bug_security`` sub-class family from a pack's ``finding_class`` id."""
    fc = str(finding_class or "").strip().lower().replace("-", "_")
    if fc in _CONCURRENCY_ASYNC_CLASSES:
        return "concurrency_async"
    if fc in _BOUNDARY_VALIDATION_CLASSES:
        return "boundary_validation"
    if fc in _RESOURCE_LIFECYCLE_CLASSES:
        return "resource_lifecycle"
    if fc in _TEST_REPAIR_CLASSES:
        return "test_repair"
    return "general"


def is_tier(v: object) -> TypeGuard[Tier]:
    return v in TIERS


def tier_of(severity: str) -> Tier:
    """The tier of a pack *severity*; one no tier names (blank, a typo) is :data:`UNKNOWN_SEVERITY_TIER`."""
    s = str(severity or "").strip().upper()
    return next((t for t, sevs in SEVERITIES.items() if s in sevs), UNKNOWN_SEVERITY_TIER)


def highest(tiers: Iterable[Tier]) -> Tier | None:
    """The highest of *tiers*, or None for none."""
    got = list(tiers)
    return max(got, key=TIERS.index) if got else None


def security_title(title: str) -> str:
    """The security word in *title*, or ""."""
    m = SECURITY_TITLE.search(title or "")
    return m.group(0) if m else ""
