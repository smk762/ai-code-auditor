"""The trust policy as one readable document (#546 task 1): what defines agent trust, how it is earned, what it
unlocks, what overrides it, and the reliability gates. ``GET /audit/trust/policy.json``, page ``/ui/trust/policy``.

Built at request time from what the code loads, never from copied text: the autonomy config and ranks
(``auditor/autonomy.py``), the risk tiers and security classes (``auditor/risk.py``), the merge-policy paths, the active suspensions (``auditor/suspension.py``), the token
scopes and work routes (``auditor/agent_tokens.py``) with ``tokens.max_scope_by_model`` (``config/limits.yaml``),
the pack-loop model tiers (``auditor/pack_loop.py``) and what deals their packs: the hash-split comparisons
(``config/comparisons.yaml``, ``auditor/comparisons.py``) or, with task routing on, ``config/routing.yaml``
(``auditor/task_routing.py``), the merge route's conditions and the live merge grants
(``auditor/server_merge.py``, ``auditor/merge_grants.py``), the evidence kinds (``auditor/trailers.py``), the gates
(``auditor/trust_eval.py`` and the latest ``trust_eval.json``).
Every item carries its ``source``: where to change it.

What the code holds only as behaviour (what a rank permits, what a config key means) is a line here, keyed by
the code's own names, and ``tests/test_trust_policy.py`` fails when a rank, tier, N, tolerance, config field, harm
rule, effectiveness signal, harm label, sensitive entry, predecessor, policy path, scope, evidence kind or gate has
none or is missing from the document. The current state of every unit (rank, harm run, effectiveness verdict with
its counts and bounds, the before-records prior) and the harm candidates waiting for a person are read from
``autonomy.json`` and the trust report. This module reads; it changes nothing.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeGuard

# What each rank lets an agent do (autonomy.RANKS). The policy page shows these beside the rank.
RANK_PERMITS = {
    "report": "Findings only: no PR. The conductor opens nothing, and decide answers report.",
    "pr": "Opens PRs; a person reviews and merges them. Opened ready for review, a draft only for a sensitive change "
          "or work that waits on something (house rules).",
    "merge": "The server merges its PR when CI is green (POST /audit/autonomy/merge), at once or through the landing queue, where /audit/autonomy/decide "
             "says may_merge.",
}

# What each autonomy.Config field decides. A new field without a line here fails test_trust_policy.
CONFIG_MEANING = {
    "default": "The rank every agent starts at in every tier.",
    "floor": "The lowest rank a unit can hold. Below it only by an override or a suspension.",
    "ceiling": "The highest rank any unit can hold. A unit that earns more is shown as eligible, not granted.",
    "mature_days": "Days after its merge a PR counts toward the harm run, and its packs toward effectiveness. Harm "
                   "counts whenever it shows.",
    "earn": "Harm, per tier: N consecutive mature verified PRs with no harm that merge needs.",
    "effectiveness_signal": "Effectiveness: which packs coming back count as a fix that didn't hold.",
    "effectiveness_window": "Effectiveness: the rate is over the agent's last this-many packs in the tier.",
    "effectiveness_min_sample": "Effectiveness: below this many packs the verdict is short: it blocks promotion and "
                                "never demotes.",
    "effectiveness_tolerance": "Effectiveness, per tier: T. Promotion needs the 95% upper bound of the rate below T; "
                               "a unit at merge is demoted only when the lower bound is above T.",
    "sensitive_classes": "Finding classes a person signs off at every rank (never merge), besides the security classes.",
    "sensitive_paths": "Path globs (repo-relative, fnmatch, case-insensitive) whose change a person signs off at every "
                       "rank.",
    "sensitive_titles": "PR or pack title patterns (data deletion) a person signs off at every rank.",
    "predecessors": "New agent id -> the agent it replaces: it starts one rank below the predecessor, provisionally.",
    "overrides": "Ranks pinned regardless of the record (agent, tier, repo), each with a reason.",
    "tag_rc_age_nights": "Tags (#608): nights a nightly tag ages before the tag route may tag its commit as an rc; "
                         "also how long a harm event keeps nightly tags back.",
    "tag_next_version": "Tags (#608): the next version per repo, set by a person; rc and release tags are only of it.",
    "tag_trust_max_age_hours": "Tags (#641, #825): hours old the trust report, and the agent PR list it was built "
                               "from, may be when the tag route judges harm from it; older, and nightly and rc refuse "
                               "(harm_record_stale). More than 0, at most 24.",
}

# The YAML key a Config field is read from, where it differs from the field name.
_CONFIG_KEY = {"sensitive_classes": "sensitive.classes", "sensitive_paths": "sensitive.paths",
               "sensitive_titles": "sensitive.title_patterns", "effectiveness_signal": "effectiveness.signal",
               "effectiveness_window": "effectiveness.window", "effectiveness_min_sample": "effectiveness.min_sample",
               "effectiveness_tolerance": "effectiveness.tolerance", "tag_rc_age_nights": "tag.rc_age_nights",
               "tag_next_version": "tag.next_version", "tag_trust_max_age_hours": "tag.trust_max_age_hours"}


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


def _shown(path: Path) -> str:
    """*path* as the page names it: relative to the checkout, or only the file's name when it is outside (a profile's
    own file). The page needs no login, so it never shows where on the host a file is."""
    real, root = path.resolve(), Path(__file__).resolve().parents[1]
    return str(real.relative_to(root)) if real.is_relative_to(root) else path.name


def _autonomy_config_path() -> str:
    """The file ``autonomy.load_config`` reads, as the page names it."""
    from auditor import autonomy

    return _shown(autonomy.config_file())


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
            reached = "Where every agent starts in every tier; where harm or an effectiveness rate above tolerance "\
                      "drops a unit to."
        else:
            n = ", ".join(f"{t} {k}" for t, k in cfg.earn.items())
            reached = (f"By a harm run of mature verified PRs in the tier ({n}) with no harm and no fix-forward "
                       "waiting for a label, and an effectiveness upper bound below the tier's tolerance.")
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
             "failure_rate_bound": autonomy.upper_bound(cfg.earn[t]), "tolerance": cfg.effectiveness_tolerance[t],
             "meaning": f"{cfg.earn[t]} PRs in a row with no harm show, at 95% confidence, a harm rate below "
                        f"{autonomy.upper_bound(cfg.earn[t]) * 100:.1f}% in this tier. Effectiveness tolerance "
                        f"{cfg.effectiveness_tolerance[t]:.0%}.",
             "source": f"auditor/risk.py: SEVERITIES; {path}: earn.{t}, effectiveness.tolerance"} for t in risk.TIERS] + [
        {"tier": risk.UNKNOWN_SEVERITY_TIER, "severities": ["any other or none"], "n": cfg.earn[risk.UNKNOWN_SEVERITY_TIER],
         "failure_rate_bound": autonomy.upper_bound(cfg.earn[risk.UNKNOWN_SEVERITY_TIER]),
         "meaning": "A pack whose severity names no tier counts in the highest. A PR counts in the highest tier "
                    "among its packs.", "source": "auditor/risk.py: UNKNOWN_SEVERITY_TIER, highest"}]


def _harm(cfg: Any, path: str) -> list[dict[str, Any]]:
    from auditor import harm_labels

    n = ", ".join(f"{t} {k}" for t, k in cfg.earn.items())
    return [
        {"rule": "Reverted, at any date after the merge (a revert commit, a commit naming the PR as reverted, or "
                 "Revert \"<PR title>\"). Harm.", "applies": True,
         "source": "auditor/trust_metrics.py: classify_followups; auditor/autonomy.py: harm"},
        {"rule": "A fix-forward (a later commit naming the PR that starts with fix) is only a candidate: harm when a "
                 "person labels it harmful (the PR broke something that worked). In the #558 backtest one "
                 "candidate in four was real harm.", "applies": True,
         "source": "auditor/harm_labels.py; auditor/autonomy.py: harm"},
        *({"rule": f"Label {k}: {v}." + (" Harm: demotes one rank and restarts the run." if k == harm_labels.HARMFUL
                                          else " Counts for nothing under harm."),
           "applies": True, "key": k, "source": "auditor/harm_labels.py: LABELS, LABEL_TEXT"}
          for k, v in harm_labels.LABEL_TEXT.items()),
        {"rule": "An unlabelled candidate on a verified PR inside the run blocks promotion while it waits; it never "
                 "demotes.", "applies": True, "source": "auditor/autonomy.py: _place"},
        {"rule": f"One harm event, at any date, demotes the unit one rank and restarts the run after that PR. Merge "
                 f"needs N mature verified PRs in a row with no harm: {n}.", "applies": True,
         "source": f"{path}: earn; auditor/autonomy.py: assess"},
        {"rule": "A PR with a pack resolved without validate_patch evidence (lint only, a waiver) doesn't count "
                 "toward the run. Harm on it still restarts the run.", "applies": True,
         "source": "auditor/autonomy.py: assess"},
        {"rule": "A recurrence never breaks the run: it is effectiveness, a rate.", "applies": True,
         "source": "auditor/autonomy.py: effectiveness"},
    ]


def _effectiveness(cfg: Any, path: str) -> list[dict[str, Any]]:
    from auditor import autonomy

    tol = sorted(set(cfg.effectiveness_tolerance.values()))
    tols = (f"{tol[0]:.0%} in every tier" if len(tol) == 1
            else ", ".join(f"{t} {v:.0%}" for t, v in cfg.effectiveness_tolerance.items()))
    rows = [{"rule": f"signal {r}: a pack counts as a fix that didn't hold when {m}.",
             "applies": r == cfg.effectiveness_signal, "key": r,
             "source": f"{path}: effectiveness.signal; auditor/autonomy.py: RECURRENCE_RULE_MEANING"}
            for r, m in autonomy.RECURRENCE_RULE_MEANING.items()]
    rows += [
        {"rule": f"The rate: packs that came back over the agent's last {cfg.effectiveness_window} packs in the tier "
                 f"(each pack in its own tier, from verified PRs merged {cfg.mature_days}+ days ago). Packs "
                 "without validate_patch evidence are left out and shown.", "applies": True,
         "source": f"{path}: effectiveness.window; auditor/autonomy.py: effectiveness"},
        {"rule": f"Tolerance T: {tols}. Promotion to merge needs the one-sided 95% upper bound of the rate below T "
                 "(verdict below).", "applies": True, "source": f"{path}: effectiveness.tolerance"},
        {"rule": "At merge, effectiveness demotes only when the one-sided 95% lower bound is above T (verdict above); "
                 "between the bounds (unclear) the unit keeps whichever rank it has.", "applies": True,
         "source": "auditor/autonomy.py: _place"},
        {"rule": f"Under {cfg.effectiveness_min_sample} packs the verdict is short: it blocks promotion and never "
                 "demotes.", "applies": True, "source": f"{path}: effectiveness.min_sample"},
    ]
    return rows


def _identity() -> list[dict[str, str]]:
    return [
        {"where": "GET /audit/autonomy/decide (may this PR merge)",
         "how": "The agent of the per-agent token that called validate_patch on that exact diff. Trailers and "
                "anything the caller sends are ignored.",
         "source": "auditor/merge_trust.py: derive, credited_agent"},
        {"where": "Nightly ranks (the harm run and the effectiveness rate)",
         "how": "The same rule on the merged diff: a PR counts only when its attribution is verified (#546), for "
                "both signals. Unverified, before_record and pending PRs never earn; Agent: trailers are display "
                "only, and the older history by trailer is shown as a prior, never added in.",
         "source": "auditor/trust_metrics.py: attribute, credited; auditor/autonomy.py: assess"},
        {"where": "A PR no agent is credited with",
         "how": "Counted for the unknown agent, which is measured but never earns.",
         "source": "auditor/autonomy.py: UNKNOWN_AGENT"},
    ]


def _earning(cfg: Any, path: str) -> dict[str, Any]:
    earn = [
        {"rule": "Harm: per tier, " + ", ".join(f"{t} {n}" for t, n in cfg.earn.items())
                 + " consecutive mature verified PRs with no harm, and no fix-forward in the run waiting for a "
                   "person's label.", "source": f"{path}: earn"},
        {"rule": "Effectiveness: the verdict below (the 95% upper bound of the recurrence rate under the tier's "
                 "tolerance), on at least effectiveness.min_sample packs.",
         "source": f"{path}: effectiveness; auditor/autonomy.py: effectiveness"},
        {"rule": "Fresh start: only PRs whose attribution is verified (one agent's own token ran validate_patch on "
                 "the merged diff before the merge). The older history is shown per unit as a prior, never added in.",
         "source": "auditor/autonomy.py: assess, _prior; auditor/trust_metrics.py: attribute, unit_metric"},
        {"rule": f"Mature: merged at least {cfg.mature_days} days ago, with its repo's mirror readable for reverts.",
         "source": f"{path}: mature_days"},
        {"rule": "Unit: the agent and a tier. A PR counts toward the harm run in its highest pack's tier; each pack "
                 "counts toward effectiveness in its own tier. Repo and finding class are shown, never gated on.",
         "source": "auditor/trust_metrics.py: unit_metric"},
        {"rule": "Every tier present: a PR may merge only where the rank permits merge in every tier its packs are "
                 "in, and an override or suspension on any of them wins.", "source": "auditor/autonomy.py: decide"},
        {"rule": f"The ceiling ({cfg.ceiling}) caps every rank; a unit that earns more is shown as eligible.",
         "source": f"{path}: ceiling"},
    ]
    demote = [
        {"rule": "Harm (a revert, or a fix-forward a person labelled harmful) at any date restarts the run after "
                 "that PR and demotes the unit one rank.", "source": "auditor/autonomy.py: assess, _place"},
        {"rule": "At merge, an effectiveness verdict above (the 95% lower bound over the tolerance) demotes the unit "
                 "one rank. Short or unclear never demotes.", "source": "auditor/autonomy.py: _place"},
        {"rule": f"Never below the floor ({cfg.floor}).", "source": f"{path}: floor"},
    ]
    preds = [{"new": n, "replaces": o, "rule": "Starts one rank below its predecessor's rank in each tier (never below "
              "the floor), provisional until its own record earns the rank; its first harm ends that.",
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
        "scopes": [{"scope": s, "permits": agent_tokens.SCOPE_PERMITS[s],
                    "source": "auditor/agent_tokens.py: SCOPES, SCOPE_PERMITS"} for s in agent_tokens.SCOPES],
        "work_routes": [{"method": m, "route": r, "source": "auditor/agent_tokens.py: WORK_ROUTES"}
                        for m, r in sorted(agent_tokens.WORK_ROUTES, key=lambda x: x[1])],
        "max_scope_by_model": [{"model": m, "max_scope": s,
                                "source": f"{_limits_files()}: tokens.max_scope_by_model"}
                               for m, s in sorted(limits.max_scope_by_model().items())],
        "unlisted_model": f"A model not listed, or an agent's tool with no model, may hold at most "
                          f"{agent_tokens.UNLISTED_MODEL_SCOPE}.",
    }


def _limits_files() -> str:
    """The limits files that can set a token scope (the host's spend file can't), as the page names them."""
    from auditor import limits

    return " + ".join(_shown(p) for p in limits.paths() if p != limits.local_path())


def _routed_rules(row: Callable[[str, tuple[str, ...], str, str], dict[str, Any]]) -> list[dict[str, Any]]:
    """What ``config/routing.yaml`` deals, in ``task_routing.route_task``'s order: the running trials, then per tier the
    standby slice and the regular shares (task types with the same shares in one row), then the last resort."""
    from auditor import pack_loop

    cfg, today = pack_loop.routing_config(), datetime.now(UTC).date()

    def rule(when: str, arms: list[Any], tier: str, key: str, comparison: str | None = None) -> dict[str, Any]:
        r = row(when, tuple(a.model for a in arms), tier, "")
        return {**r, "source": f"{cfg.source}: {key}; auditor/task_routing.py: route_task", "comparison": comparison}

    def tier_text(tier: str) -> str:
        return f"{tier} (severity {' or '.join(risk_severities(tier))}), not a security pack"

    def shares(arms: list[Any], weights: list[float]) -> str:
        total = sum(weights)
        return ", ".join(f"{a.model} {100 * w / total if total else 100 / len(arms):.4g}%"
                         for a, w in zip(arms, weights, strict=True))

    out: list[dict[str, Any]] = []
    trials: dict[str, Any] = {}
    for t in cfg.trials:
        trials.setdefault(t.name.split("@", 1)[0], t)  # one trial over every task type is loaded once per type
    for name, t in trials.items():
        arms = [a for a in t.arms if not a.stopped(today)]
        if arms and not (t.stop and today >= t.stop):
            out.append(rule(f"{tier_text(t.tier)}, in the fixed sample {t.sample}: trial {name}, sha256({t.salt}:<pack id>) "
                            f"mod {len(t.arms)} indexes its arms" + (f", from {t.start}" if t.start else "")
                            + ". A pack whose arm is stopped, or may not take it, goes on to the shares",
                            arms, "trial", f"trials[{name}]", name))
    overridden_by_tier: dict[str, list[str]] = {}
    sub_cells: dict[tuple[Any, ...], list[str]] = {}
    for tier in pack_loop.TIER_MODEL:
        for sub, sub_by_tier in cfg.bug_security_subclasses.items():
            if (sc := sub_by_tier.get(tier)) is not None:
                active_reg = tuple(a for a in sc.regular_share if not a.stopped(today))
                active_stb = tuple(a for a in sc.standby if not a.stopped(today))
                if not active_reg and not (sc.standby_pct and active_stb):
                    continue
                overridden_by_tier.setdefault(tier, []).append(sub)
                sub_cells.setdefault((tier, sc.standby_pct, active_reg, active_stb), []).append(sub)
    for (tier, standby_pct, regular, standby), subs in sub_cells.items():
        which = f"task type bug_security (subclass {', '.join(subs)})"
        key = f"tasks.bug_security.subclasses.{','.join(subs)}.{tier}"
        slice_pct = standby_pct if standby else 0.0
        if slice_pct:
            out.append(rule(f"{tier_text(tier)}, {which}: the standby slice, {slice_pct:g}% of the packs by "
                            f"sha256(<salt>:<pack id>): {shares(list(standby), [a.weight for a in standby])}",
                            list(standby), "standby", f"{key}.standby"))
        if regular:
            out.append(rule(f"{tier_text(tier)}, {which}: the {'other ' if slice_pct else ''}{100 - slice_pct:g}% of the "
                            f"packs, in shares: {shares(list(regular), [a.share_pct for a in regular])}",
                            list(regular), "regular_share", f"{key}.regular_share"))
    cells: dict[tuple[Any, ...], list[str]] = {}
    for tier in pack_loop.TIER_MODEL:
        for task, by_tier in cfg.tasks.items():
            if (c := by_tier.get(tier)) is not None:
                cells.setdefault((tier, c.standby_pct, tuple(a for a in c.regular_share if not a.stopped(today)),
                                  tuple(a for a in c.standby if not a.stopped(today))), []).append(task)
    for (tier, standby_pct, regular, standby), tasks in cells.items():
        over_subs = overridden_by_tier.get(tier, [])
        except_note = (
            f" (except bug_security subclass {', '.join(over_subs)})"
            if over_subs and "bug_security" in tasks
            else ""
        )
        which = (
            f"any task type{except_note}"
            if len(tasks) == len(cfg.tasks)
            else f"task type {', '.join(tasks)}{except_note}"
        )
        key = f"tasks.{'*' if len(tasks) == len(cfg.tasks) else ','.join(tasks)}.{tier}"
        slice_pct = standby_pct if standby else 0.0
        if slice_pct:
            out.append(rule(f"{tier_text(tier)}, {which}: the standby slice, {slice_pct:g}% of the packs by "
                            f"sha256(<salt>:<pack id>): {shares(list(standby), [a.weight for a in standby])}",
                            list(standby), "standby", f"{key}.standby"))
        if regular:
            out.append(rule(f"{tier_text(tier)}, {which}: the {'other ' if slice_pct else ''}{100 - slice_pct:g}% of the "
                            f"packs, in shares: {shares(list(regular), [a.share_pct for a in regular])}",
                            list(regular), "regular_share", f"{key}.regular_share"))
    last = [a for a in cfg.last_resort if not a.stopped(today)]
    if last:
        out.append(rule("A pack a lower model failed (raised to HIGH), once no other model of its HIGH shares may have it: "
                        "the first of these that may", last, "last_resort", "last_resort"))
    return out


def _model_tiers() -> dict[str, Any]:
    from auditor import agent_tokens, comparisons, limits, pack_loop

    def row(when: str, models: tuple[str, ...], tier: str, source: str) -> dict[str, Any]:
        agents = [pack_loop.session_agent(m) for m in models]
        return {"when": when, "tier": tier, "models": list(models), "agents": agents,
                "max_token_scope": [agent_tokens.max_scope(a) for a in agents],
                "source": f"auditor/pack_loop.py: route, {source}"}

    routed = pack_loop.use_task_routing()
    budgets = limits.pack_loop_night_usd()
    declared = comparisons.load()
    running = {c.name for c in pack_loop.running_comparisons(declared)}
    split: list[dict[str, Any]] = []
    shown: list[dict[str, Any]] = []
    for c in declared:
        d = {**c.as_dict(), "in_use": c.name in running}
        for arm in d["arms"]:
            provider = pack_loop.provider_of(arm["model"])
            arm["night_budget_usd"] = budgets.get(provider)
            arm["max_token_scope"] = agent_tokens.max_scope(arm["agent"])
            arm["outside"] = pack_loop.is_outside(arm["model"])
        shown.append(d)
        r = row(f"{c.tier} (severity {' or '.join(risk_severities(c.tier))}), not a security pack: comparison "
                f"{c.name}, {c.rule_text()}" + (f", from {c.start}" if c.start else "")
                + (". An outside model's arm is held for the next comparison when the repo hasn't set "
                   "allow_outside_models, or the provider's key or night budget is missing"
                   if any(a["outside"] for a in d["arms"]) else ""),
                tuple(a.model for a in c.arms), "compare", "arm_hold; auditor/comparisons.py: walk, deal")
        r["source"] = f"{d['source']}; {r['source']}"
        r["comparison"] = c.name
        split.append(r)
    return {
        "rules": [
            row(f"Severity {' or '.join(pack_loop.OPUS_SEVERITIES)}", (pack_loop.MODEL,), "opus",
                "OPUS_SEVERITIES, MODEL"),
            row("A security pack: a security class (" + ", ".join(sorted(pack_loop.SECURITY_CLASSES))
                + "), an autonomy sensitive area, or a security word in the title", (pack_loop.MODEL,), "opus",
                "security_reason, SECURITY_CLASSES, SECURITY_TITLE"),
            *(_routed_rules(row) if routed else split),
            *(row(f"{t} (severity {' or '.join(risk_severities(t))}) that no comparison deals", (m,),
                  pack_loop.tier_label(t), "TIER_MODEL")
              for t, m in pack_loop.TIER_MODEL.items() if not routed),
            row("Any other or unknown severity", (pack_loop.MODEL,), "opus", "MODEL"),
        ],
        "task_routing": routed,
        "comparisons": shown,
        "comparisons_source": str(comparisons.config_file()),
        "comparisons_page": "/ui/trust/comparisons",
        "security_title_pattern": pack_loop.SECURITY_TITLE.pattern,
        "note": ("First match wins. config/routing.yaml deals the packs (task routing is on). A model that is stopped, or "
                 "may not take a pack (an outside model in a repo that hasn't set allow_outside_models, a public-only "
                 "one in a private repo, a tripped circuit breaker, no key or night budget), passes it to the others "
                 "by their shares, and a slice nobody may take goes to the regular shares. Each " if routed else
                 "First match wins; within a tier, the first comparison that deals a pack an arm it may go to. Each ")
                + "session signs as its own model's agent, so autonomy measures each model separately, and gets a "
                "work-scoped token of its own (agent_tokens.session_token); a PR's CI fixes run on the model that "
                "opened it; --model overrides. max_token_scope is the cap tokens.max_scope_by_model allows the "
                "model, not the scope its sessions get. An outside model works in the fix loop "
                "(auditor/fix_loop.py), with file tools and no shell; its agent starts at autonomy's default rank "
                "and moves by the same rules as any Claude agent. A comparison never moves a rank: its report "
                "(/ui/trust/comparisons) informs a person.",
    }


def risk_severities(tier: str) -> tuple[str, ...]:
    """The severities the pack loop routes as *tier* (HIGH: not CRITICAL, which goes to Opus first)."""
    from auditor import comparisons

    return comparisons.TIER_SEVERITIES[tier]


def _overrides(cfg: Any, path: str, output_dir: str | Path) -> dict[str, Any]:
    from auditor import autonomy, merge_grants, risk, suspension, tag_grants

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
                                 "person adds or revokes one. GET /audit/autonomy/decide shows whether one applies "
                                 "before the merge is asked for: its route block (route.would_merge, route.grant), "
                                 "worked out by the route's own steps; may_merge stays the rank's. An agent calls "
                                 "the merge route (MCP merge_pr) when route.would_merge is true, and never merges "
                                 "any other way.",
                         "source": f"auditor/merge_grants.py: live ({merge_grants.LOG_NAME})"},
        "tag_grants": {"live": tag_grants.live(output_dir), "levels": list(tag_grants.LEVELS),
                       "rule": "A person's standing permission for the tag route in one repo, up to one level "
                               f"(nightly < rc < release), with an expiry of at most {merge_grants.MAX_DAYS} days. "
                               "It tags nothing by itself: the route tags only when every condition of the level "
                               "holds at that moment. Only a person adds or revokes one.",
                       "source": f"auditor/tag_grants.py: live ({tag_grants.LOG_NAME})"},
        "policy_paths": {"paths": list(autonomy.POLICY_PATHS), "cap": "pr",
                         "rule": "A PR touching the merge policy, or the code that judges agents' work, never reaches "
                                 "merge: a person merges it.",
                         "source": "auditor/protected_paths.py: MERGE_POLICY, JUDGES"},
        "merge_caps": [
            {"when": "The PR can't be read from GitHub (treated as sensitive)", "cap": "pr",
             "source": "auditor/autonomy.py: decide_pr"},
            {"when": "No validate_patch run (with an agent token) resolved packs on this exact diff", "cap": "pr",
             "source": "auditor/autonomy.py: decide_pr; auditor/merge_trust.py"},
            {"when": "The PR is a draft", "cap": "pr", "source": "auditor/autonomy.py: decide_pr"},
        ],
    }


_CREDENTIAL_TEXT = {
    "none": "not set, so nothing merges",
    "static_token": "a static token",
    "app": "a GitHub App: the route mints an installation token per merge, scoped to that one repo",
    "misconfigured": "misconfigured, so nothing merges",
}


def _merge_credential() -> dict[str, Any]:
    """Which merge credential is configured, from the settings alone: nothing is minted and no secret is read."""
    from auditor import github_auth, merge_app

    cred = github_auth.merge_credential()
    identity = os.getenv(github_auth.MERGE_IDENTITY_ENV, "").strip()
    return {"kind": cred.kind, "set": cred.kind in (github_auth.STATIC, github_auth.APP),
            "text": _CREDENTIAL_TEXT[cred.kind], "problem": cred.problem or None,
            "setting": ", ".join(cred.settings) if cred.settings else
            f"{github_auth.MERGE_TOKEN_ENV} or {merge_app.APP_ID_ENV} + {merge_app.APP_KEY_FILE_ENV}",
            "permissions": dict(merge_app.PERMISSIONS) if cred.kind == github_auth.APP else None,
            "identity": identity or ("derived from the App's slug (GET /app)" if cred.kind == github_auth.APP
                                     else None),
            "rule": "One credential, never a mix and never the read token: the static token or the GitHub App. Both "
                    "set, or the App half-set, refuses every merge. Check the App with `ai-audit merge-enforcement "
                    "credential`.",
            "source": "auditor/github_auth.py: merge_credential; auditor/merge_app.py"}


def _merge_route() -> dict[str, Any]:
    from auditor import server_merge

    return {"route": "POST /audit/autonomy/merge",
            "conditions": [{"code": c, "rule": r, "source": "auditor/server_merge.py: CONDITIONS"}
                           for c, r in server_merge.CONDITIONS.items()],
            "credential": _merge_credential(),
            "method": server_merge.MERGE_METHOD, "base": server_merge.BASE_BRANCH,
            "rule": "The server merges an agent's PR itself, with its own GitHub identity, only when every condition "
                    "holds at call time on the PR's current head; the merge is pinned to that head. In a repo the landing "
                    "queue takes by rank (config/landing_queue.yaml) it hands the PR to the queue, which asks the same "
                    "conditions again before it lands. Every call is "
                    "logged, merged or refused. GET /audit/autonomy/decide answers ahead of time in its route block "
                    "(would_merge, the grant that applies, the refusal codes), by the same steps without merging; "
                    "the conditions read on GitHub with the merge identity are listed there as not checked.",
            "not_previewed": sorted(server_merge.NOT_PREVIEWED),
            "source": "auditor/server_merge.py"}


def _tag_route(cfg: Any, path: str) -> dict[str, Any]:
    from auditor import server_tag, tag_grants

    shared = [c for c in server_tag.CONDITIONS if not any(c in codes for codes in server_tag.LEVEL_CODES.values())]
    return {"route": "POST /audit/autonomy/tag", "decide": "GET /audit/autonomy/tag/decide",
            "levels": list(tag_grants.LEVELS),
            "conditions": [{"code": c, "rule": r, "levels": [lv for lv, codes in server_tag.LEVEL_CODES.items()
                                                             if c in codes] or (["every level"] if c in shared else []),
                            "source": "auditor/server_tag.py: CONDITIONS"}
                           for c, r in server_tag.CONDITIONS.items()],
            "rc_age_nights": cfg.tag_rc_age_nights, "next_version": dict(cfg.tag_next_version),
            "trust_max_age_hours": cfg.tag_trust_max_age_hours,
            "rule": "Three levels above merge, per repo: nightly tags dev's tip nightly-YYYY-MM-DD (UTC), rc tags an "
                    "aged nightly vX.Y.Z-rc.N, release tags vX.Y.Z on main's merge commit after a person merged the "
                    "dev to main PR. A person grants each level with a reason and an expiry; a level includes those "
                    "below it. Every condition is read from the forge and the server's records at the moment of the "
                    "tag, never from the caller. The server never grants itself a level, and nothing here merges.",
            "source": f"auditor/server_tag.py; {path}: tag"}


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, float) and math.isfinite(value))


def gates(output_dir: str | Path) -> dict[str, Any]:
    from auditor import suspension, trust_eval

    try:
        latest = json.loads((Path(output_dir) / trust_eval.REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        latest = None
    # A valid JSON list or string is truthy but has no .get; treat it as no report, same as a missing file.
    if not isinstance(latest, dict):
        latest = None
    raw_gates = (latest or {}).get("gates")
    measured = {g.get("id"): g for g in raw_gates if isinstance(g, dict)} if isinstance(raw_gates, list) else {}
    rows = []
    for g in trust_eval.build_gates(None, None):  # the definitions: ids, thresholds and minimum samples
        info = g.id in trust_eval.INFORMATIONAL
        m = measured.get(g.id) or {}
        suspends = bool(suspension.zero_tolerance_breaches(
            {"gates": [{"id": g.id, "op": g.op, "threshold": g.threshold, "status": "fail", "informational": info}]}))
        # Absent from the latest report, or present with no status: not a measurement. A null status is
        # falsy, so a consumer can read it as acceptable; insufficient is never a pass.
        recorded = m.get("status") if m else None
        # Only a recorded verdict on a sample at or above the gate's minimum whose numeric value agrees
        # with the gate definition stands. A stale, hand-edited or lax report can say pass with n below
        # min_n, no numeric value, or a value outside the threshold; the rule says that is insufficient.
        n = m.get("n")
        value = m.get("value")
        sampled = _is_finite_number(n) and n >= g.min_n
        if _is_finite_number(value):
            ok = value <= g.threshold if g.op == "<=" else value >= g.threshold
            derived = "pass" if ok else "fail"
        else:
            derived = None
        status = recorded if recorded in ("pass", "fail") and sampled and derived == recorded else "insufficient"
        rows.append({"id": g.id, "component": g.component, "issue": g.issue, "description": g.description,
                     "op": g.op, "threshold": g.threshold, "min_n": g.min_n, "informational": info,
                     "suspends_on_fail": suspends, "status": status,
                     "value": m.get("value"), "n": m.get("n"), "note": m.get("note", ""),
                     "source": "auditor/trust_eval.py: build_gates"})
    return {"evaluated_at": (latest or {}).get("at"), "gates": rows,
            "rule": "A gate below its minimum sample, or with no measurement in the latest report, is insufficient, "
                    "never a pass. A failed gate whose target is perfect (<= 0% or >= 100%) and that isn't "
                    "informational suspends all autonomy.",
            "source": f"auditor/trust_eval.py: build_gates; latest {trust_eval.REPORT_NAME}"}


def _units(output_dir: str | Path) -> dict[str, Any]:
    """Every unit's state from the last refresh (``autonomy.json``), and the harm candidates waiting for a person."""
    from auditor import autonomy, harm_labels

    state = autonomy.load_state(output_dir)
    rows = []
    for key, u in sorted((state.get("units") or {}).items()):
        if not isinstance(u, dict):
            continue
        e: dict[str, Any] = u["effectiveness"] if isinstance(u.get("effectiveness"), dict) else {}
        rows.append({"unit": key, "agent": u.get("agent"), "tier": u.get("tier"), "rank": u.get("rank"),
                     "earned": u.get("earned"), "eligible_for": u.get("eligible_for"),
                     "provisional": u.get("provisional"), "reason": u.get("reason"),
                     "run": u.get("run"), "n": u.get("n"), "harms": u.get("harms"), "last_harm": u.get("last_harm"),
                     "candidates": len(u.get("candidates") or []), "unproven": u.get("unproven"),
                     "pending": u.get("pending"), "verdict": e.get("verdict"), "came_back": e.get("came_back"),
                     "packs": e.get("packs"), "rate": e.get("rate"), "lower": e.get("lower"), "upper": e.get("upper"),
                     "tolerance": e.get("tolerance"),
                     "prior": (u.get("prior") or {}).get("text") if isinstance(u.get("prior"), dict) else None})
    waiting = harm_labels.pending(output_dir)
    return {"refreshed_at": state.get("generated_at"), "units": rows,
            "pending_harm_candidates": len(waiting),
            "pending_harm_candidates_verified": sum(1 for c in waiting if c.get("counts")),
            "label_page": "/ui/harm-labels",
            "source": f"auditor/autonomy.py: refresh ({autonomy.STATE_NAME}); auditor/harm_labels.py: pending"}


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
            "harm": _harm(cfg, path),
            "effectiveness": _effectiveness(cfg, path),
            "evidence_kinds": _evidence(),
            "settings": _settings(cfg, path),
        },
        "earned": _earning(cfg, path),
        "state": _units(output_dir),
        "unlocks": {"ranks": _ranks(cfg), "tokens": _tokens(), "model_tiers": _model_tiers(),
                    "merge_route": _merge_route(), "tag_route": _tag_route(cfg, path)},
        "overrides": _overrides(cfg, path, output_dir),
        "gates": gates(output_dir),
    }
