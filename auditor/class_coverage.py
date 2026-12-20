"""A class pack's coverage (#771): which repos with open findings in its class have a proven guard or an exemption,
and whether the class pack is done. Imports nothing from ``auditor``, so the pack writer (``agent_pack``) can ask it
without an import cycle; ``class_packs`` builds on it."""
from __future__ import annotations

from typing import Any


def _bad_guard_record(rec: Any) -> str:
    """Why a stored guard record can't be proven or close anything, or "" when it is usable."""
    if not isinstance(rec, dict):
        return "the guard record is not a mapping"
    missing = [k for k in ("commit", "proof_test") if not isinstance(rec.get(k), str) or not rec[k].strip()]
    if missing:
        return f"the guard record has no {' or '.join(missing)}"
    if not isinstance(rec.get("proof") or {}, dict):
        return "the guard record's proof is not a mapping"
    return ""


def coverage(gov: dict[str, Any], affected: dict[str, int]) -> dict[str, Any]:
    """Which repos with open findings in the class (*affected*: repo -> open findings) are covered, and whether the
    class pack is done. A repo is covered by a proven guard (and, once the class has a shared reference helper, the
    guard record's ``helper_import`` true) or by a recorded exemption. A child with no repo (unreadable) is never
    covered. Done: nothing remains, and at least one guard is proven or one exemption with a reason recorded."""
    guards = {r: g for r, g in (gov.get("class_guard") or {}).items() if isinstance(g, dict)}
    exempt = {r: e for r, e in (gov.get("class_exemptions") or {}).items() if isinstance(e, dict)}
    need_helper = gov.get("guard_type") == "helper" and bool(gov.get("reference_helper"))
    repos: dict[str, dict[str, Any]] = {}
    for r in sorted(set(affected) | set(guards) | set(exempt)):
        g = guards.get(r) or {}
        proof = str((g.get("proof") or {}).get("status") or "") if not _bad_guard_record(g) else ""
        helper_import = g.get("helper_import")  # None: unknown, or no reference helper yet
        guarded = proof == "proven" and (not need_helper or helper_import is True)
        why = str((exempt.get(r) or {}).get("reason") or "")
        repos[r] = {"open": int(affected.get(r, 0)), "guard": proof or ("recorded" if g else "none"),
                    "helper_import": helper_import, "exempt": why, "covered": bool(r) and (guarded or bool(why))}
    covered = [r for r in sorted(affected) if repos[r]["covered"]]
    remaining = [r for r in sorted(affected) if not repos[r]["covered"]]
    # Same predicate coverage uses: a reason-less (or unreadable) exemption covers nothing, so it is not progress.
    anything = any(v["guard"] == "proven" for v in repos.values()) or any(
        bool(r) and bool(v["exempt"]) for r, v in repos.items())
    return {"affected": sorted(affected), "covered": covered, "remaining": remaining,
            "n_covered": len(covered), "n_total": len(affected), "repos": repos,
            "reference_helper": gov.get("reference_helper") or None, "done": not remaining and anything}


def coverage_line(cov: dict[str, Any]) -> str:
    """One line for a status note: ``2 of 3 repos covered; remaining: r2, r3``."""
    rest = ", ".join(r or "(unreadable child)" for r in cov.get("remaining") or [])
    return (f"{cov.get('n_covered', 0)} of {cov.get('n_total', 0)} repos with open findings covered"
            + (f"; remaining: {rest[:400]}" if rest else ""))


def coverage_brief(cov: dict[str, Any]) -> list[str]:
    """The brief's coverage section: per repo, its open findings, guard, exemption and helper import."""
    lines = [f"{coverage_line(cov)}. Done when every repo with open findings has a proven guard (record it with "
             "`/guard` after it merges) or a recorded exemption; a validate_patch pass is progress, not done."]
    for r, v in sorted((cov.get("repos") or {}).items()):
        state = "covered" if v.get("covered") else "not covered"
        extra = f"; exempt: {v['exempt']}" if v.get("exempt") else ""
        if cov.get("reference_helper"):
            extra += f"; imports {cov['reference_helper']}: {v.get('helper_import')}"
        lines.append(f"- {r or '(unreadable child)'}: {v.get('open', 0)} open, guard {v.get('guard')}, {state}{extra}")
    return lines


def _stored_affected(gov: dict[str, Any]) -> dict[str, int]:
    """The open findings per repo the last coverage saw, to refresh it between nightly runs."""
    cov = gov.get("class_coverage") or {}
    repos = cov.get("repos") or {}
    return {r: int((repos.get(r) or {}).get("open") or 0) for r in cov.get("affected") or []}


def refresh_coverage(pack: Any) -> dict[str, Any]:
    """Recompute *pack*'s stored coverage after a guard, proof or exemption changed (same open findings)."""
    cov = coverage(pack.governance, _stored_affected(pack.governance))
    pack.governance["class_coverage"] = cov
    return cov


def validated_progress(pack: Any, note: str) -> tuple[str, str]:
    """A validate_patch pass on a class pack (#771): the status and note it gets instead of ``resolved``. One
    repo's patch is progress; the pack resolves only through coverage (the nightly :func:`run`)."""
    cov = refresh_coverage(pack)
    return "in_progress", (f"{note}; a class pack resolves only when every repo with open findings in its class has "
                           f"a proven guard or an exemption ({coverage_line(cov)}): record the guard with /guard "
                           "once it merges")
