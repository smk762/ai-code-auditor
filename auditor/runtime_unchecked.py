"""Packs resolved on a waiver because the behaviour needs the running system (#252).

``validate_patch`` judges a fix in a clean ``dev`` export with no live services (``proc.child_env``), so a
fix whose behaviour only shows against a live service, a GPU, hardware, a database or the network gets no
evidence there; the agent waives it. Such a resolution rests on a simpler world than the one the code
runs in. This module lists them as *runtime-unchecked*, kept apart from ``repro`` and ``tests``
resolutions, so the gap is a number. #254 will run their live tests against the dev deployments.

A pack is listed when it is resolved on a waiver, ``outcome_causes`` gives the waiver the cause
``not_testable`` or ``environment``, and the waiver says what running system it needs (``RUNTIME_RE``).
The other waivers with those causes are counted, not listed: a docstring-only change has nothing to
test anywhere, a missing DOM harness or a validator that lacks a dependency is a gap in the harness,
which a hermetic test can close, not one a running system closes.

This is a report, like ``outcome_causes``. Nothing here changes a pack's status, the headline or a gate,
and nothing that resolves, closes or measures packs reads it (``test_runtime_unchecked``).
"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from auditor import outcome_causes

RUNTIME_CAUSES = frozenset({"not_testable", "environment"})
LIST_CAP = 50
WAIVER_EXCERPT = 240

# What the waiver says the behaviour needs. A browser, DOM or React harness is left out on purpose: jsdom
# or a component test closes that gap without a deployment.
RUNTIME_RE = re.compile(
    r"live (?:service|server|library|instance|node|cluster|api|deployment|stack|system|backend)"
    r"|only against a live|against (?:a |the )?(?:running|deployed|real|live) "
    r"|needs? (?:a |the )?(?:gpu|hardware|real |live |running |postgres|database|network|redis|ollama|broker)"
    r"|\bgpu\b|\bhardware\b|\bon[- ]device\b|real (?:device|server|database|network|node)"
    r"|(?:run|checked|verified|tested) by hand|by hand against"
    r"|\bconcurren(?:cy|t)\b|race condition|\bnetwork(?:ed)? (?:access|call|i/o)",
    re.IGNORECASE,
)


def needs_running_system(waiver: str) -> str:
    """The phrase saying what running system the waiver needs, or ``""``."""
    m = RUNTIME_RE.search(waiver or "")
    return m.group(0).strip().lower() if m else ""


def report(packs: list[Any]) -> dict[str, Any]:
    """*packs* are ``trust_metrics.PackView``s. Newest resolutions first in ``items``, capped at ``LIST_CAP``."""
    items: list[dict[str, Any]] = []
    other: Counter[str] = Counter()
    for p in packs:
        if outcome_causes.outcome(p.status, p.evidence) != "waived":
            continue
        cause, rule = outcome_causes.classify(p.status, p.evidence, outcome_causes._last_note(p.history, p.status))
        if cause not in RUNTIME_CAUSES:
            continue
        waiver = str((p.evidence or {}).get("waiver") or "")
        need = needs_running_system(waiver)
        if not need:
            other[rule or cause] += 1
            continue
        at = p.last_resolved_at()
        items.append({"pack_id": p.id, "repo": p.repo, "title": p.title, "cause": cause, "rule": rule,
                      "needs": need, "waiver": waiver[:WAIVER_EXCERPT],
                      "resolved_at": at.isoformat() if at else None})
    items.sort(key=lambda it: it["resolved_at"] or "", reverse=True)
    return {
        "total": len(items),
        "by_repo": dict(sorted(Counter(it["repo"] for it in items).items())),
        "by_rule": dict(Counter(it["rule"] or it["cause"] for it in items).most_common()),
        "by_need": dict(Counter(it["needs"] for it in items).most_common()),
        # waived as not_testable/environment, but for a harness gap or nothing to test: counted, not listed
        "not_runtime": dict(other.most_common()),
        "items": items[:LIST_CAP],
        "list_cap": LIST_CAP,
    }
