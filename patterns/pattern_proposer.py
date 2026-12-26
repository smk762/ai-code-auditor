from __future__ import annotations

from collections import Counter
import hashlib

from auditor import limits
from auditor.contracts import PatternProposal
from patterns.extraction_candidate_scorer import compute_extraction_score, priority_band
from patterns.extraction_migration_planner import build_public_api, phased_migration_plan, propose_library_name


def propose_patterns(scores: dict[str, int], top_n: int = 10) -> list[PatternProposal]:
    if not isinstance(top_n, int) or isinstance(top_n, bool) or top_n < 0:
        raise ValueError(f"top_n must be a non-negative integer, got {top_n!r}")
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:top_n]
    proposals: list[PatternProposal] = []
    for pattern_name, score in ranked:
        proposals.append(
            PatternProposal(
                domain="Imports/Dependencies",
                candidates=[pattern_name],
                prevalence_by_repo={"repos_using_pattern": score},
                risk_assessment="Low risk if standardized; evaluate edge repos before enforcement.",
                recommendation=f"Standardize usage pattern: {pattern_name}",
            )
        )
    return proposals


def propose_extraction_candidates(
    duplicate_clusters: list[dict],
    audit_findings: list[dict],
    git_metrics: dict,
) -> list[dict]:
    """
    Returns ranked extraction candidates with score, rationale,
    and phased migration plan.
    """
    findings_by_path = _findings_counter(audit_findings)
    ast_min = limits.number("dedupe.ast_min")
    embed_min = limits.number("dedupe.embed_min")
    sig_min = limits.number("dedupe.sig_min")
    candidates: list[dict] = []
    for cluster in duplicate_clusters:
        units = cluster.get("units", [])
        # Distinct repos, sorted deterministically: a repo listed twice is still one repo.
        repos = sorted(set(cluster.get("repos", [])))
        if len(repos) < 2:
            continue

        symbol = str(cluster.get("symbol", "logic"))
        domain = str(cluster.get("domain", "shared-logic"))
        package_name = propose_library_name(domain)
        metrics = git_metrics.get(cluster.get("cluster_id"), {})
        signals = cluster.get("signals", {})

        ast_similarity_score = float(signals.get("ast_similarity_score", 0.0))
        embedding_similarity_score = float(signals.get("embedding_similarity_score", 0.0))
        signature_compatibility_score = float(signals.get("signature_compatibility_score", 0.0))
        if ast_similarity_score < ast_min or embedding_similarity_score < embed_min or signature_compatibility_score < sig_min:
            continue

        similarity_score = float(signals.get("similarity_score", 0.0))
        spread_score = min(1.0, len(repos) / 6.0)
        churn_score = min(1.0, float(metrics.get("churn_90d", 0)) / 20.0)
        quality_pressure_score = min(1.0, _quality_pressure_for_units(units, findings_by_path) / 8.0)
        dependency_impact_score = min(1.0, len(repos) / 5.0)
        extraction_risk_score = _risk_score(units)

        breakdown = {
            "similarity_score": similarity_score,
            "spread_score": spread_score,
            "churn_score": churn_score,
            "quality_pressure_score": quality_pressure_score,
            "dependency_impact_score": dependency_impact_score,
            "extraction_risk_score": extraction_risk_score,
            "ast_similarity_score": ast_similarity_score,
            "embedding_similarity_score": embedding_similarity_score,
            "signature_compatibility_score": signature_compatibility_score,
        }
        score = compute_extraction_score(breakdown)
        priority = priority_band(score)
        if priority == "drop":
            continue

        symbols = sorted({u.symbol for u in units})[:6]
        source_units = [
            {"repo": u.repo, "path": u.file_path, "symbols": [u.symbol]}
            for u in units[:10]
        ]
        migration_plan = phased_migration_plan(package_name, repos)
        rationale = [
            f"Similar {symbol} logic appears across {len(repos)} repos.",
            f"Cluster churn in 90d: {metrics.get('churn_90d', 0)} changes.",
            f"Quality pressure signals across cluster files: {int(_quality_pressure_for_units(units, findings_by_path))}.",
        ]
        risks = _risk_notes(units)
        candidates.append(
            {
                "id": _candidate_id(domain, cluster, units),
                "title": f"Extract {symbol} ({len(repos)} repos)",  # where it goes is the approver's call
                "domain": domain,
                "priority": priority,
                "extraction_score": score,
                "repos_involved": repos,
                "source_units": source_units,
                "units_total": len(units),  # source_units lists the first ten only
                "proposed_library": {
                    "name": package_name,
                    "package_type": "python",
                    "owner_repo": repos[0],
                    "public_api": build_public_api(symbols),
                },
                "score_breakdown": breakdown,
                "rationale": rationale,
                "migration_plan": migration_plan,
                "risks": risks,
                "expected_impact": {
                    "duplicated_loc_reduction": len(units) * 25,
                    "repos_adopting": len(repos),
                    "estimated_bug_reduction": "medium" if quality_pressure_score > 0.3 else "low",
                },
            }
        )

    return sorted(candidates, key=lambda item: item["extraction_score"], reverse=True)


def _candidate_id(domain: str, cluster: dict, units: list) -> str:
    """An id from the cluster's content, never its position: a cluster added, dropped or reordered
    on another night must not hand its id (and a decision keyed on it) to a different cluster."""
    key = str(cluster.get("cluster_id") or "") or "\n".join(
        sorted(f"{u.repo}:{u.file_path}:{u.symbol}" for u in units))
    return f"ext-{domain[:4]}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:10]}"


def _findings_counter(audit_findings: list[dict]) -> Counter:
    counter: Counter = Counter()
    for finding in audit_findings:
        path = str(finding.get("file_path", ""))
        if path:
            counter[path] += 1
    return counter


def _quality_pressure_for_units(units: list, findings_by_path: Counter) -> float:
    score = 0.0
    for unit in units:
        score += findings_by_path.get(unit.file_path, 0)
    return score


def _risk_score(units: list) -> float:
    text = " ".join((u.raw_text or "").lower()[:500] for u in units[:10])
    score = 0.15
    indicators = ["os.environ", "request", "global ", "open(", "subprocess", "socket"]
    for indicator in indicators:
        if indicator in text:
            score += 0.12
    return min(1.0, score)


def _risk_notes(units: list) -> list[str]:
    notes: list[str] = []
    text = " ".join((u.raw_text or "").lower()[:600] for u in units[:10])
    if "os.environ" in text:
        notes.append("Repo-specific configuration assumptions detected.")
    if "open(" in text or "subprocess" in text:
        notes.append("Potential IO or side-effect heavy code in candidate.")
    if "request" in text:
        notes.append("Framework/runtime coupling detected in request handling.")
    if not notes:
        notes.append("No major extraction blockers detected; validate integration tests before rollout.")
    return notes


