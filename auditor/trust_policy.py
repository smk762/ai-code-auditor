"""The trust policy as one readable document (#546 task 1): what defines agent trust, how it is earned, what it
unlocks, what overrides it, and the reliability gates. ``GET /audit/trust/policy.json``, page ``/ui/trust/policy``.

Built at request time from what the code loads, never from copied text: the autonomy config and ranks
(``auditor/autonomy.py``), the risk tiers and security classes (``auditor/risk.py``), the merge-policy paths, the active suspensions (``auditor/suspension.py``), the token
scopes and work routes (``auditor/agent_tokens.py``) with ``tokens.max_scope_by_model`` (``config/limits.yaml``),
the pack-loop model tiers (``auditor/pack_loop.py``), the merge route's conditions and the live merge grants
(``auditor/server_merge.py``, ``auditor/merge_grants.py``), the evidence kinds (``auditor/trailers.py``), the gates
(``auditor/trust_eval.py`` and the latest ``trust_eval.json``).
Every item carries its ``source``: where to change it.

What the code holds only as behaviour (what a rank permits, what a config key means) is a line here, keyed by
the code's own names, and ``tests/test_trust_policy.py`` fails when a rank, tier, N, config field, run-breaking
rule, sensitive entry, predecessor, policy path, scope, evidence kind or gate has none or is missing from the
document. This module reads; it changes nothing.
"""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# What each rank lets an agent do (autonomy.RANKS). The policy page shows these beside the rank.
RANK_PERMITS = {
    "report": "Findings only: no PR. The conductor opens nothing, and decide answers report.",
    "pr": "Opens PRs; a person reviews and merges them. Opened ready for review, a draft only for a sensitive change "
          "or work that waits on something (house rules).",
    "merge": "The server merges its PR when CI is green (POST /audit/autonomy/merge), where /audit/autonomy/decide "
             "says may_merge.",
}

# What each autonomy.Config field decides. A new field without a line here fails test_trust_policy.
CONFIG_MEANING = {
    "default": "The rank every agent starts at in every tier.",
    "floor": "The lowest rank a failure can drop a unit to. Below it only by an override or a suspension.",
    "ceiling": "The highest rank any unit can hold. A run that earns more is shown as eligible, not granted.",
    "mature_days": "Days after its merge a PR counts toward a run. A failure counts whenever it shows.",
    "earn": "Per tier: consecutive clean mature verified PRs that earn merge.",
    "recurrence_breaks": "Which packs coming back fail a PR (break the run and drop the unit one rank).",
    "unproven_breaks_run": "Whether a PR resolved without validate_patch evidence breaks the run. It never earns.",
    "sensitive_classes": "Finding classes a person signs off at every rank (never merge), besides the security classes.",
    "sensitive_paths": "Path globs (repo-relative, fnmatch, case-insensitive) whose change a person signs off at every "
                       "rank.",
    "sensitive_titles": "PR title patterns (data deletion) a person signs off at every rank.",
    "predecessors": "New agent id -> the agent it replaces: it starts one rank below the predecessor, provisionally.",
    "overrides": "Ranks pinned regardless of the record (agent, tier, repo), each with a reason.",
}

# The YAML key a Config field is read from, where it differs from the field name.
_CONFIG_KEY = {"sensitive_classes": "sensitive.classes", "sensitive_paths": "sensitive.paths",
               "sensitive_titles": "sensitive.title_patterns"}


def _jsonable(v: Any) -> Any:
    if isinstance(v, frozenset):
        return sorted(v)
    if isinstance(v, (tuple, list)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if hasattr(v, "pattern"):  # a compiled title pattern
        return v.pattern
    return v


def _autonomy_config_path() -> str:
    """The file ``autonomy.load_config`` reads, said the way it picks it."""
    from auditor import autonomy
    from auditor.profile import config_path

    return os.getenv("AI_AUDIT_AUTONOMY_CONFIG", "").strip() or str(config_path("autonomy.yaml", autonomy.CONFIG_PATH))


def _ranks(cfg: Any) -> list[dict[str, Any]]:
    from auditor import autonomy

    rank = autonomy.RANKS.index
    out = []
    for rk in autonomy.RANKS:
        marks = [m for m in ("default", "floor", "ceiling") if getattr(cfg, m) == rk]
        if rank(rk) > rank(cfg.ceiling):
            reached = (f"Not granted: above the ceiling ({cfg.ceiling}). A unit whose run earns it is shown as "
                       "eligible for it.")
        elif rank(rk) < rank(cfg.floor):
            reached = "Only by an override or a suspension: below the floor."
        elif rk == cfg.default:
            reached = "Where every agent starts in every tier; where a failure drops a unit to."
        else:
            reached = "By a run of earn[tier] clean mature verified PRs in the tier."
        out.append({"rank": rk, "order": rank(rk), "level": autonomy.LEVEL_OF_RANK[rk],
                    "permits": RANK_PERMITS.get(rk, ""), "marks": marks, "reached": reached,
                    "source": "auditor/autonomy.py: RANKS, LEVEL_OF_RANK"})
    return out


def _settings(cfg: Any, path: str) -> list[dict[str, Any]]:
    return [{"key": f.name, "value": _jsonable(getattr(cfg, f.name)), "meaning": CONFIG_MEANING.get(f.name, ""),
             "source": f"{path}: {_CONFIG_KEY.get(f.name, f.name)}"} for f in dataclasses.fields(cfg)]


def _tiers(cfg: Any, path: str) -> list[dict[str, Any]]:
    from auditor import autonomy, risk

    return [{"tier": t, "severities": list(risk.SEVERITIES[t]), "n": cfg.earn[t],
             "failure_rate_bound": autonomy.upper_bound(cfg.earn[t]),
             "meaning": f"{cfg.earn[t]} clean PRs in a row show, at 95% confidence, a failure rate below "
                        f"{autonomy.upper_bound(cfg.earn[t]) * 100:.1f}% in this tier.",
             "source": f"auditor/risk.py: SEVERITIES; {path}: earn.{t}"} for t in risk.TIERS] + [
        {"tier": risk.UNKNOWN_SEVERITY_TIER, "severities": ["any other or none"], "n": cfg.earn[risk.UNKNOWN_SEVERITY_TIER],
         "failure_rate_bound": autonomy.upper_bound(cfg.earn[risk.UNKNOWN_SEVERITY_TIER]),
         "meaning": "A pack whose severity names no tier counts in the highest. A PR counts in the highest tier "
                    "among its packs.", "source": "auditor/risk.py: UNKNOWN_SEVERITY_TIER, highest"}]


def _run_breaks(cfg: Any, path: str) -> list[dict[str, Any]]:
    from auditor import autonomy

    rows = [{"rule": "Reverted, at any date after the merge (a revert commit, a commit naming the PR as reverted, or "
                     "Revert \"<PR title>\"). Breaks the run and drops the unit one rank.",
             "applies": True, "source": "auditor/trust_metrics.py: classify_followups; auditor/autonomy.py: failure"}]
    rows += [{"rule": f"recurrence_breaks: {r}: a pack in the PR came back: {m}. Breaks the run and drops the unit "
                      "one rank.", "applies": r == cfg.recurrence_breaks, "key": r,
              "source": f"{path}: recurrence_breaks; auditor/autonomy.py: RECURRENCE_RULE_MEANING"}
             for r, m in autonomy.RECURRENCE_RULE_MEANING.items()]
    rows += [{"rule": "A pack resolved without validate_patch evidence (lint only, a waiver, or none): the PR never "
                      "earns" + (", and it breaks the run." if cfg.unproven_breaks_run else "; it doesn't break the run."),
              "applies": True, "source": f"{path}: unproven_breaks_run"},
             {"rule": "A fix-forward (a later commit naming the PR that starts with fix): reported, never counted.",
              "applies": True, "source": "auditor/trust_metrics.py: classify_followups"}]
    return rows


def _identity() -> list[dict[str, str]]:
    return [
        {"where": "GET /audit/autonomy/decide (may this PR merge)",
         "how": "The agent of the per-agent token that called validate_patch on that exact diff. Trailers and "
                "anything the caller sends are ignored.",
         "source": "auditor/merge_trust.py: derive, credited_agent"},
        {"where": "Nightly ranks (what earns and breaks a run)",
         "how": "The same rule on the merged diff: a PR counts only when its attribution is verified (#546). "
                "Unverified, before_record and pending PRs never earn; Agent: trailers are display only.",
         "source": "auditor/trust_metrics.py: attribute, credited; auditor/autonomy.py: assess"},
        {"where": "A PR no agent is credited with",
         "how": "Counted for the unknown agent, which is measured but never earns.",
         "source": "auditor/autonomy.py: UNKNOWN_AGENT"},
    ]


def _earning(cfg: Any, path: str) -> dict[str, Any]:
    earn = [
        {"rule": "Per tier, " + ", ".join(f"{t} {n}" for t, n in cfg.earn.items())
                 + " consecutive clean, mature PRs earn merge (within the ceiling).", "source": f"{path}: earn"},
        {"rule": "Only PRs whose attribution is verified: one agent's own token ran validate_patch on the merged "
                 "diff before the merge.", "source": "auditor/autonomy.py: assess; auditor/trust_metrics.py: attribute"},
        {"rule": f"Mature: merged at least {cfg.mature_days} days ago, with its repo's mirror readable for reverts.",
         "source": f"{path}: mature_days"},
        {"rule": "Clean: never reverted, no pack came back (the run-breaking rules), every pack resolved with "
                 "validate_patch evidence.", "source": "auditor/autonomy.py: assess, failure"},
        {"rule": "Unit: the agent and the PR's highest pack tier. Repo and finding class are shown, never gated on.",
         "source": "auditor/trust_metrics.py: unit_metric"},
        {"rule": f"The ceiling ({cfg.ceiling}) caps every rank; a longer run is shown as eligible.",
         "source": f"{path}: ceiling"},
    ]
    demote = [
        {"rule": "A failure (a revert or a pack coming back) at any date restarts the run after the failing PR and "
                 "drops the unit one rank.", "source": "auditor/autonomy.py: assess, _place"},
        {"rule": f"Never below the floor ({cfg.floor}).", "source": f"{path}: floor"},
    ]
    preds = [{"new": n, "replaces": o, "rule": "Starts one rank below its predecessor's rank in each tier (never below "
              "the floor), provisional until its own run earns the rank; its first failure ends that.",
              "source": f"{path}: predecessors"} for n, o in cfg.predecessors.items()]
    return {"start": {"rank": cfg.default, "source": f"{path}: default"}, "earn": earn, "demote": demote,
            "predecessors": preds,
            "predecessor_rule": {"rule": "A new agent id listed under predecessors starts one rank below its "
                                         "predecessor (never below the floor), provisional; one not listed starts "
                                         "at the default. Only a person's commit changes the list.",
                                 "source": f"{path}: predecessors"},
            "cost": "Cost never moves a rank: nothing in autonomy reads spend.",
            "schedule": "Nightly, after the trust metrics (autonomy.refresh), from every PR on record."}


def _evidence() -> list[dict[str, str]]:
    from auditor import trailers

    return [{"kind": k, "needs": trailers.EVIDENCE_NEEDS.get(k, ""),
             "source": "auditor/trailers.py: EVIDENCE_KINDS, EVIDENCE_NEEDS (rules: auditor/evidence.py)"}
            for k in trailers.EVIDENCE_KINDS]


def _tokens() -> dict[str, Any]:
    from auditor import agent_tokens, limits

    return {
        "scopes": [{"scope": s, "permits": agent_tokens.SCOPE_PERMITS.get(s, ""),
                    "source": "auditor/agent_tokens.py: SCOPES, SCOPE_PERMITS"} for s in agent_tokens.SCOPES],
        "work_routes": [{"method": m, "route": r, "source": "auditor/agent_tokens.py: WORK_ROUTES"}
                        for m, r in sorted(agent_tokens.WORK_ROUTES, key=lambda x: x[1])],
        "max_scope_by_model": [{"model": m, "max_scope": s,
                                "source": f"{_limits_files()}: tokens.max_scope_by_model"}
                               for m, s in sorted(limits.max_scope_by_model().items())],
        "unlisted_model": f"A model not listed may hold any scope (up to {agent_tokens.SCOPES[-1]}).",
    }


def _limits_files() -> str:
    """The limits files read, relative to the working directory where they are under it."""
    from auditor import limits

    def rel(p: Path) -> str:
        try:
            return str(p.resolve().relative_to(Path.cwd().resolve()))
        except ValueError:
            return str(p)

    return " + ".join(rel(p) for p in limits.paths())


def _model_tiers() -> dict[str, Any]:
    from auditor import agent_tokens, pack_loop

    def row(when: str, models: tuple[str, ...], tier: str, source: str) -> dict[str, Any]:
        agents = [pack_loop.agent_for(m) for m in models]
        return {"when": when, "tier": tier, "models": list(models), "agents": agents,
                "max_token_scope": [agent_tokens.max_scope(a) for a in agents],
                "source": f"auditor/pack_loop.py: route, {source}"}

    return {
        "rules": [
            row(f"Severity {' or '.join(pack_loop.OPUS_SEVERITIES)}", (pack_loop.MODEL,), "opus",
                "OPUS_SEVERITIES, MODEL"),
            row("A security pack: a security class (" + ", ".join(sorted(pack_loop.SECURITY_CLASSES))
                + "), an autonomy sensitive area, or a security word in the title", (pack_loop.MODEL,), "opus",
                "security_reason, SECURITY_CLASSES, SECURITY_TITLE"),
            row(f"Severity {' or '.join(pack_loop.SONNET_SEVERITIES)}", (pack_loop.SONNET,), "sonnet",
                "SONNET_SEVERITIES, SONNET"),
            row(f"Severity {' or '.join(pack_loop.LOW_TRIAL_SEVERITIES)}: split by sha256(salt:pack id) mod "
                f"{len(pack_loop.LOW_TRIAL_ARMS)}, so a pack keeps its arm on a retry",
                pack_loop.LOW_TRIAL_ARMS, "low_trial", "LOW_TRIAL_SEVERITIES, LOW_TRIAL_ARMS, LOW_TRIAL_SALT"),
            row("Any other or unknown severity", (pack_loop.MODEL,), "opus", "MODEL"),
        ],
        "low_trial_salt": pack_loop.LOW_TRIAL_SALT,
        "security_title_pattern": pack_loop.SECURITY_TITLE.pattern,
        "note": "First match wins. Each session signs as its own model's agent, so autonomy measures each model "
                "separately, and gets a work-scoped token of its own (agent_tokens.session_token); a PR's CI fixes "
                "run on the model that opened it; --model overrides. max_token_scope is the cap "
                "tokens.max_scope_by_model allows the model, not the scope its sessions get.",
    }


def _overrides(cfg: Any, path: str, output_dir: str | Path) -> dict[str, Any]:
    from auditor import autonomy, merge_grants, risk, suspension

    return {
        "suspensions": {"active": suspension.active(output_dir),
                        "rule": "A suspension covering a scope (repo, class, agent) makes decide answer report and "
                                "refuses its agent token's writes. A failed zero-tolerance gate suspends everything.",
                        "source": f"auditor/suspension.py: active ({suspension.LOG_NAME})"},
        "config_overrides": {"entries": _jsonable(list(cfg.overrides)),
                             "rule": "The most specific match wins: an exact repo first, then an exact agent, then an "
                                     "exact tier. A repo-narrowed override applies when an agent asks about that "
                                     "repo (a release freeze); the nightly ranks apply only those for any repo.",
                             "source": f"{path}: overrides"},
        "sensitive": {"classes": sorted(cfg.sensitive_classes), "security_classes": sorted(risk.SECURITY_CLASSES),
                      "paths": list(cfg.sensitive_paths),
                      "title_patterns": [p.pattern for p in cfg.sensitive_titles],
                      "security_title_pattern": risk.SECURITY_TITLE.pattern, "cap": "pr",
                      "rule": "A change in one of these needs a person's sign-off at every rank: never merge. The "
                              "security classes and a security word in a resolved pack's title count whatever the "
                              "config says; a profile's list can only add to the suite's.",
                      "source": f"{path}: sensitive; auditor/risk.py: SECURITY_CLASSES, SECURITY_TITLE"},
        "merge_grants": {"live": merge_grants.live(output_dir),
                         "rule": "A person's standing permission, with an expiry of at most "
                                 f"{merge_grants.MAX_DAYS} days: while live, the merge route may merge a PR of the "
                                 "named agent (or any) in the named repos, up to its tier ceiling, when the agent's "
                                 "rank is pr. It never beats the sensitive list, the policy paths, a suspension, a "
                                 "pinned rank, the validated-diff match, green CI or the repo's merge signal. Only a "
                                 "person adds or revokes one.",
                         "source": f"auditor/merge_grants.py: live ({merge_grants.LOG_NAME})"},
        "policy_paths": {"paths": list(autonomy.POLICY_PATHS), "cap": "pr",
                         "rule": "A PR touching the merge policy itself never reaches merge: a person merges it.",
                         "source": "auditor/autonomy.py: POLICY_PATHS"},
        "merge_caps": [
            {"when": "The PR can't be read from GitHub (treated as sensitive)", "cap": "pr",
             "source": "auditor/autonomy.py: decide_pr"},
            {"when": "No validate_patch run (with an agent token) resolved packs on this exact diff", "cap": "pr",
             "source": "auditor/autonomy.py: decide_pr; auditor/merge_trust.py"},
            {"when": "The PR is a draft", "cap": "pr", "source": "auditor/autonomy.py: decide_pr"},
        ],
    }


def _merge_route() -> dict[str, Any]:
    from auditor import github_auth, server_merge

    return {"route": "POST /audit/autonomy/merge",
            "conditions": [{"code": c, "rule": r, "source": "auditor/server_merge.py: CONDITIONS"}
                           for c, r in server_merge.CONDITIONS.items()],
            "credential": {"setting": github_auth.MERGE_TOKEN_ENV, "set": bool(github_auth.merge_token()),
                           "source": "auditor/github_auth.py: merge_token"},
            "method": server_merge.MERGE_METHOD, "base": server_merge.BASE_BRANCH,
            "rule": "The server merges an agent's PR itself, with its own GitHub identity, only when every condition "
                    "holds at call time on the PR's current head; the merge is pinned to that head. Every call is "
                    "logged, merged or refused.",
            "source": "auditor/server_merge.py"}


def _gates(output_dir: str | Path) -> dict[str, Any]:
    from auditor import suspension, trust_eval

    try:
        latest = json.loads((Path(output_dir) / trust_eval.REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        latest = None
    measured = {g.get("id"): g for g in (latest or {}).get("gates") or [] if isinstance(g, dict)}
    rows = []
    for g in trust_eval.build_gates(None, None):  # the definitions: ids, thresholds and minimum samples
        info = g.id in trust_eval.INFORMATIONAL
        m = measured.get(g.id) or {}
        suspends = bool(suspension.zero_tolerance_breaches(
            {"gates": [{"id": g.id, "op": g.op, "threshold": g.threshold, "status": "fail", "informational": info}]}))
        rows.append({"id": g.id, "component": g.component, "issue": g.issue, "description": g.description,
                     "op": g.op, "threshold": g.threshold, "min_n": g.min_n, "informational": info,
                     "suspends_on_fail": suspends, "status": m.get("status") if m else None,
                     "value": m.get("value"), "n": m.get("n"), "note": m.get("note", ""),
                     "source": "auditor/trust_eval.py: build_gates"})
    return {"evaluated_at": (latest or {}).get("at"), "gates": rows,
            "rule": "A gate below its minimum sample is insufficient, never a pass. A failed gate whose target is "
                    "perfect (<= 0% or >= 100%) and that isn't informational suspends all autonomy.",
            "source": f"auditor/trust_eval.py: build_gates; latest {trust_eval.REPORT_NAME}"}


def build(output_dir: str | Path) -> dict[str, Any]:
    """The policy document. Raises ValueError when the autonomy config is invalid, as every caller of it would."""
    from auditor import autonomy, profile

    cfg = autonomy.load_config()
    path = _autonomy_config_path()
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "profile": profile.name() or None,
        "defines": {
            "unit": {"text": "A unit: (agent, risk tier). Each agent earns and loses its own rank in each tier; the "
                             "tier is the highest severity among the packs a PR resolved. Repo and finding class "
                             "are reported beside it, never gated on.",
                     "source": "auditor/autonomy.py; auditor/risk.py"},
            "tiers": _tiers(cfg, path),
            "identity": _identity(),
            "run_breaks": _run_breaks(cfg, path),
            "evidence_kinds": _evidence(),
            "settings": _settings(cfg, path),
        },
        "earned": _earning(cfg, path),
        "unlocks": {"ranks": _ranks(cfg), "tokens": _tokens(), "model_tiers": _model_tiers(),
                    "merge_route": _merge_route()},
        "overrides": _overrides(cfg, path, output_dir),
        "gates": _gates(output_dir),
    }
