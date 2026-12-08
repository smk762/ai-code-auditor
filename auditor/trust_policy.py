"""The trust policy as one readable document (#546 task 1): what defines agent trust, how it is earned, what it
unlocks, what overrides it, and the reliability gates. ``GET /audit/trust/policy.json``, page ``/ui/trust/policy``.

Built at request time from what the code loads, never from copied text: the autonomy config and levels
(``auditor/autonomy.py``), the merge-policy paths, the active suspensions (``auditor/suspension.py``), the token
scopes and work routes (``auditor/agent_tokens.py``) with ``tokens.max_scope_by_model`` (``config/limits.yaml``),
the pack-loop model tiers (``auditor/pack_loop.py``), the evidence kinds (``auditor/trailers.py``), the gates
(``auditor/trust_eval.py`` and the latest ``trust_eval.json``) and the maturity window (``auditor/trust_metrics.py``).
Every item carries its ``source``: where to change it.

What the code holds only as behaviour (what a level permits, what a config key means) is a line here, keyed by
the code's own names, and ``tests/test_trust_policy.py`` fails when a level, config field, threshold, policy path,
scope, evidence kind or gate has none or is missing from the document. This module reads; it changes nothing.
"""
from __future__ import annotations

import dataclasses
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# What each autonomy level lets an agent do (autonomy.LEVELS). The policy page shows these beside the level.
LEVEL_PERMITS = {
    "report": "Findings only: no PR. The conductor opens nothing, and decide answers report.",
    "draft_pr": "Opens a PR a person reviews and merges. The conductor opens it as a draft; an agent following the "
                "house rules opens it ready for review (a draft only for sensitive changes or work that waits).",
    "ready_pr": "Opens a PR ready for review; a person still merges. Differs from draft_pr only for the conductor.",
    "auto_merge": "The agent merges its own PR on green CI (gh pr merge), when /audit/autonomy/decide says so.",
}

# What each autonomy.Config field decides. A new field without a line here fails test_trust_policy.
CONFIG_MEANING = {
    "default": "The level every scope starts at.",
    "floor": "The lowest level a breach can demote a scope to. Below it only by an override or a suspension.",
    "ceiling": "The highest level any scope can reach. Nothing is promoted or pinned above it.",
    "window_prs": "Mature agent PRs a scope needs in its window before it can be promoted.",
    "min_days_at_level": "Days a scope must hold its level before it can be promoted again.",
    "thresholds": "The rates over a scope's window: any one above its limit demotes the scope one level.",
    "irreversible_classes": "Finding classes never opened above draft_pr, whatever the metrics say.",
    "irreversible_paths": "Path globs (repo-relative, fnmatch) whose change is never opened above draft_pr.",
    "irreversible_titles": "Title patterns (data deletion) whose change is never opened above draft_pr.",
    "overrides": "Scopes pinned to a level regardless of their metrics (repo, class, agent), each with a reason.",
}

# What each threshold measures (autonomy.THRESHOLDS).
THRESHOLD_MEANING = {
    "revert_rate": "Agent PRs in the window reverted within the maturity window.",
    "recurrence_rate": "Packs the window's PRs resolved whose issue a later scan reports again.",
    "false_resolve_rate": "Packs the window's PRs resolved with no tests run (lint only).",
}

# The YAML key a Config field is read from, where it differs from the field name.
_CONFIG_KEY = {"irreversible_classes": "irreversible.classes", "irreversible_paths": "irreversible.paths",
               "irreversible_titles": "irreversible.title_patterns"}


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


def _levels(cfg: Any) -> list[dict[str, Any]]:
    from auditor import autonomy

    rank = autonomy.LEVELS.index
    out = []
    for lvl in autonomy.LEVELS:
        marks = [m for m in ("default", "floor", "ceiling") if getattr(cfg, m) == lvl]
        if rank(lvl) > rank(cfg.ceiling):
            reached = f"Not reachable: above the ceiling ({cfg.ceiling})."
        elif rank(lvl) < rank(cfg.floor):
            reached = "Only by an override or a suspension: below the floor."
        elif lvl == cfg.default:
            reached = "Where every scope starts."
        elif rank(lvl) > rank(cfg.default):
            reached = "By promotion, one level a night."
        else:
            reached = "By demotion after a breach (not below the floor)."
        out.append({"level": lvl, "rank": rank(lvl), "permits": LEVEL_PERMITS.get(lvl, ""), "marks": marks,
                     "reached": reached, "source": "auditor/autonomy.py: LEVELS"})
    return out


def _settings(cfg: Any, path: str) -> list[dict[str, Any]]:
    return [{"key": f.name, "value": _jsonable(getattr(cfg, f.name)), "meaning": CONFIG_MEANING.get(f.name, ""),
             "source": f"{path}: {_CONFIG_KEY.get(f.name, f.name)}"} for f in dataclasses.fields(cfg)]


def _thresholds(cfg: Any, path: str) -> list[dict[str, Any]]:
    from auditor import autonomy

    return [{"key": k, "limit": cfg.thresholds.get(k), "meaning": THRESHOLD_MEANING.get(k, ""),
             "breached_when": "above", "source": f"{path}: thresholds.{k}"}
            for k in dict.fromkeys([*autonomy.THRESHOLDS, *cfg.thresholds])]


def _identity() -> list[dict[str, str]]:
    return [
        {"where": "GET /audit/autonomy/decide (may this PR merge)",
         "how": "The agent of the per-agent token that called validate_patch on that exact diff. Trailers and "
                "anything the caller sends are ignored.",
         "source": "auditor/merge_trust.py: derive"},
        {"where": "Nightly scope metrics (what promotes and demotes a scope)",
         "how": "The PR's commit trailers: its Agent: line, else a known agent's Co-Authored-By line. The agent "
                "writes these itself. Known gap: trust is earned on trailers and spent on tokens; epic #546 task 2 "
                "moves this to the token records.",
         "source": "auditor/trailers.py: agents; auditor/trust_metrics.py: pr_agents"},
        {"where": "A PR no agent is credited with",
         "how": "Counted for the unknown agent, which is measured but never promoted.",
         "source": "auditor/autonomy.py: UNKNOWN_AGENT, step"},
    ]


def _earning(cfg: Any, path: str) -> dict[str, Any]:
    from auditor import trust_metrics

    window_note = ("" if trust_metrics.SCOPE_WINDOW_PRS == cfg.window_prs else
                   f"The nightly metrics measure the last {trust_metrics.SCOPE_WINDOW_PRS} PRs, not window_prs "
                   f"({cfg.window_prs}).")
    promote = [
        {"rule": f"A full window: the scope's last {cfg.window_prs} mature agent PRs.",
         "source": f"{path}: window_prs"},
        {"rule": f"The window the nightly metrics measure: the last {trust_metrics.SCOPE_WINDOW_PRS} mature PRs per "
                 f"scope. {window_note}".strip(),
         "source": "auditor/trust_metrics.py: SCOPE_WINDOW_PRS"},
        {"rule": f"Mature: merged at least {trust_metrics.REVERT_WINDOW_DAYS} days ago, with its repo's mirror "
                 f"readable for reverts. A revert counts only within those {trust_metrics.REVERT_WINDOW_DAYS} days.",
         "source": "auditor/trust_metrics.py: REVERT_WINDOW_DAYS"},
        {"rule": "Every threshold measured and none above its limit.", "source": f"{path}: thresholds"},
        {"rule": "Every pack in the window resolved with validate_patch evidence: no lint-only, no waiver.",
         "source": "auditor/autonomy.py: step (metrics.unproven)"},
        {"rule": f"Held the current level at least {cfg.min_days_at_level} days.",
         "source": f"{path}: min_days_at_level"},
        {"rule": "A named agent (not unknown).", "source": "auditor/autonomy.py: step"},
        {"rule": f"The next level is within the ceiling ({cfg.ceiling}). One level a night at most.",
         "source": f"{path}: ceiling"},
    ]
    demote = [
        {"rule": "Any threshold above its limit over the window, however small the sample, demotes one level.",
         "source": f"{path}: thresholds"},
        {"rule": f"Never below the floor ({cfg.floor}).", "source": f"{path}: floor"},
    ]
    return {"start": {"level": cfg.default, "source": f"{path}: default"}, "promote": promote, "demote": demote,
            "window_mismatch": window_note, "schedule": "Nightly, after the trust metrics (autonomy.refresh)."}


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
    from auditor import agent_tokens, limits, pack_loop

    def row(when: str, models: tuple[str, ...], tier: str, source: str) -> dict[str, Any]:
        agents = [pack_loop.agent_for(m) for m in models]
        return {"when": when, "tier": tier, "models": list(models), "agents": agents,
                "max_token_scope": [agent_tokens.max_scope(a) for a in agents],
                "source": f"auditor/pack_loop.py: route, {source}"}

    budgets = limits.pack_loop_night_usd()
    outside = []
    for model, cfg in limits.outside_models().items():
        provider = pack_loop.provider_of(model)
        r = row(f"{cfg['share_pct']:g}% of the remaining packs of severity "
                f"{' or '.join(pack_loop.OUTSIDE_TIER_SEVERITIES[cfg['tier']])} (the {cfg['tier']} tier's), by "
                f"sha256(salt:pack id), in repos that set allow_outside_models; ${budgets.get(provider) or 0:g} a "
                f"night for {provider}. Held for Claude when the repo hasn't opted in, the provider's key or night "
                "budget is missing", (model,), "outside", "outside_arm, OUTSIDE_SALT")
        r["source"] = f"{_limits_files()}: pack_loop.outside; {r['source']}"
        outside.append(r)
    return {
        "rules": [
            row(f"Severity {' or '.join(pack_loop.OPUS_SEVERITIES)}", (pack_loop.MODEL,), "opus",
                "OPUS_SEVERITIES, MODEL"),
            row("A security pack: a security class (" + ", ".join(sorted(pack_loop.SECURITY_CLASSES))
                + "), an autonomy irreversible area, or a security word in the title", (pack_loop.MODEL,), "opus",
                "security_reason, SECURITY_CLASSES, SECURITY_TITLE"),
            *outside,
            row(f"Severity {' or '.join(pack_loop.SONNET_SEVERITIES)}", (pack_loop.SONNET,), "sonnet",
                "SONNET_SEVERITIES, SONNET"),
            row(f"Severity {' or '.join(pack_loop.LOW_TRIAL_SEVERITIES)}: split by sha256(salt:pack id) mod "
                f"{len(pack_loop.LOW_TRIAL_ARMS)}, so a pack keeps its arm on a retry",
                pack_loop.LOW_TRIAL_ARMS, "low_trial", "LOW_TRIAL_SEVERITIES, LOW_TRIAL_ARMS, LOW_TRIAL_SALT"),
            row("Any other or unknown severity", (pack_loop.MODEL,), "opus", "MODEL"),
        ],
        "low_trial_salt": pack_loop.LOW_TRIAL_SALT,
        "outside_salt": pack_loop.OUTSIDE_SALT,
        "security_title_pattern": pack_loop.SECURITY_TITLE.pattern,
        "note": "First match wins. Each session signs as its own model's agent, so autonomy measures each model "
                "separately, and gets a work-scoped token of its own (agent_tokens.session_token); a PR's CI fixes "
                "run on the model that opened it; --model overrides. max_token_scope is the cap "
                "tokens.max_scope_by_model allows the model, not the scope its sessions get. An outside model "
                "(tier outside) works in the fix loop (auditor/fix_loop.py), with file tools and no shell; its "
                "agent starts at autonomy's default level and moves by the same rules as any Claude agent.",
    }


def _overrides(cfg: Any, path: str, output_dir: str | Path) -> dict[str, Any]:
    from auditor import autonomy, suspension

    return {
        "suspensions": {"active": suspension.active(output_dir),
                        "rule": "A suspension covering a scope makes decide answer report and refuses its agent "
                                "token's writes. A failed zero-tolerance gate suspends everything.",
                        "source": f"auditor/suspension.py: active ({suspension.LOG_NAME})"},
        "config_overrides": {"entries": _jsonable(list(cfg.overrides)),
                             "rule": "The most specific match wins: an exact class first, then an exact agent.",
                             "source": f"{path}: overrides"},
        "irreversible": {"classes": sorted(cfg.irreversible_classes), "paths": list(cfg.irreversible_paths),
                         "title_patterns": [p.pattern for p in cfg.irreversible_titles], "cap": "draft_pr",
                         "rule": "A change in one of these is never opened above draft_pr.",
                         "source": f"{path}: irreversible"},
        "policy_paths": {"paths": list(autonomy.POLICY_PATHS), "cap": "ready_pr",
                         "rule": "A PR touching the merge policy itself never reaches auto_merge: a person merges it.",
                         "source": "auditor/autonomy.py: POLICY_PATHS"},
        "merge_caps": [
            {"when": "The PR can't be read from GitHub", "cap": "draft_pr",
             "source": "auditor/autonomy.py: decide_pr"},
            {"when": "No validate_patch run (with an agent token) resolved packs on this exact diff", "cap": "ready_pr",
             "source": "auditor/autonomy.py: decide_pr; auditor/merge_trust.py"},
            {"when": "The PR is a draft", "cap": "ready_pr", "source": "auditor/autonomy.py: decide_pr"},
        ],
    }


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
            "unit": {"text": "A scope: (repo, finding class, agent). Each agent earns and loses its own level; "
                             "a model upgrade is a new agent and starts at the default.",
                     "source": "auditor/autonomy.py: scope_key"},
            "identity": _identity(),
            "thresholds": _thresholds(cfg, path),
            "evidence_kinds": _evidence(),
            "settings": _settings(cfg, path),
        },
        "earned": _earning(cfg, path),
        "unlocks": {"levels": _levels(cfg), "tokens": _tokens(), "model_tiers": _model_tiers()},
        "overrides": _overrides(cfg, path, output_dir),
        "gates": _gates(output_dir),
    }
