"""Where each agent stands (#546 task 8): rank per agent and tier, the run toward the next rank, what broke the last
one, what the rank unlocks, the unverified prior, the cost beside it and the merge route's recent answers.

``GET /audit/trust/ranks.json`` (``?agent=&tier=``), ``ai-audit trust status [--agent --tier]`` and the ranks section
of ``/ui/trust`` all read :func:`build`, so a person, an agent and a script get one answer. The policy (what defines
trust, how it is earned, what it unlocks) is ``auditor/trust_policy.py``; this is the state.

Nothing here works out a rank. The rank and its reason are what :func:`autonomy.decide` answers for a change in that
tier alone (any repo, no class, no sensitive path): the nightly state (``autonomy.json``) under the live config's
ceiling and overrides and the live suspensions, the same call the conductor makes. What still stands between a unit
and ``merge`` is :func:`autonomy.promotion_needs`, the list ``_place`` promotes on. The run, the PRs still maturing,
the waiting harm candidates, the effectiveness counts and bounds and the prior are the state's own fields. A grant is
matched by :func:`merge_grants.covering`; what a rank permits is ``trust_policy.RANK_PERMITS``; a refusal code's words
are ``server_merge.CONDITIONS``. The page only formats.

Cost is read from the stored cost-efficiency report (``auditor/cost_efficiency.py``, ``efficiency_by_agent``) and
shown beside a unit as efficiency: it never moves a rank (nothing in autonomy imports this module or that one).

Read-only: it writes nothing and calls nothing on GitHub (the merge log, the reconciliation and the reports are
local files), so its cost doesn't grow with the number of units beyond reading those files.

**Tagging** (#608): :func:`build`'s ``tagging`` block holds what needs no GitHub read: the levels, each with what it
tags and its conditions in words (``server_tag.LEVEL_TAGS``, ``LEVEL_CODES`` and ``CONDITIONS``), the live tag grants,
the last tags the server made (``server_tags.jsonl``) and the last nightly step (``tag_nightly.json``). What the next
tag at each level would do reads the forge (``server_tag.decide``, a few calls per level), so it is
:func:`tag_forecast`, served apart (``GET /audit/trust/tagging.json``, cached) for the page to load after the rest.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

RECENT = 5  # merge-route answers per unit
RECENT_TAGS = 10  # tags the server made, newest first
FORECAST_THREADS = 6  # tag levels asked about at once (GitHub reads)
TAGGING_JSON = "/audit/trust/tagging.json"
COST_NOTE = "efficiency, never moves a rank"
COMPARISONS_JSON = "/audit/trust/comparisons.json"
COMPARISONS_PAGE = "/ui/trust/comparisons"
HARM_LABEL_PAGE = "/ui/harm-labels"
# Who merged a PR outside the route, by the reconciliation's category (``merge_enforcement.CATEGORY_MEANING``).
PERSON_CATEGORIES = ("owner", "person_or_unattributed", "other", "identity_unlogged", "unread")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rank_index(rank: str) -> int:
    from auditor import autonomy

    return autonomy.RANKS.index(rank) if autonomy.is_rank(rank) else 0


def _agent(agent: str) -> str:
    from auditor import autonomy

    return autonomy._agent(agent)


def _agents(state_units: Mapping[str, Any], cfg: Any, grants: list[dict[str, Any]], suspensions: list[dict[str, Any]],
            merges: list[dict[str, Any]]) -> list[str]:
    """Every agent with a unit in the state, a grant, a pin, a suspension, a predecessor line or a merge-route
    answer of its own (``*`` names no agent)."""
    from auditor import autonomy

    found = {str(u.get("agent")) for u in state_units.values() if isinstance(u, dict) and u.get("agent")}
    found |= {str(g["agent"]) for g in grants if g.get("agent")}
    found |= {str(o["agent"]) for o in cfg.overrides}
    found |= {str(s["agent"]) for s in suspensions if s.get("agent")}
    found |= set(cfg.predecessors) | set(cfg.predecessors.values())
    found |= {str(r.get("unit") or "").rsplit("/", 1)[0] for r in merges}  # the rows are shown by unit
    return sorted(_agent(a) for a in found if a and a != autonomy.ANY)


def _grant_view(g: Mapping[str, Any], repos: list[str]) -> dict[str, Any]:
    return {"id": g.get("id"), "agent": g.get("agent"), "repos": repos, "tier_ceiling": g.get("tier_ceiling"),
            "reason": g.get("reason"), "by": g.get("by"), "at": g.get("at"), "expires": g.get("expires")}


def _grants(agent: str, tier: str, live: list[dict[str, Any]], out: Path, now: datetime) -> list[dict[str, Any]]:
    """The live grants that cover *agent* in *tier*, each with the repos it covers there
    (``merge_grants.covering``, the merge route's own match)."""
    from auditor import merge_grants

    got: dict[str, dict[str, Any]] = {}
    for g in live:
        for repo in g.get("repos") or []:
            hit = merge_grants.covering(agent, str(repo), tier, output_dir=out, now=now)
            if hit is not None:
                got.setdefault(str(hit["id"]), _grant_view(hit, []))["repos"].append(str(repo))
    for v in got.values():
        v["repos"] = sorted(set(v["repos"]))
    return list(got.values())


def _last_harm(lh: Any, labels: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    """The state's ``last_harm`` with, for a harm label, who labelled it and when (``harm_labels.load``)."""
    if not isinstance(lh, dict):
        return None
    out = dict(lh)
    out.setdefault("kind", "revert" if str(lh.get("why") or "").startswith("reverted") else "harm_label")
    cid = out.get("candidate")
    lab = labels.get(str(cid)) if cid else None
    if lab:
        out.update(labelled_by=lab.get("by"), labelled_at=lab.get("at"), note=lab.get("note"))
    return out


def _effectiveness(u: Mapping[str, Any], tier: str, cfg: Any, now: datetime) -> dict[str, Any]:
    """The state's effectiveness verdict, or, for a unit with none, :func:`autonomy.effectiveness` over no packs."""
    from auditor import autonomy

    e = u.get("effectiveness")
    if isinstance(e, dict) and "verdict" in e:
        return dict(e)
    return autonomy.effectiveness([], tier, cfg, now)  # type: ignore[arg-type]


def _next(rank: str, u: Mapping[str, Any], eff: Mapping[str, Any], cfg: Any, agent: str, tier: str,
          pinned: Mapping[str, Any] | None, suspended: Mapping[str, Any] | None) -> dict[str, Any]:
    """The next rank and what still stands before it. Toward ``merge``: :func:`autonomy.promotion_needs` on the
    state's run, candidates and verdict, then the ceiling. Toward ``pr`` from ``report``: the override or the
    suspension that holds it there: a person lifts it, and an automatic one also lifts itself once its gates pass."""
    from auditor import autonomy

    n = int(u["n"]) if "n" in u else cfg.earn[tier]
    run = int(u.get("run") or 0)
    if rank == "merge":
        return {"rank": None, "needs": [], "keeps": "holds merge until a harm event or an effectiveness verdict "
                                                    "above the tolerance (a lower bound over it)",
                "progress": {"run": run, "n": n, "fraction": 1.0}}
    if rank == "report":
        held = (f"suspension {suspended.get('id')}: {suspended.get('reason')}" if suspended
                else f"the override pinning it: {pinned.get('reason')}" if pinned else "its rank")
        auto = suspended is not None and str(suspended.get("by", "")).startswith("auto:")
        gates = list((suspended or {}).get("gates") or [])
        if not auto:
            lift = f"a person lifts {held}"
        elif gates:  # an auto suspension that names no gate must not render as "the night  pass"
            lift = (f"{held}. It lifts by itself the night {', '.join(gates)} {'passes' if len(gates) == 1 else 'pass'} "
                    "on a fresh run, or a person lifts it")
        else:
            lift = f"{held}. It lifts by itself once the gates pass on a fresh run, or a person lifts it"
        return {"rank": "pr", "needs": [{"code": "lifted", "text": lift}],
                "progress": {"run": run, "n": n, "fraction": min(1.0, run / n) if n else 1.0}}
    needs: list[dict[str, Any]]
    if agent == autonomy.UNKNOWN_AGENT:
        needs = [{"code": "unknown_agent", "text": autonomy.UNKNOWN_REASON}]
    else:
        needs = autonomy.promotion_needs(n, run, len(u.get("candidates") or []), eff)
    if pinned:
        needs.append({"code": "pinned", "text": f"a person removes the override pinning it at {pinned['rank']}: "
                                                f"{pinned['reason']}"})
    if _rank_index(cfg.ceiling) < _rank_index("merge"):
        needs.append({"code": "ceiling", "text": f"the ceiling is {cfg.ceiling}: until a person raises it by their own "
                                                 "commit, a record that earns merge is shown as eligible, not granted"})
    return {"rank": "merge", "needs": needs, "progress": {"run": run, "n": n, "fraction": min(1.0, run / n) if n else 1.0}}


def _unlocks(decision: Any, grants: list[dict[str, Any]], cfg: Any) -> dict[str, Any]:
    """What the rank lets the unit do now, in the policy page's words, and what a live grant adds."""
    from auditor import trust_policy

    lines = [f"{decision.rank}: {trust_policy.RANK_PERMITS.get(decision.rank, '')}"]
    if decision.may_open_pr:
        lines.append("A sensitive change (the sensitive list, a security pack) or one touching the merge policy "
                     "itself is opened for a person to merge at every rank.")
    for g in grants:
        applies = decision.rank == "pr"
        lines.append(
            f"Grant {g['id']} (given by {g['by']}, expires {g['expires']}): the merge route may merge this agent's "
            f"PRs in {', '.join(g['repos'])}" + (f", tiers up to {g['tier_ceiling']}" if g.get("tier_ceiling") else "")
            + ", when CI is green and the repo's CI is a merge signal; never a sensitive change or a policy path. "
            + ("It applies now (the rank is pr)." if applies else
               f"It doesn't apply now: a grant lifts pr only, and the rank is {decision.rank}."))
    return {"may_open_pr": decision.may_open_pr, "may_merge": decision.may_merge,
            "route_may_merge_by_grant": bool(grants) and decision.rank == "pr", "lines": lines}


def _cost(rows: list[dict[str, Any]] | None, agent: str, tier: str) -> list[dict[str, Any]]:
    keep = ("action_type", "model", "n", "resolved", "correct_verdict", "nothing", "usd", "priced",
            "usd_per_success", "usd_per_success_interval", "tokens_in", "tokens_out", "tokens_per_success",
            "usd_estimate", "estimated", "estimate_per_success")
    from auditor import cost_efficiency

    return [{**{k: r.get(k) for k in keep}, "is_estimate": r.get("action_type") == cost_efficiency.INTERACTIVE}
            for r in rows or [] if _agent(str(r.get("agent") or "")) == agent and r.get("tier") == tier]


def _route_rows(log: list[dict[str, Any]], grants_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, list[dict]]:
    """The merge route's answers by unit (``server_merges.jsonl``), newest first: who, the outcome and each refusal
    code in words (``server_merge.CONDITIONS``)."""
    from auditor import server_merge

    out: dict[str, list[dict[str, Any]]] = {}
    for r in reversed(log):
        unit = str(r.get("unit") or "")
        if not unit:
            continue
        g = grants_by_id.get(str(r.get("grant") or "").split(",")[0]) if r.get("grant") else None
        if r.get("outcome") == "merged":
            who = ("the merge route, with the server's merge identity, on "
                   + (f"grant {r['grant']}" + (f" given by {g.get('by')}" if g else "") if r.get("grant")
                      else f"the agent's own rank ({r.get('rank')})"))
        elif r.get("outcome") == "queued":
            who = f"asked by {r.get('agent')}; handed to the landing queue"
        else:
            who = f"asked by {r.get('agent') or 'a caller with no agent token'}; nothing merged"
        out.setdefault(unit, []).append({
            "at": r.get("at"), "repo": r.get("repo"), "pr": r.get("pr"), "outcome": r.get("outcome"),
            "who": who, "grant": r.get("grant"), "merge_sha": r.get("merge_sha"),
            "codes": [{"code": c, "text": server_merge.CONDITIONS.get(str(c), str(c))} for c in r.get("codes") or []],
            "reasons": list(r.get("reasons") or [])[:3], "source": "server_merges.jsonl"})
    return out


def _person_rows(recon: Mapping[str, Any], unit_of_url: Mapping[str, str]) -> dict[str, list[dict[str, Any]]]:
    """Merges into dev outside the route (the nightly reconciliation, ``merge_enforcement``), by the unit the trust
    report credits the PR to."""
    from auditor import merge_enforcement

    out: dict[str, list[dict[str, Any]]] = {}
    for name, rep in (recon.get("repos") or {}).items():
        for m in (rep or {}).get("outside_route") or []:
            unit = unit_of_url.get(str(m.get("url") or ""))
            if not unit or m.get("category") not in PERSON_CATEGORIES:
                continue
            by = m.get("merged_by")
            out.setdefault(unit, []).append({
                "at": m.get("merged_at"), "repo": name, "pr": m.get("pr"), "url": m.get("url"), "outcome": "merged",
                "who": (f"{by} on GitHub, outside the route: " if by else "")
                + merge_enforcement.CATEGORY_MEANING.get(str(m.get("category")), str(m.get("category")))
                + (f"; {merge_enforcement.UNPROVEN_WHY}" if m.get("route_call_errored") else ""),
                "codes": [], "reasons": [], "source": merge_enforcement.REPORT_NAME})
    return out


def _unit_of_url(report: Mapping[str, Any]) -> dict[str, str]:
    return {str(pr.get("url")): key for key, u in (report.get("by_unit") or {}).items() if isinstance(u, dict)
            for pr in u.get("prs") or [] if isinstance(pr, dict) and pr.get("url")}


def build(output_dir: str | Path, *, agent: str = "", tier: str = "", now: datetime | None = None,
          cfg: Any = None) -> dict[str, Any]:
    """Every agent × tier cell (only *agent*'s and *tier*'s when given). Raises ValueError for an invalid autonomy
    config, as every caller of it would, or an unknown tier."""
    from auditor import (autonomy, cost_efficiency, harm_labels, merge_enforcement, merge_grants, profile, risk,
                         server_merge, suspension)

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    cfg = cfg or autonomy.load_config()
    if tier and not risk.is_tier(tier):
        raise ValueError(f"tier {tier!r} is not one of {risk.TIERS}")
    state = autonomy.load_state(out)
    units: dict[str, Any] = {k: v for k, v in (state.get("units") or {}).items() if isinstance(v, dict)}
    live = merge_grants.live(out, now=now)
    active = suspension.active(out)
    log = server_merge.read_log(out)
    labels = harm_labels.load(out)
    grants_by_id = {str(r.get("id")): r for r in merge_grants._read(out) if r.get("action") == "grant"}
    cost_rep = cost_efficiency.load_report(out) or {}
    cost_rows = cost_rep.get("efficiency_by_agent")
    trust = _read_json(out / autonomy.TRUST_REPORT_NAME)
    recent: dict[str, list[dict[str, Any]]] = {}
    for src in (_route_rows(log, grants_by_id),
                _person_rows(merge_enforcement.load_reconciliation(out) or {}, _unit_of_url(trust))):
        for k, rows in src.items():
            recent.setdefault(k, []).extend(rows)

    agents = _agents(units, cfg, live, active, log)
    if agent:
        agents = [a for a in agents if a == _agent(agent)] or [_agent(agent)]
    tiers = [tier] if tier else list(risk.TIERS)
    cells = []
    for ag in agents:
        for t in tiers:
            cells.append(_cell(ag, t, units, cfg, out, now, live, active, labels, cost_rows, recent))
    return {
        "generated_at": now.isoformat(timespec="seconds"), "refreshed_at": state.get("generated_at"),
        "state_has_ranks": bool(units) or "scopes" not in state,
        "profile": profile.name() or None,
        "policy": {"default": cfg.default, "floor": cfg.floor, "ceiling": cfg.ceiling, "mature_days": cfg.mature_days,
                   "earn": dict(cfg.earn), "effectiveness": {
                       "signal": cfg.effectiveness_signal, "window": cfg.effectiveness_window,
                       "min_sample": cfg.effectiveness_min_sample, "tolerance": dict(cfg.effectiveness_tolerance)},
                   "page": "/ui/trust/policy"},
        "ranks": list(autonomy.RANKS), "tiers": tiers, "agents": agents, "units": cells,
        "grants_live": len(live), "suspensions_active": len(active),
        "cost": {"generated_at": cost_rep.get("generated_at"), "window_days": cost_rep.get("window_days"),
                 "by_agent": cost_rows is not None, "note": COST_NOTE, "page": "/ui/cost",
                 "missing": None if cost_rows is not None else (
                     "the stored cost report has no per-agent rows yet (it predates them, or none was built): the "
                     "nightly refresh adds them, or POST /audit/cost-efficiency/refresh")},
        "comparisons": {"json": COMPARISONS_JSON, "page": COMPARISONS_PAGE},
        "tagging": tagging(out, now),
        "harm_label_page": HARM_LABEL_PAGE,
        "source": "auditor/trust_status.py: build (autonomy.decide, autonomy.promotion_needs, autonomy.json, "
                  "merge_grants, suspension, server_merges.jsonl, merge_reconciliation.json, cost_efficiency.json)",
    }


def tagging(out: Path, now: datetime) -> dict[str, Any]:
    """The tag levels and their conditions in the code's own words, the live tag grants, the last tags the server made
    and the last nightly step. Local files only: nothing on GitHub (that is :func:`tag_forecast`)."""
    from auditor import server_tag, tag_grants

    shared = [c for c in server_tag.CONDITIONS if not any(c in codes for codes in server_tag.LEVEL_CODES.values())]
    levels = [{"level": lv, "tags": server_tag.LEVEL_TAGS[lv],
               "requires": [{"code": c, "text": server_tag.CONDITIONS[c]} for c in server_tag.LEVEL_CODES[lv]],
               "includes": list(tag_grants.LEVELS[:i])}
              for i, lv in enumerate(tag_grants.LEVELS)]
    grants = [{k: g.get(k) for k in ("id", "repo", "level", "by", "reason", "at", "expires")}
              for g in tag_grants.live(out, now=now)]
    made = [{k: r.get(k) for k in ("at", "repo", "level", "tag", "sha", "caller", "grant")}
            for r in reversed(server_tag.read_log(out)) if r.get("outcome") == "tagged"][:RECENT_TAGS]
    last = _read_json(out / server_tag.NIGHTLY_REPORT) or None
    return {"levels": levels,
            "every_level": [{"code": c, "text": server_tag.CONDITIONS[c]} for c in shared],
            "grants": grants, "recent": made, "nightly": last, "forecast": TAGGING_JSON,
            "source": "auditor/server_tag.py (LEVEL_TAGS, LEVEL_CODES, CONDITIONS, server_tags.jsonl, "
                      "tag_nightly.json); auditor/tag_grants.py: live"}


def tag_forecast(output_dir: str | Path, *, now: datetime | None = None, **kw: Any) -> dict[str, Any]:
    """For each repo with a live tag grant, what the tag route would do at each level now, or why not
    (``server_tag.decide``, the route's own steps; it reads the forge with the read token and creates nothing). A
    level above the repo's grant answers ``no_grant`` without a forge read."""
    from auditor import server_tag, tag_grants

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    grants = tag_grants.live(out, now=now)
    names = sorted({str(g["repo"]) for g in grants})
    asks = [(repo, lv) for repo in names for lv in tag_grants.LEVELS]

    def ask(a: tuple[str, str]) -> dict[str, Any]:
        d = server_tag.decide(a[0], a[1], output_dir=out, now=now, **kw)
        return {"level": a[1], "would_tag": d["would_tag"], "tag": d.get("tag"), "sha": d.get("sha"),
                "text": d["text"], "harm": (d.get("facts") or {}).get("harm"),
                # what this answer left to the act, besides NOT_PREVIEWED: a stale trust report (#825)
                "not_checked": {k: v for k, v in (d.get("not_checked") or {}).items()
                                if k not in server_tag.NOT_PREVIEWED},
                "codes": [{"code": c, "text": server_tag.CONDITIONS.get(c, c)} for c in d["codes"]],
                "reasons": list(d["reasons"])}

    # Each answer is seconds of waiting on GitHub, one call after another, and no answer needs another's: asked at once.
    with ThreadPoolExecutor(max_workers=FORECAST_THREADS) as pool:
        rows = dict(zip(asks, pool.map(ask, asks), strict=True))
    repos = [{"repo": repo, "granted": server_tag.levels_for(grants, repo),
              "levels": [rows[repo, lv] for lv in tag_grants.LEVELS]} for repo in names]
    return {"generated_at": now.isoformat(timespec="seconds"), "repos": repos,
            "not_checked": dict(server_tag.NOT_PREVIEWED),
            "source": "auditor/server_tag.py: decide, per live tag grant's repo and level"}


def _cell(agent: str, tier: str, units: Mapping[str, Any], cfg: Any, out: Path, now: datetime,
          live: list[dict[str, Any]], active: list[dict[str, Any]], labels: Mapping[str, Mapping[str, Any]],
          cost_rows: list[dict[str, Any]] | None, recent: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    from auditor import autonomy, suspension

    key = autonomy.unit_key(agent, tier)
    u: Mapping[str, Any] = units.get(key) or {}
    d = autonomy.decide("", agent=agent, tier=tier, output_dir=out, cfg=cfg)  # type: ignore[arg-type]
    pinned = autonomy._override(cfg, agent, tier)
    repo_pins = [dict(o) for o in cfg.overrides if o["repo"] != autonomy.ANY and o["agent"] in (agent, autonomy.ANY)
                 and o["tier"] in (tier, autonomy.ANY)]
    # agent ids compare canonically, as suspension.covering (and so decide) compares them
    want = suspension._agent(agent)
    def suspension_agent(s: Mapping[str, Any]) -> str:
        return suspension._agent(str(s.get("agent") or autonomy.ANY))
    sus = [s for s in active if suspension_agent(s) in (want, autonomy.ANY)]
    everywhere = next((s for s in sus if s.get("repo", autonomy.ANY) == autonomy.ANY
                       and s.get("finding_class", autonomy.ANY) == autonomy.ANY), None)
    grants = _grants(agent, tier, live, out, now)
    eff = _effectiveness(u, tier, cfg, now)
    rows = sorted(recent.get(key) or [], key=lambda r: str(r.get("at") or ""), reverse=True)[:RECENT]
    history = bool(u) or bool(grants) or bool(rows) or bool(repo_pins) or pinned is not None \
        or any(suspension_agent(s) == want for s in sus)
    maturing = list(u.get("maturing") or [])
    cands = list(u.get("candidates") or [])
    prior = u.get("prior") if isinstance(u.get("prior"), dict) else None
    # the state's own threshold when it stored one (0 included), else the tier's; to_go comes from the same two numbers
    n = int(u["n"]) if "n" in u else cfg.earn[tier]
    return {
        "unit": key, "agent": agent, "tier": tier, "history": history, "in_state": bool(u),
        "rank": d.rank, "reason": d.reason, "since": u.get("since"),
        "decide": d.as_dict(),
        "badges": {"provisional": bool(d.provisional), "inherited_from": u.get("inherited_from"),
                   "eligible_for": d.eligible_for, "earned": u.get("earned"),
                   "pinned": dict(pinned) if pinned else None, "repo_pins": repo_pins,
                   "suspended": [{k: s.get(k) for k in ("id", "repo", "finding_class", "agent", "reason", "by", "at")}
                                 for s in sus],
                   "suspended_everywhere": everywhere is not None,
                   "grants": grants},
        "next": _next(d.rank, u, eff, cfg, agent, tier, pinned, everywhere),
        "run": {"run": int(u.get("run") or 0), "n": n,
                "to_go": int(u["to_go"]) if "to_go" in u else max(0, n - int(u.get("run") or 0)),
                "prs": int(u.get("prs") or 0),
                "harms": int(u.get("harms") or 0), "unproven": int(u.get("unproven") or 0),
                "not_counted": int(u.get("not_counted") or 0), "fixed_forward": int(u.get("fixed_forward") or 0),
                "bounds_harm_below": u.get("run_bounds_harm_below"),
                "maturing": {"count": int(u.get("pending") or 0), "prs": maturing,
                             "oldest_matures_at": min((str(m.get("matures_at")) for m in maturing
                                                       if m.get("matures_at")), default=None),
                             "listed": "maturing" in u, "mature_days": cfg.mature_days},
                "candidates": {"count": len(cands), "ids": cands[:20], "page": HARM_LABEL_PAGE}},
        "effectiveness": {**eff, "sample_fraction": min(1.0, int(eff.get("packs") or 0) / int(eff["min_sample"]))
                          if eff.get("min_sample") else 1.0},
        "last_harm": _last_harm(u.get("last_harm"), labels),
        "unlocks": _unlocks(d, grants, cfg),
        "prior": prior,
        "cost": {"rows": _cost(cost_rows, agent, tier), "note": COST_NOTE},
        "recent": rows,
        "by_repo": dict(u.get("by_repo") or {}), "by_class": dict(u.get("by_class") or {}),
    }


def text(doc: Mapping[str, Any], *, only_history: bool = True,
         forecast: Mapping[str, Any] | None = None) -> Iterable[str]:
    """The document as lines for the CLI (``ai-audit trust status``), with *forecast* (:func:`tag_forecast`)."""
    p = doc["policy"]
    yield (f"ceiling {p['ceiling']}; merge needs a harm run of "
           + ", ".join(f"{t} {n}" for t, n in p["earn"].items())
           + " and an effectiveness upper bound below the tolerance ("
           + ", ".join(f"{t} {v:.0%}" for t, v in p["effectiveness"]["tolerance"].items())
           + f") on {p['effectiveness']['min_sample']}+ packs. State refreshed {doc.get('refreshed_at') or 'never'}"
           + ("" if doc.get("state_has_ranks") else " (from before ranks: the nightly refresh writes the first)") + ".")
    shown = 0
    for c in doc["units"]:
        b = c["badges"]
        marked = b["provisional"] or b["pinned"] or b["suspended"] or b["grants"]
        if only_history and not c["history"] and not marked:
            continue
        shown += 1
        marks = [m for m, on in (("provisional", b["provisional"]), ("pinned", b["pinned"]),
                                 ("suspended", b["suspended"]), ("granted", b["grants"])) if on]
        r = c["run"]
        yield f"{c['unit']}: {c['rank']}" + (f" [{', '.join(marks)}]" if marks else "")
        yield f"    why: {c['reason']}"
        nx = c["next"]
        if nx["rank"]:
            yield f"    toward {nx['rank']}: " + ("; ".join(x["text"] for x in nx["needs"]) or "nothing left")
        e = c["effectiveness"]
        yield (f"    harm run {r['run']}/{r['n']}, maturing {r['maturing']['count']}"
               + (f" (oldest matures {r['maturing']['oldest_matures_at']})" if r["maturing"]["oldest_matures_at"]
                  else "")
               + f", waiting labels {r['candidates']['count']}; effectiveness {e.get('verdict')} "
                 f"{e.get('came_back')}/{e.get('packs')} [{e.get('lower', 0):.1%}-{e.get('upper', 1):.1%} vs "
                 f"{e.get('tolerance', 0):.0%}]")
        if c["last_harm"]:
            lh = c["last_harm"]
            yield f"    last broken by {lh.get('pr')} ({lh.get('kind')}): {lh.get('why')}"
        for g in b["grants"]:
            yield f"    grant {g['id']} by {g['by']} until {g['expires']}: {', '.join(g['repos'])}"
        if c["prior"]:
            yield f"    prior (doesn't count): {c['prior'].get('text')}"
        for row in c["cost"]["rows"]:
            usd = row["usd_per_success"] if not row["is_estimate"] else row["estimate_per_success"]
            yield (f"    cost ({COST_NOTE}): {row['action_type']} {row['model']}: n {row['n']}, resolved "
                   f"{row['resolved']}, $/success {usd if usd is not None else '-'}"
                   + (" (estimated)" if row["is_estimate"] else ""))
        for row in c["recent"]:
            codes = ", ".join(x["code"] for x in row["codes"])
            yield f"    {row['at']} {row['repo']}#{row['pr']} {row['outcome']}" + (f" ({codes})" if codes else "") \
                + f": {row['who']}"
    if not shown:
        yield "No unit has a history, a grant, a pin or a suspension yet."
    yield from tagging_text(doc.get("tagging") or {}, forecast)


def tagging_text(t: Mapping[str, Any], forecast: Mapping[str, Any] | None = None) -> Iterable[str]:
    """The tagging block (and, when given, :func:`tag_forecast`) as lines for the CLI."""
    if not t:
        return
    yield "Tagging (#608): a person grants each level per repo; a level includes those below it."
    for lv in t["levels"]:
        yield f"  {lv['level']}: tags {lv['tags']}"
        for c in lv["requires"]:
            yield f"      {c['code']}: {c['text']}"
    yield "  every level: " + "; ".join(c["code"] for c in t["every_level"])
    for g in t["grants"]:
        yield f"  grant {g['id']}: {g['repo']} up to {g['level']}, by {g['by']}, until {g['expires']}"
    if not t["grants"]:
        yield "  no live tag grant: the server tags nothing"
    for r in t["recent"]:
        yield f"  tagged {r['repo']} {r['tag']} on {str(r.get('sha') or '')[:12]} at {r['at']} ({r['level']}, " \
              f"asked by {r.get('caller') or 'unknown'})"
    n = t.get("nightly")
    if n:
        yield f"  last nightly step {n.get('at')}{' (dry run)' if n.get('dry_run') else ''}: " + (
            n.get("note") or ", ".join(f"{k} {v}" for k, v in (n.get("counts") or {}).items()))
    for repo in (forecast or {}).get("repos") or []:
        for row in repo["levels"]:
            yield f"  next {repo['repo']} {row['level']}: {row['text']}"
