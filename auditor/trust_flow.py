"""Which packs went to which agents, and who would merge their fixes now: the graph at ``/ui/trust/flow``.

``GET /audit/trust/flow.json`` reads :func:`build`. Two things meet in it, and they are from different times:

- **What happened**: the packs each agent claimed in the stored action record's window (``usage_store``, the last 7
  days as of its ``generated_at``), and how each ended for that agent. A pack counts once per agent that claimed it.
  Claims made with the shared token (people and the CLI) name no agent, so they are only counted.
- **What holds now**: for each of those packs, who would merge its fix today. It is worked out by the merge route's
  own parts, never by a rule of this module: the rank is :func:`autonomy.decide`'s, a sensitive pack is
  :func:`autonomy.sensitive_reason`'s or :func:`autonomy.policy_reason`'s, a grant is ``server_merge._grants_for``'s,
  and whether the route merges in the repo at all is ``server_merge.repo_credential`` and ``_signal``.

The second is a pack's answer, not a PR's: the route also looks at the files the PR changed, the other packs in it and
its CI, so a pack shown as the server's can still wait for a person (:data:`NOTE` says so on the page).

Read-only, display only: local files, nothing on GitHub, and no pack file is parsed (that is seconds of YAML).
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

PERSON, EARNED, NO_PR = "person", "earned", "no_pr"
GRANT = "grant:"  # + the grant's id
RANGES = {"day": 1, "week": 7}  # days back from the stored record
RESULTS = ("resolved", "unverified", "wontfix", "returned", "none")
NOTE = ("Who merges is today's answer for the pack alone. The merge route also checks the files the PR changed, the "
        "other packs in it and its CI, so a PR can still wait for a person.")

# What a record says about a pack the agent holds. A refused request, or a run that settled nothing, is left out.
_ENDS = {"wontfix": "wontfix", "obsolete": "wontfix", "unverified": "unverified", "release": "returned",
         "resolve": "resolved"}
_OUTCOMES = {"resolved": "resolved", "unverified": "unverified", "wontfix": "wontfix", "open": "returned"}
# What a pack's own status says of the agent that held it last. An open pack doesn't say who opened it again.
_SETTLED = {"resolved": "resolved", "unverified": "unverified", "wontfix": "wontfix", "obsolete": "wontfix"}


def _when(r: Any) -> str:
    """When record *r*'s result was known: a session is recorded at its start, before the claim it makes.

    Every stamp is parsed, shifted to UTC and formatted to the second, so an offset, a ``Z`` or fractional seconds
    cannot put a later result before the claim it follows."""
    at = datetime.fromisoformat(r.at)
    if r.action_type == "session" and r.duration_ms:
        at += timedelta(milliseconds=r.duration_ms)
    return at.astimezone(UTC).isoformat(timespec="seconds")


def claimed(records: Iterable[Any], statuses: Mapping[str, str] | None = None) -> tuple[list[dict[str, Any]], int]:
    """One row per agent and pack it claimed, with the last result it left, and how many packs were claimed with the
    shared token. *records* are the stored action records. *statuses* are the packs' own, by id: a validate_patch run
    over several packs is recorded on the first alone, so a pack with no result recorded takes its status, for the
    last to claim it."""
    from auditor import autonomy

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    shared: set[str] = set()
    holder: dict[str, tuple[str, str]] = {}
    for r in sorted(records, key=_when):
        if not r.pack_id:
            continue
        agent = autonomy._agent(r.agent) if ":" in r.agent else autonomy.UNKNOWN_AGENT
        key = (agent, r.pack_id)
        if r.action_type == "claim":
            if not r.success:
                continue
            if agent == autonomy.UNKNOWN_AGENT:
                shared.add(r.pack_id)
                continue
            holder[r.pack_id] = key
            rows.setdefault(key, {"agent": agent, "pack": r.pack_id, "repo": r.repo or "", "tier": r.tier or "HIGH",
                                  "finding_class": r.finding_class or "", "path": r.path or "", "result": "none"})
        elif key in rows:
            if r.action_type in ("validate", "session"):
                got = _OUTCOMES.get(str(r.outcome))
            else:
                got = _ENDS.get(r.action_type) if r.success else None
            # a session that ends with its pack open says nothing about a result the agent already left
            if got and not (r.action_type == "session" and got == "returned" and rows[key]["result"] != "none"):
                rows[key]["result"] = got
    for pack, key in holder.items():
        if key in rows and rows[key]["result"] == "none":
            rows[key]["result"] = _SETTLED.get((statuses or {}).get(pack, ""), "none")
    return list(rows.values()), len(shared)


def _merger(out: Path, cfg: Any, now: datetime,
            titles: Mapping[str, str]) -> Callable[[Mapping[str, Any]], tuple[str, str]]:
    """``merger(row) -> (who, why)`` for a claimed pack: *who* is PERSON, EARNED, NO_PR or ``grant:<id>``; *why* is
    in words. The reads are kept per agent, tier and repo (and class, while anything is suspended)."""
    from auditor import autonomy, server_merge, suspension

    by_class = bool(suspension.active(out))
    ranks: dict[tuple[str, ...], tuple[str, str]] = {}
    repos: dict[str, str] = {}

    def refuses(repo: str) -> str:
        """Why the merge route merges nothing in *repo*, or ""."""
        if repo not in repos:
            o = server_merge.Outcome(repo=repo, pr=0)
            if server_merge.repo_credential(o, repo) is not None:
                server_merge._signal(o, repo, out, now)
            repos[repo] = server_merge.CONDITIONS.get(o.codes[0], o.codes[0]) if o.codes else ""
        return repos[repo]

    def ranked(agent: str, tier: str, repo: str, cls: str) -> tuple[str, str]:
        d = autonomy.decide(repo, cls, agent=agent, severity=tier, output_dir=out, cfg=cfg)
        if d.rank == "report":
            return NO_PR, "suspended or pinned at report: it opens no PR"
        if d.rank == "merge":
            return EARNED, "the agent's own rank"
        held = server_merge._grants_for(d, cfg, agent, repo, out, now)
        if held:
            return GRANT + str(next(iter(held.values()))["id"]), "a person's grant"
        return PERSON, "the agent's rank is pr, and no grant covers it"

    def merger(row: Mapping[str, Any]) -> tuple[str, str]:
        agent, tier, repo = str(row["agent"]), str(row["tier"]), str(row["repo"])
        cls = str(row["finding_class"])
        key = (agent, tier, repo, cls if by_class else "")
        if key not in ranks:
            ranks[key] = ranked(*key)
        who, why = ranks[key]
        if who in (PERSON, NO_PR):
            return who, why
        paths = [str(row["path"])] if row["path"] else []
        if autonomy.sensitive_reason(cfg, [cls], paths, "", pack_titles=[titles.get(str(row["pack"]), "")]):
            return PERSON, "sensitive: a person signs it off at every rank"
        if autonomy.policy_reason(paths):
            return PERSON, "it touches the merge policy: a person merges it"
        if any(p.strip().removeprefix("./").startswith(server_merge.WORKFLOWS_DIR) for p in paths):
            return PERSON, "it changes a CI workflow: a person merges it"
        if no := refuses(repo):
            return PERSON, f"the server merges nothing in this repo until this holds: {no}"
        return who, why

    return merger


def build(output_dir: str | Path, *, repo: str = "", range_: str = "week", now: datetime | None = None,
          cfg: Any = None) -> dict[str, Any]:
    """The graph: ``flows`` (tier, agent, who merges → packs), the agents' results, and the live grants. Only
    *repo*'s packs when given; ``repos`` counts every repo's packs in the range. Raises LookupError before the first stored action
    record, ValueError for an invalid autonomy config or a *range_* not in :data:`RANGES` (the stored record holds
    7 days, so a month or all time waits on a longer stored summary)."""
    from auditor import autonomy, merge_grants, risk, usage_store, work

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    cfg = cfg or autonomy.load_config()
    stored = usage_store.load_records(out)
    if stored is None:
        raise LookupError("No stored action record yet: it is written by the nightly run and the pack loop, or "
                          "POST /audit/actions/refresh.")
    meta, records = stored
    if range_ not in RANGES:
        raise ValueError(f"range {range_!r}: one of {', '.join(RANGES)}")
    until_at = work._ts(meta.get("until"))
    # a record with no readable `until` is measured back from now, so the range asked is the range answered
    cutoff = ((until_at or now) - timedelta(days=RANGES[range_])).isoformat(timespec="seconds")
    scope = [r for r in records if r.at >= cutoff]
    in_scope = [r for r in scope if not repo or r.repo == repo]
    index = [e for e in work._index_entries(out) if work.is_work(str(e.get("kind") or ""))]
    # the index is live and the record isn't: a status set after the record may be an agent's it doesn't know of
    until = work._ts(meta.get("until"))
    rows, shared = claimed(in_scope, {
        str(e.get("id")): str(e.get("status") or "") for e in index
        if until and (at := work._ts(e.get("status_updated_at"))) and at <= until})
    merger = _merger(out, cfg, now, {str(e.get("id")): str(e.get("title") or "") for e in index})

    flows: Counter[tuple[str, str, str]] = Counter()
    results: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    reasons: dict[str, Counter[str]] = defaultdict(Counter)
    for r in rows:
        who, why = merger(r)
        flows[(r["tier"], r["agent"], who)] += 1
        results[(r["agent"], r["tier"])][r["result"]] += 1
        reasons[who][why] += 1
    waiting = Counter(risk.tier_of(str(e.get("severity") or "")) for e in index
                      if str(e.get("status") or "open") == "open" and (not repo or e.get("repo") == repo))
    # each drawn agent's rank as trust_status gives it: the ranks answer lists no agent without a history
    ranks = [{"agent": a, "tier": t, "rank": autonomy.decide("", agent=a, tier=t, output_dir=out, cfg=cfg).rank}
             for a in sorted({r["agent"] for r in rows}) for t in risk.TIERS]
    grants = [g for g in merge_grants.live(out, now=now) if not repo or repo in g["repos"]]
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "record": {"generated_at": meta.get("generated_at"), "until": meta.get("until"),
                   "since": max(str(meta.get("since")), cutoff) if meta.get("since") else meta.get("since")},
        "range": range_,
        "note": NOTE, "repo": repo or None,
        "repos": dict(sorted(Counter(r.repo for r in {(r.agent, r.pack_id): r for r in scope if r.repo and r.pack_id
                                                      and r.success and r.action_type == "claim" and ":" in r.agent
                                                      }.values()).items())),
        "shared_token_packs": shared,
        "open": {t: waiting[t] for t in risk.TIERS},
        "flows": [{"tier": t, "agent": a, "merger": w, "packs": n} for (t, a, w), n in sorted(flows.items())],
        "results": [{"agent": a, "tier": t, **{k: c[k] for k in RESULTS}} for (a, t), c in sorted(results.items())],
        "ranks": ranks,
        "reasons": {w: dict(c.most_common()) for w, c in sorted(reasons.items())},
        "grants": [{k: g.get(k) for k in ("id", "agent", "repos", "tier_ceiling", "reason", "by", "expires")}
                   for g in grants],
    }


EARNED_NOTE = ("Rank is earned on merged PRs that were checked, have sat for the maturing period and did no harm, not on "
               "packs claimed. A harmful PR starts the run again. PRs from agents the server could not name count for none.")


def earned(output_dir: str | Path) -> dict[str, Any]:
    """What each agent has earned, from the autonomy state the ranks page reads: per agent and tier, its merged PRs
    by what they count for (the clean mature run, still maturing, unproven, harmful, earlier than the last harm) and
    the run its rank asks for. Read-only, no GitHub; the rules are :mod:`autonomy`'s, this only sorts its counts."""
    from auditor import autonomy

    state = autonomy.load_state(output_dir)
    units: list[dict[str, Any]] = []
    unnamed = 0
    for u in sorted(state.get("units", {}).values(), key=lambda u: (u["agent"], u["tier"])):
        if u["agent"] in ("unknown", "cursor"):  # PRs no agent token named, and an old harness-only id
            unnamed += int(u.get("not_counted") or 0)
            continue
        prs, run, pending, unproven, harms = (int(u.get(k) or 0) for k in ("prs", "run", "pending", "unproven", "harms"))
        if not (prs or harms):
            continue
        units.append({"agent": u["agent"], "tier": u["tier"], "rank": u["rank"], "needs": int(u.get("n") or 0),
                      "prs": prs, "run": run, "pending": pending, "unproven": unproven, "harms": harms,
                      "uncounted": int(u.get("not_counted") or 0),
                      "earlier": max(0, prs - run - pending - unproven - harms)})
    return {"generated_at": datetime.now(UTC).isoformat(timespec="seconds"), "note": EARNED_NOTE,
            "mature_days": int(state.get("mature_days") or autonomy.load_config().mature_days),
            "unnamed_prs": unnamed, "units": units}
