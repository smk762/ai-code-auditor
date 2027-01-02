"""The paired report of the hash-split comparisons (#546 task 6): per comparison and arm, what the packs it dealt
came to, and per pair of arms, the gap in resolve rate with what the sample can and can't show.
``GET /audit/trust/comparisons.json``, page ``/ui/trust/comparisons``, ``ai-audit compare report``; where one pack
falls and why: :func:`assign` (``GET /audit/trust/comparisons/assign``, ``ai-audit compare assign``).

With task routing on (``pack_loop.use_task_routing``) the loop deals from ``config/routing.yaml``: only the fixed samples
it has as trials still run (``pack_loop.running_comparisons``). Any other comparison is ``in_use`` False: it deals no
pack now, and its report is what its sessions came to while it did.

**A comparison informs a person; it never moves a rank.** Nothing in autonomy, the merge gate or the trust metrics
imports this module (``test_comparisons::test_no_trust_or_autonomy_code_reads_a_comparison``), and no verdict here
names a winner: a pair is ``not_enough_data``, ``no_gap_shown`` or ``gap_shown`` with its interval.

Per arm, read-only, from the pack index, the pack-loop run logs, ``validated_changes.jsonl``, the trust report and
the harm labels:

* **assigned**: the eligible packs of the tier the comparison deals this arm now (:func:`auditor.comparisons.walk`,
  with the holds the config decides: an outside model in a repo that hasn't opted in, or with no night budget, is
  ``held`` and its pack goes on; a key missing from the loop's env is the loop's to say). Eligible: work, not a
  class guard or readiness pack, of the tier, and not a security or sensitive pack (those go to Opus, never split).
* **attempted**: packs a pack-loop session worked with this comparison's deal, on the arm's own model. A session a
  person forced onto the arm's model (``pack-loop --model``, tier ``forced``) on one of its packs is shown as
  ``forced_not_counted`` and never counted: the hash didn't pick the pack. A comparison with dealt packs and no
  session says why in ``no_sessions_why``, from the run logs.
* **refused**: a fixed sample's sessions the arm's provider refused outright before any work (its key, its credit or its
  usage limit, by its own answer: ``pack_loop.refused_outright``). Shown as ``refused_not_counted``, in no other
  figure; the pack is still left for its arm.
* **handed over**: the arm's packs another model worked because the arm's was down for the night (``handed`` on the
  session's line). They count for no arm, and a later session of the arm on such a pack isn't counted either.
* **after an outside model failed**: the arm's packs a fix-loop session had already failed when the arm first got them
  (``outside_failed`` on the session's pick). An outside arm gets one only as a LOW pack's second try
  (``pack_loop.outside_spent``), so in a Claude arm's rate they would weigh as hard packs. They are shown
  with their own count and result, and are in no other figure of the arm.
* **resolved (verified)**: an attempted pack that validate_patch resolved on a run the server credits to the arm's
  agent (its own token, ``merge_trust.record``): the rule ranks earn by. A pack resolved any other way (another
  agent, the shared token) is shown as ``resolved_not_credited`` and never counted. By evidence kind from the pack.
* **wontfix**, **unverified**, **errors** (by cause: ``cap``, ``timeout``, ``error``) and **no verdict**: each
  attempted pack once, by its last session.
* **skipped**: picks the loop passed over (``pack_loop/skips-<date>.jsonl``): the provider's night or month budget,
  its per-severity cap, its sessions failing, the plan's limit, or the run stopping first; so an uneven split shows.
* **later**: of the resolved packs' verified merged PRs (the trust report's ``by_unit``), the ones reverted,
  labelled harmful by a person, waiting for a label, and packs that came back, by the ranks' own definitions
  (``autonomy.harm``, ``autonomy.came_back_counts`` under ``effectiveness.signal``).
* **cost**: the run logs' figures (the cost efficiency report prefers them to the ledger:
  ``auditor/cost_efficiency.py``), backed money for API-billed sessions and their CI fixes only, per resolved pack
  with the success share's interval (``cost_efficiency.per_success``), and tokens per resolved pack. Plan-billed
  sessions are an estimate, shown apart. Cost sits beside the outcome; it never decides anything.

Per pair: resolve rate over attempted packs, the 90% interval of the gap (``cost_efficiency.diff_interval``), and the
smallest gap the n could detect (two-sided 5%, 80% power). Below :data:`MIN_PER_ARM` attempted packs on either arm
the state is ``not_enough_data`` and no interval is read.
"""
from __future__ import annotations

import glob
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import comparisons
from auditor.comparisons import Arm, Comparison
from auditor.model_outage import worked_usd
from auditor.providers import LOCAL, provider_of

MIN_PER_ARM = 10  # attempted packs on each arm before a pair's interval is read
ALPHA, POWER = 0.05, 0.80
STOOD_VERDICT = frozenset({"wontfix", "obsolete"})
SKIP_TEXT = {
    "no_budget": "the arm's provider has no night budget",
    "night_budget": "the provider's night budget was spent",
    "month_budget": "the pack_loop lane's month was spent",
    "severity_cap": "the provider worked its per-severity packs that night",
    "provider_failing": "the provider's sessions kept ending without a decision",
    "no_credit": "the provider's credit was spent, and no other model could take them",
    "spending_cap": "the monthly spending cap set at the provider was reached",
    "offline": "the provider refused its key, and no other model could take them",
    "model_failing": "the model's sessions kept ending on server errors, and no other model could take them",
    "model_undecided": "the model's sessions kept ending without a decision",
    "raised": "a session of the model's stopped on an error of ours",
    "plan_limited": "the Claude plan refused sessions that night",
    "open_pr_cap": "the repo had too many open PRs agents could finish, and those came first",
    "suspended": "an autonomy suspension covered the arm's repo, class or agent",
    "not_reached": "the run stopped (limit, deadline, budgets) before reaching it",
}
BUDGET_SKIPS = frozenset({"no_budget", "night_budget", "month_budget", "severity_cap"})


NOT_IN_USE = "Not in use since task routing (config/routing.yaml)"
ROUTED_BY_HASH = ("config/routing.yaml deals by sha256(<salt>:<pack id>): the same pack goes to the same model every "
                  "night while the shares, and which of its models may take it, stay the same")


# ── which packs a comparison deals ───────────────────────────────────────────

def _pick(e: dict[str, Any]) -> Any:
    from auditor import work
    from auditor.pack_loop import Pick

    return Pick(id=str(e.get("id") or ""), repo=str(e.get("repo") or ""),
                severity=str(e.get("severity") or "").upper(), score=float(e.get("score") or 0),
                status=str(e.get("status") or "open"), checkout="", title=work._one_line(e.get("title"))[:160],
                finding_class=str(e.get("finding_class") or ""), file_path=str(e.get("file_path") or ""),
                kind=str(e.get("kind") or ""))


def excluded(e: dict[str, Any], cfg: Any = None) -> str:
    """Why the pack in index entry *e* is never split, or "": what isn't pack-loop work, and what the tiers rule
    sends to Opus first (CRITICAL, an unknown severity, a security or sensitive pack)."""
    from auditor import limits, risk, work
    from auditor.pack_loop import TIER_MODEL, security_reason
    from auditor.person_packs import PERSON_KINDS

    kind = str(e.get("kind") or "")
    if not work.is_work(kind):
        return f"not pack-loop work (kind {kind})"
    if kind in PERSON_KINDS:
        return "a class guard or rule fix: a person picks it"
    if kind == "readiness" and not limits.flag("readiness.pack_loop_eligible"):
        return "a readiness pack: the pack loop doesn't pick it (readiness.pack_loop_eligible)"
    sev = str(e.get("severity") or "").upper()
    tier = next((t for t in TIER_MODEL if sev in comparisons.TIER_SEVERITIES[t]), "")
    if not tier:
        return (f"severity {sev or 'unknown'}: the tiers rule sends it to Opus, never split" if sev not in
                risk.SEVERITIES["HIGH"] else f"{sev}: the tiers rule sends it to Opus, never split")
    if sec := security_reason(_pick(e), cfg=cfg):
        return f"a security or sensitive pack ({sec}): Opus by the tiers rule, never split"
    return ""


def tier_of(e: dict[str, Any]) -> str:
    from auditor import risk

    return risk.tier_of(str(e.get("severity") or ""))


def _config_hold(arm: Arm, e: dict[str, Any]) -> str:
    from auditor.pack_loop import arm_hold

    return arm_hold(arm.model, _pick(e), runtime=False)


class NotFound(KeyError):
    """The pack or comparison asked for isn't there. Its own type, so a KeyError from a bug isn't read as one."""


def assign(output_dir: str | Path, pack_id: str, *, today: date | None = None,
           comps: list[Comparison] | None = None) -> dict[str, Any]:
    """Which arm *pack_id* falls in and why: every running comparison of its tier in order, the hash each one computed,
    and the route the pack loop would give it now (with the loop's own holds, so a key missing here shows). With task
    routing on that route is the answer (``agent``, ``model``, ``comparison``), since ``config/routing.yaml`` deals every
    pack no fixed sample does. The route doesn't count sessions the pack already had. Read-only. Raises NotFound for a
    pack the index doesn't hold."""
    from auditor import autonomy, task_routing, work
    from auditor.pack_loop import (
        TIER_MODEL,
        route,
        running_comparisons,
        session_agent,
        use_task_routing,
    )

    entry = next((e for e in work._index_entries(Path(output_dir)) if str(e.get("id")) == pack_id), None)
    if entry is None:
        raise NotFound(pack_id)
    routed = use_task_routing()
    comps = running_comparisons(comps)
    out: dict[str, Any] = {"pack_id": pack_id, "repo": entry.get("repo"), "severity": entry.get("severity"),
                           "status": entry.get("status"), "tier": tier_of(entry), "excluded": None,
                           "comparison": None, "agent": None, "model": None, "steps": [], "task_routing": routed,
                           "deterministic": ROUTED_BY_HASH if routed else
                                            "sha256(<salt>:<pack id>) alone decides each comparison's deal: the "
                                            "same pack falls in the same arm every night until its salt changes"}
    why = excluded(entry, autonomy.load_config())
    if why:
        out["excluded"] = why
    else:
        got = comparisons.walk(pack_id, out["tier"], hold=lambda arm: _config_hold(arm, entry), today=today,
                               comparisons=comps)
        out["steps"] = [s.as_dict() for s in got.steps]
        if got.arm is not None and got.comparison is not None:
            out.update(comparison=got.comparison.name, agent=got.arm.agent, model=got.arm.model)
        else:
            m = TIER_MODEL[out["tier"]]
            out.update(model=m, agent=session_agent(m))
        if not out["steps"]:
            out["steps"] = [{"comparison": None, "outcome": "none", "why": f"no comparison for {out['tier']}"}]
    try:
        r = route(_pick(entry), output_dir=output_dir if routed else None)
    except task_routing.NoEligibleModelError as exc:
        out["loop_route"] = {"model": None, "agent": None, "tier": out["tier"], "why": str(exc), "comparison": None}
    else:
        out["loop_route"] = {"model": r.model, "agent": session_agent(r.model), "tier": r.tier, "why": r.why,
                             "comparison": r.comparison or None}
    if routed:
        out.update({k: out["loop_route"][k] for k in ("agent", "model", "comparison")})
    return out


def dealt(index: list[dict[str, Any]], comps: list[Comparison], *, today: date | None = None,
          cfg: Any = None) -> dict[str, Any]:
    """Every eligible pack of a split tier, walked once through *comps* (``pack_loop.running_comparisons`` for what
    the loop deals now): ``{"arm": {(comparison, agent): [entry]}, "held":
    {(comparison, agent): Counter(why)}, "tier_model": {tier: n}, "eligible": {tier: n}}``."""
    from auditor import autonomy

    cfg = cfg if cfg is not None else autonomy.load_config()
    arm: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    held: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    rest: Counter[str] = Counter()
    eligible: Counter[str] = Counter()
    hold_cache: dict[tuple[str, str], str] = {}

    def hold(a: Arm, e: dict[str, Any]) -> str:
        # a local model's answer is the pack's own (whether a fixed sample names it), any other's its repo's
        key = (a.model, str(e.get("id" if provider_of(a.model) == LOCAL else "repo") or ""))
        if key not in hold_cache:
            hold_cache[key] = _config_hold(a, e)
        return hold_cache[key]

    for e in index:
        if excluded(e, cfg):
            continue
        tier = tier_of(e)
        eligible[tier] += 1
        got = comparisons.walk(str(e.get("id") or ""), tier, hold=lambda a, e=e: hold(a, e), today=today,
                               comparisons=comps)
        for s in got.steps:
            if s.outcome == "held" and s.arm is not None:
                held[(s.comparison, s.arm.agent)][s.why.rsplit("held: ", 1)[-1]] += 1
        if got.arm is not None and got.comparison is not None:
            arm[(got.comparison.name, got.arm.agent)].append(e)
        else:
            rest[tier] += 1
    return {"arm": arm, "held": held, "tier_model": rest, "eligible": eligible}


# ── the records ──────────────────────────────────────────────────────────────

def _jsonl(path: str | Path) -> list[dict[str, Any]]:
    from auditor.textio import read_text_lenient

    try:
        lines = read_text_lenient(Path(path)).splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def load_runs(output_dir: str | Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """The pack loop's session lines, CI fix lines and skip lines, oldest file first."""
    from auditor.pack_loop import REPORT_DIR, SKIPS_PREFIX

    d = Path(output_dir) / REPORT_DIR
    sessions, ci, skips = [], [], []
    for f in sorted(glob.glob(str(d / "*.jsonl"))):
        name = Path(f).name
        rows = _jsonl(f)
        if name.startswith("ci-"):
            ci += rows
        elif name.startswith(SKIPS_PREFIX):
            skips += rows
        elif name[:1].isdigit():
            sessions += rows
    return sessions, ci, skips


def load_credits(output_dir: str | Path) -> dict[str, list[tuple[str, str]]]:
    """``{pack id: [(at, agent)]}``: the validate_patch runs that resolved each pack, with the agent the server
    credits (the token's, canonical; "" for the shared token)."""
    from auditor.merge_trust import RECORD_NAME
    from auditor.trailers import parse_agent

    out: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for rec in _jsonl(Path(output_dir) / RECORD_NAME):
        agent = parse_agent(str(rec.get("agent") or ""))
        for p in rec.get("packs") or []:
            if isinstance(p, dict) and p.get("id"):
                out[str(p["id"])].append((str(rec.get("at") or ""), agent))
    return out


def _evidence_kind(output_dir: Path, pack_id: str) -> str:
    from auditor.agent_pack import load_pack

    ev = ((load_pack(output_dir, pack_id) or {}).get("verification") or {}).get("evidence") or {}
    if not isinstance(ev, dict):
        return "unknown"
    return str(ev.get("kind") or ("waiver" if ev.get("waiver") else "") or "unknown")


def _prs_by_pack(trust: dict[str, Any], agent: str, tier: str) -> dict[str, list[dict[str, Any]]] | None:
    """The unit's merged PRs by pack id (only verified ones: the ranks' rule), or None when the trust report has no
    units yet."""
    from auditor.autonomy import VERIFIED, unit_key

    units = trust.get("by_unit")
    if not isinstance(units, dict):
        return None
    out: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen: dict[str, set[str]] = defaultdict(set)
    for key, u in units.items():
        if not isinstance(u, dict) or not str(key).startswith(unit_key(agent, tier).rsplit("/", 1)[0] + "/"):
            continue
        for pr in u.get("prs") or []:
            if not isinstance(pr, dict) or pr.get("attribution") != VERIFIED:
                continue
            identity = str(pr.get("url") or pr.get("number") or "")
            for pid in {*(pr.get("pack_tiers") or {}), *(pr.get("packs") or [])}:
                pid = str(pid)
                if identity and identity in seen[pid]:
                    continue
                if identity:
                    seen[pid].add(identity)
                out[pid].append(pr)
    return out


# ── per arm ──────────────────────────────────────────────────────────────────

# whole words, "_" counted as a break: "error_max_turns" is one, "capacity" and "returns" are not
_CAP_RE = re.compile(r"budget|(?<![a-z])cap(?![a-z])")
_TIMEOUT_RE = re.compile(r"timeout|timed out|(?<![a-z])turns(?![a-z])")


def _error_cause(row: dict[str, Any]) -> str:
    text = f"{row.get('subtype') or ''} {row.get('error') or ''}".lower()
    if _CAP_RE.search(text):
        return "cap"
    if _TIMEOUT_RE.search(text):
        return "timeout"
    return "error"


def _outcome(row: dict[str, Any], now_status: str, credited: bool) -> str:
    after = str(row.get("status_after") or "")
    if credited:
        return "resolved"
    if after == "resolved" or now_status == "resolved":
        return "resolved_not_credited"
    if after in STOOD_VERDICT:
        return "wontfix"
    if row.get("is_error") or row.get("error") or str(row.get("subtype") or "").startswith("error"):
        return "error"
    if after == "unverified":
        return "unverified"
    return "no_verdict"


def _tokens(row: dict[str, Any]) -> int:
    t = row.get("tokens") or {}
    return sum(int(v or 0) for v in t.values()) if isinstance(t, dict) else 0


def arm_report(c: Comparison, arm: Arm, *, assigned: list[dict[str, Any]], held: Counter[str],
               sessions: list[dict[str, Any]], ci: list[dict[str, Any]], skips: list[dict[str, Any]],
               credits: dict[str, list[tuple[str, str]]], status_now: dict[str, str], output_dir: Path,
               trust: dict[str, Any], labels: dict[str, str], cfg: Any, now: datetime,
               in_use: bool = True) -> dict[str, Any]:
    """*in_use* False: *assigned* is what the comparison dealt before task routing. It says which past sessions and
    skips were the arm's; the arm has no pack assigned or held now."""
    from auditor import autonomy, cost_efficiency
    from auditor.pack_loop import refused_outright

    mine = {str(e.get("id")) for e in assigned}
    if not in_use:
        assigned, held = [], Counter()
    rows = [r for r in sessions if not r.get("preflight") and r.get("tier") != "forced"
            and r.get("comparison") == c.name
            and r.get("model") == arm.model and (comparisons.deal(c, pid := str((r.get("pick") or {}).get("id") or ""))
                                                 or Arm("", "")).model == arm.model and pid]
    refused = [r for r in rows if c.sample and refused_outright(r)]
    rows = [r for r in rows if not (c.sample and refused_outright(r))]
    # sessions a person forced onto this arm's model (``pack-loop --model``) on packs dealt to it: the hash didn't
    # pick them, so counting them would let a hand-picked sample into the comparison; shown, never counted
    forced = [r for r in sessions if not r.get("preflight") and r.get("tier") == "forced"
              and r.get("model") == arm.model and str((r.get("pick") or {}).get("id") or "") in mine]
    # the arm's packs another model worked while the arm's was down: their lines name no comparison, so they are in no count
    # (nor is a session its taker's provider refused: that one worked nothing)
    moved = [r for r in sessions if worked_usd(r) and isinstance(h := r.get("handed"), dict)
             and h.get("comparison") == c.name and h.get("from") == arm.model]
    by_pack: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sorted(rows, key=lambda r: str(r.get("started_at") or "")):
        by_pack[str(r["pick"]["id"])].append(r)

    def came_out(pid: str) -> str:
        rs = by_pack[pid]
        first = str(rs[0].get("started_at") or "")
        credited = any(agent == arm.agent and at >= first[:19] for at, agent in credits.get(pid, []))
        return _outcome(rs[-1], status_now.get(pid, ""), credited)

    worked = set(by_pack)
    after = {pid: (came_out(pid), by_pack[pid]) for pid, rs in by_pack.items() if rs[0]["pick"].get("outside_failed")}
    for pid in after:
        del by_pack[pid]
    rows = [r for r in rows if str(r["pick"]["id"]) in by_pack]
    outcomes: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    evidence: Counter[str] = Counter()
    resolved: list[str] = []
    for pid, rs in by_pack.items():
        o = came_out(pid)
        outcomes[o] += 1
        if o == "resolved":
            resolved.append(pid)
            evidence[_evidence_kind(output_dir, pid)] += 1
        elif o == "error":
            errors[_error_cause(rs[-1])] += 1
    n, k = len(by_pack), len(resolved)
    assert sum(outcomes.values()) == n, "comparison outcome categories must partition attempted packs"

    # cost: API-billed sessions and the CI fixes of their PRs, on the arm's model; plan-billed apart
    api_rows = [r for r in rows if (r.get("billing") or "api") == "api"]
    plan_rows = [r for r in rows if r.get("billing") == "plan"]
    ci_rows = [r for r in ci if str(r.get("pack_id") or "") in by_pack and r.get("model") == arm.model
               and (r.get("billing") or "api") == "api"]
    usd = sum(float(r.get("cost_usd") or 0) for r in api_rows) + sum(float(r.get("cost_usd") or 0) for r in ci_rows)
    priced = {str(r["pick"]["id"]) for r in api_rows}
    k_priced = sum(1 for p in resolved if p in priced)
    per, per_ci = cost_efficiency.per_success(usd, k_priced, len(priced))
    tokens = sum(_tokens(r) for r in rows) + sum(_tokens(r) for r in ci if str(r.get("pack_id") or "") in by_pack
                                                  and r.get("model") == arm.model)

    # skips the loop logged for this arm
    skipped: dict[str, dict[str, Any]] = {}
    for line in skips:
        for g in line.get("skips") or []:
            if g.get("comparison") != c.name or g.get("agent") != arm.agent:
                continue
            s = skipped.setdefault(str(g.get("reason") or "unknown"), {"runs": 0, "events": 0, "packs": set(),
                                                                       "last_why": ""})
            s["runs"] += 1
            s["events"] += int(g.get("n") or 0)
            s["packs"].update(str(p) for p in g.get("packs") or [])
            s["last_why"] = str(g.get("why") or "")
    never = set(mine) - worked
    skip_rows = {r: {"runs": s["runs"], "events": s["events"], "packs": len(s["packs"]),
                     "never_attempted": len(s["packs"] & never), "budget": r in BUDGET_SKIPS,
                     "text": SKIP_TEXT.get(r, r), "last_why": s["last_why"]} for r, s in sorted(skipped.items())}

    # later outcomes of the resolved packs, by the ranks' definitions
    prs_by = _prs_by_pack(trust, arm.agent, c.tier)
    later: dict[str, Any]
    if prs_by is None:
        later = {"known": False, "why": "the trust report has no by_unit yet (refresh the trust metrics)"}
    else:
        prs = {str(pr.get("url")): pr for pid in resolved for pr in prs_by.get(pid, [])}
        reverted = harmful = 0
        pending: set[str] = set()
        for pr in prs.values():
            why, cands = autonomy.harm(pr, labels)
            reverted += why.startswith("reverted")
            harmful += why.startswith("fix-forward")
            pending.update(cands)
        back = {str(cb.get("pack")) for pr in prs.values() for cb in pr.get("came_back") or []
                if autonomy.came_back_counts(cb, cfg.effectiveness_signal)} & set(resolved)
        mature = sum(1 for pr in prs.values() if (m := autonomy._parse(pr.get("merged_at")))
                     and now - m >= timedelta(days=cfg.mature_days))
        later = {"known": True, "prs": len(prs), "mature": mature, "reverted": reverted, "harm_labelled": harmful,
                 "harm_pending_label": len(pending), "came_back": len(back),
                 "signal": cfg.effectiveness_signal, "packs_without_pr": sum(1 for p in resolved if not prs_by.get(p))}

    repos: Counter[str] = Counter(str(e.get("repo") or "") for e in assigned
                                  if str(e.get("status") or "open") in ("open", "unverified"))
    return {
        "agent": arm.agent, "model": arm.model, "share_pct": arm.share_pct,
        "assigned": len(assigned), "assigned_open": sum(repos.values()), "assigned_open_by_repo": dict(repos.most_common()),
        "held": dict(held.most_common()),
        "attempted": n, "sessions": len(rows),
        "forced_not_counted": {"packs": len({str(r["pick"]["id"]) for r in forced}), "sessions": len(forced)},
        "refused_not_counted": {"packs": len({str(r["pick"]["id"]) for r in refused}), "sessions": len(refused)},
        "handed_over": {"packs": len({str((r.get("pick") or {}).get("id") or "") for r in moved}), "sessions": len(moved),
                        "resolved": len({str((r.get("pick") or {}).get("id") or "") for r in moved
                                         if r.get("status_after") == "resolved"}),
                        "to": dict(Counter(str(r.get("agent") or r.get("model") or "") for r in moved).most_common()),
                        "reasons": dict(Counter(str(r["handed"].get("reason") or "") for r in moved).most_common())},
        "after_outside_failed": {"packs": len(after), "sessions": sum(len(rs) for _, rs in after.values()),
                                 "resolved": sum(o == "resolved" for o, _ in after.values()),
                                 "outcomes": dict(Counter(o for o, _ in after.values()).most_common()),
                                 "usd": round(sum(float(r.get("cost_usd") or 0) for _, rs in after.values() for r in rs
                                                  if (r.get("billing") or "api") == "api"), 4)},
        "resolved": k, "resolve_rate": round(k / n, 4) if n else None,
        "resolve_interval": cost_efficiency.share_interval(k, n),
        "by_evidence": dict(evidence.most_common()),
        "outcomes": {o: outcomes[o] for o in ("resolved", "resolved_not_credited", "wontfix", "unverified",
                                              "error", "no_verdict")},
        "errors": dict(errors.most_common()),
        "skipped": skip_rows,
        "skipped_for_budget": sum(s["never_attempted"] for r, s in skip_rows.items() if s["budget"]),
        "later": later,
        "cost": {"usd": round(usd, 4) if api_rows or ci_rows else None, "priced_packs": len(priced),
                 "ci_fix_sessions": len(ci_rows), "usd_per_resolved": per, "usd_per_resolved_interval": per_ci,
                 "tokens": tokens or None, "tokens_per_resolved": round(tokens / k) if k and tokens else None,
                 "plan_sessions": len(plan_rows),
                 "plan_estimate_usd": round(sum(float(r.get("cost_usd") or 0) for r in plan_rows), 4) or None},
    }


# ── per pair ─────────────────────────────────────────────────────────────────

def detectable_gap(n1: int, n2: int, p: float | None = None, alpha: float = ALPHA, power: float = POWER) -> float | None:
    """The smallest gap in resolve rate *n1* and *n2* attempted packs would detect (two-sided *alpha*, *power*), at
    the pooled rate *p* (None: 0.5, the worst case). None with no packs on a side."""
    if n1 <= 0 or n2 <= 0:
        return None
    p = 0.5 if p is None else min(max(p, 0.01), 0.99)
    z = statistics.NormalDist()
    return round((z.inv_cdf(1 - alpha / 2) + z.inv_cdf(power)) * math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)), 4)


def pair(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    from auditor import cost_efficiency

    n1, n2, k1, k2 = a["attempted"], b["attempted"], a["resolved"], b["resolved"]
    pooled = (k1 + k2) / (n1 + n2) if n1 + n2 else None
    mde = detectable_gap(n1, n2, pooled)
    mde40 = detectable_gap(40, 40, pooled) if pooled is not None else None
    need = cost_efficiency.n_needed(pooled)
    out: dict[str, Any] = {"a": a["agent"], "b": b["agent"], "n_a": n1, "n_b": n2, "rate_a": a["resolve_rate"],
                           "rate_b": b["resolve_rate"], "gap": round(k1 / n1 - k2 / n2, 4) if n1 and n2 else None,
                           "gap_interval": None, "detectable_gap": mde, "n_for_10_points": need}
    can = (f"With {n1} and {n2} packs attempted, only a gap over ~{mde * 100:.0f} points in resolve rate would show"
           if mde is not None else "With no packs attempted on one side, no gap can show")
    detectable_at_40 = (f"with 40 packs per arm, ~{mde40 * 100:.0f} points" if mde40 is not None
                        else "with 40 packs per arm, no detectable gap can be computed")
    can += (f" (two-sided {ALPHA:.0%}, {POWER:.0%} power; {detectable_at_40}; a "
            f"10-point gap needs about {need} per arm).")
    if min(n1, n2) < MIN_PER_ARM:
        out.update(state="not_enough_data",
                   text=f"Not enough data: at least {MIN_PER_ARM} attempted packs on each arm before any gap is read. "
                        + can)
        return out
    ci = cost_efficiency.diff_interval(k1, n1, k2, n2)
    out["gap_interval"] = ci
    gap = f"{out['gap'] * 100:+.0f} points ({a['agent']} minus {b['agent']}), 90% interval {ci[0] * 100:+.0f}..{ci[1] * 100:+.0f}"
    if ci[0] > 0 or ci[1] < 0:
        out.update(state="gap_shown", text=f"A gap shows: {gap}. It informs a person; it moves no rank. " + can)
    else:
        out.update(state="no_gap_shown", text=f"No gap shows: {gap}. " + can)
    return out


# ── the report ───────────────────────────────────────────────────────────────

def _last_stop(output_dir: Path) -> str:
    """Why the pack loop's last run stopped (``LATEST.json``'s ``stopped``), or ""."""
    from auditor.pack_loop import REPORT_DIR

    try:
        rep = json.loads((output_dir / REPORT_DIR / "LATEST.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(rep.get("stopped") or "") if isinstance(rep, dict) else ""


def no_sessions_why(c: Comparison, arms: list[dict[str, Any]], sessions: list[dict[str, Any]],
                    last_stop: str = "") -> str | None:
    """One line on why comparison *c* has dealt packs but no session ever ran by its deal, from the run logs: the
    tiers the loop's routed sessions were at, and how its last run stopped. None once a session ran by the deal."""
    if any(a["sessions"] or a["after_outside_failed"]["sessions"] for a in arms):
        return None
    # not a session handed over from another model, nor one refused before any work: neither ran by a deal
    routed = [r for r in sessions if not r.get("preflight") and r.get("tier") not in (None, "", "forced", "handed")
              and not (r.get("unanswered") or r.get("outage") and not r.get("cost_usd"))]
    by_tier = Counter(tier_of({"severity": (r.get("pick") or {}).get("severity")}) or "unknown" for r in routed)
    if not routed:
        line = "The pack loop hasn't routed a session yet"
    elif by_tier.get(c.tier):
        line = (f"The loop routed {by_tier[c.tier]} {c.tier} session(s), none by this comparison's deal "
                f"(before its start, or routed by an earlier rule)")
    else:
        seen = ", ".join(f"{n} {t}" for t, n in sorted(by_tier.items(), key=lambda kv: -kv[1]))
        line = (f"The nightly loop has worked only {' and '.join(sorted(by_tier))}-tier packs so far: "
                f"{len(routed)} routed sessions ({seen}), 0 at {c.tier}")
    forced = sum(a["forced_not_counted"]["sessions"] for a in arms)
    return (line + (f"; {forced} forced session(s) on its packs aren't counted" if forced else "")
            + (f". Last run: {last_stop}" if last_stop else "") + ".")


def build(output_dir: str | Path, *, now: datetime | None = None, comps: list[Comparison] | None = None,
          trust: dict[str, Any] | None = None, labels: dict[str, str] | None = None) -> dict[str, Any]:
    """The report, built from the records under *output_dir*. Read-only; seconds at most (one pass over the index)."""
    from auditor import autonomy, harm_labels, work
    from auditor.pack_loop import running_comparisons, use_task_routing

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    comps = comparisons.load() if comps is None else comps
    cfg = autonomy.load_config()
    index = work._index_entries(out)
    routed, running = use_task_routing(), running_comparisons(comps)
    names = {c.name for c in running}
    d = dealt(index, running, today=now.date(), cfg=cfg)
    was = d if len(running) == len(comps) else dealt(index, comps, today=now.date(), cfg=cfg)
    sessions, ci, skips = load_runs(out)
    credits = load_credits(out)
    status_now = {str(e.get("id")): str(e.get("status") or "") for e in index}
    if trust is None:
        try:
            trust = json.loads((out / autonomy.TRUST_REPORT_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            trust = {}
    labels = harm_labels.harm_map(out) if labels is None else labels
    last_stop = _last_stop(out)
    rows = []
    for c in comps:
        in_use = c.name in names
        split = d if in_use else was
        arms = [arm_report(c, a, assigned=split["arm"].get((c.name, a.agent), []),
                           held=split["held"].get((c.name, a.agent), Counter()), sessions=sessions, ci=ci, skips=skips,
                           credits=credits, status_now=status_now, output_dir=out,
                           trust=trust if isinstance(trust, dict) else {}, labels=labels, cfg=cfg, now=now,
                           in_use=in_use) for a in c.arms]
        pairs = [pair(arms[i], arms[j]) for i in range(len(arms)) for j in range(i + 1, len(arms))]
        assigned = sum(a["assigned"] for a in arms)
        for a in arms:
            a["assigned_share"] = round(a["assigned"] / assigned, 4) if assigned else None
        rows.append({**c.as_dict(), "started": c.started(now.date()), "in_use": in_use, "arms": arms, "pairs": pairs,
                     "eligible_in_tier": d["eligible"].get(c.tier, 0),
                     "no_sessions_why": no_sessions_why(c, arms, sessions, last_stop) if assigned else None})
    return {
        "generated_at": now.isoformat(timespec="seconds"),
        "config": str(comparisons.config_file()),
        "task_routing": routed,
        "comparisons": rows,
        "tier_model": {} if routed else dict(d["tier_model"]),  # routed: config/routing.yaml deals them
        "eligible": dict(d["eligible"]),
        "min_per_arm": MIN_PER_ARM,
        "rule": "A comparison informs a person: no rank moves on it. Only resolutions validate_patch credited to "
                "the arm's own agent token count, as for ranks.",
        "method": {
            "assigned": "Eligible packs of the tier (work, not security or sensitive) the comparison deals this arm "
                        "now, by sha256(salt:pack id), after the earlier comparisons of the tier. Held: the config "
                        "keeps the pack from the arm (an outside model in a repo without allow_outside_models, or "
                        "with no night budget): it goes on to the next comparison.",
            "forced_not_counted": "Sessions a person forced onto the arm's model (pack-loop --model) on packs it "
                                  "deals this arm: the hash didn't pick them, so they stay out of every count.",
            "refused_not_counted": "A fixed sample's sessions the arm's provider refused outright before any work (key, "
                                   "credit or usage limit): in no count, and the pack is still left for the arm.",
            "handed_over": "The arm's packs another model of the tier worked because the arm's was down for the night "
                           "(credit, key, or its provider failing). They count for no arm, nor does a later session of the arm "
                           "on one of them.",
            "after_outside_failed": "The arm's packs an outside model had already failed. Claude's arms get most of them "
                                    "(an outside one only a LOW pack's second try), and they are harder, so they are in no other figure of the arm.",
            "resolve_rate": "Resolved with a validate_patch run credited to the arm's agent, over packs attempted "
                            "by the arm's sessions under this comparison.",
            "interval": "90% two-sided (Newcombe, from each rate's Clopper-Pearson bounds).",
            "detectable_gap": f"The smallest gap two-sided {ALPHA:.0%} at {POWER:.0%} power would detect at these n "
                              "and the pooled rate.",
            "cost": "Run-log figures of API-billed sessions and their CI fixes (backed money), per resolved pack; "
                    "plan-billed sessions are an estimate, shown apart. Cost never decides anything here.",
            "later": "Reverts, harm labels and recurrence from the trust report's verified PRs, by the ranks' own "
                     "definitions (autonomy.harm, autonomy.came_back_counts).",
        },
    }


# ── the stored report: what the API serves ───────────────────────────────────

REPORT_NAME = "comparisons.json"
REFRESH_TIMEOUT_S = 300


def refresh(output_dir: str | Path) -> dict[str, Any]:
    """Build the report and write it to ``<output_dir>/comparisons.json``. It walks the whole pack index (about a
    second), so the API serves this file and never builds it in its own process."""
    from auditor.fsutil import atomic_write_text

    rep = build(output_dir)
    atomic_write_text(Path(output_dir) / REPORT_NAME, json.dumps(rep, default=str) + "\n")
    return rep


def headline(rep: dict[str, Any]) -> dict[str, Any]:
    return {"generated_at": rep.get("generated_at"),
            "comparisons": {c["name"]: {a["agent"]: f"{a['resolved']}/{a['attempted']}" for a in c["arms"]}
                            for c in rep.get("comparisons") or []}}


def refresh_quietly(output_dir: str | Path) -> dict[str, Any]:
    """Pipeline tail (the nightly audit, the pack loop): never fail the caller over a report."""
    try:
        return headline(refresh(output_dir))
    except Exception as exc:  # noqa: BLE001 — a report must not fail the night
        return {"error": str(exc)[:300]}


def refresh_isolated(output_dir: str | Path) -> dict[str, Any]:
    """:func:`refresh` in a child process, for the API. Raises TimeoutError past :data:`REFRESH_TIMEOUT_S`."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    from auditor.ui_topology import _reap

    ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        rep = ex.submit(refresh, str(output_dir)).result(timeout=REFRESH_TIMEOUT_S)
    except FutureTimeout:
        _reap(ex)
        raise TimeoutError(f"the comparisons report took over {REFRESH_TIMEOUT_S}s") from None
    except BaseException:
        ex.shutdown(wait=False, cancel_futures=True)
        raise
    ex.shutdown(wait=True)
    return headline(rep)


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    """The stored report, or None when there is none (or it can't be read)."""
    try:
        data = json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── a fixed sample, priced without spending ──────────────────────────────────

def _price_key(model: str) -> str:
    return model.split("/", 1)[-1]


def session_estimate(model: str, sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """The expected cost of one pack-loop session on *model*: the mean of its own API-billed sessions in the run
    logs (at least ``cost_efficiency.MIN_ESTIMATE_N``), else another model's mean scaled by list input price
    (``cost_efficiency.estimate``'s rule), else nothing; and the session cap, the most it can cost."""
    from auditor import cost_efficiency, limits

    if provider_of(model) == LOCAL:
        return {"usd": 0.0, "basis": "a local model: no charge", "cap_usd": 0.0}

    cap = float(limits.number("spend.pack_loop_session_usd"))
    costs: dict[str, list[float]] = defaultdict(list)
    for r in sessions:
        if r.get("preflight") or (r.get("billing") or "api") != "api" or not worked_usd(r):
            continue
        costs[_price_key(str(r.get("model") or ""))].append(float(r["cost_usd"]))
    own = costs.get(_price_key(model), [])
    if len(own) >= cost_efficiency.MIN_ESTIMATE_N:
        # The cap bounds the estimate whichever branch computes it: a cap lowered after these sessions ran, or one
        # session over it, must not make ``usd`` say more than ``cap_usd`` (the most it can cost).
        return {"usd": round(min(statistics.fmean(own), cap), 4), "basis": f"mean of its {len(own)} API sessions",
                "cap_usd": cap}
    mine = cost_efficiency.input_price(_price_key(model))
    refs = sorted(((m, xs) for m, xs in costs.items() if len(xs) >= cost_efficiency.MIN_ESTIMATE_N
                   and cost_efficiency.input_price(m)), key=lambda x: (-len(x[1]), x[0]))
    if mine is not None and refs:
        m, xs = refs[0]
        ratio = mine / float(cost_efficiency.input_price(m) or 1)
        return {"usd": round(min(statistics.fmean(xs) * ratio, cap), 4),
                "basis": f"{len(own)} sessions of its own; mean of {len(xs)} {m} sessions scaled x{ratio:.3g} by list "
                         "input price (an order of magnitude: a cheaper model may take more turns)", "cap_usd": cap}
    return {"usd": None, "basis": "no priced sessions to estimate from", "cap_usd": cap}


def sample(output_dir: str | Path, name: str, per_arm: int, *, now: datetime | None = None,
           comps: list[Comparison] | None = None) -> dict[str, Any]:
    """A fixed sample for comparison *name*: per arm, its first *per_arm* packs the loop would pick, in its order
    (severity, then score, then id), priced from the run logs. Spends nothing and changes nothing: the loop runs
    it with ``ai-audit pack-loop --ids <ids>`` once a person has read the price."""
    from auditor import autonomy, limits, work

    out = Path(output_dir)
    now = now or datetime.now(UTC)
    comps = comparisons.load() if comps is None else comps
    c = comparisons.by_name(name, comps)
    if c is None:
        raise NotFound(name)
    from auditor.pack_loop import refused_outright, running_comparisons, select

    # Only what the loop itself would pick (open, a checkout, not stale-claimed by another, tries left), so the
    # ``--ids`` line below runs every pack it names.
    pickable = {p.id for p in select(out, now=now, severities=list(comparisons.TIER_SEVERITIES[c.tier]))[0]}
    index = [e for e in work._index_entries(out) if str(e.get("id")) in pickable]
    running = running_comparisons(comps)
    d = dealt(index, running, today=now.date(), cfg=autonomy.load_config())
    sessions, _ci, _skips = load_runs(out)
    budgets, per_sev = limits.pack_loop_night_usd(), limits.night_packs_per_severity()
    sample_n = {a.agent: sum(1 for _, g in c.sample_ids if g == a.agent) for a in c.arms} if c.sample else {}
    if c.sample:  # a fixed sample's n is its per-arm size, not the total nor what --per-arm says
        per_arm = max(sample_n.values(), default=0)
    arms, ids = [], []
    for a in c.arms:
        packs = sorted(d["arm"].get((c.name, a.agent), []), key=lambda e: (
            work._SEV_RANK.get(str(e.get("severity") or "").upper(), 5), -float(e.get("score") or 0), str(e.get("id"))))
        chosen = [str(e.get("id")) for e in packs[:per_arm]]
        if c.sample:  # a fixed sample: exactly its packs not yet worked, whatever --per-arm says
            done = {str((r.get("pick") or {}).get("id")) for r in sessions if r.get("comparison") == c.name
                    and not r.get("preflight") and not refused_outright(r)}
            chosen = [] if a.stopped(now.date()) else [pid for pid, g in c.sample_ids if g == a.agent
                                                        and pid not in done]
            packs = [pid for pid in chosen if pid in pickable]  # left, and the loop would pick it now
        ids += chosen
        est = session_estimate(a.model, sessions)
        provider = provider_of(a.model)
        night = budgets.get(provider)
        arms.append({"agent": a.agent, "model": a.model, "available": len(packs), "packs": chosen,
                     "sample_size": sample_n.get(a.agent),
                     "estimate_per_session": est,
                     "expected_usd": round(est["usd"] * len(chosen), 2) if est["usd"] is not None else None,
                     "worst_usd": round(est["cap_usd"] * len(chosen), 2), "provider": provider,
                     "night_budget_usd": night, "night_packs_per_severity": per_sev.get(provider),
                     "short": len(chosen) < per_arm})
    expected = [a["expected_usd"] for a in arms]
    return {"comparison": c.name, "tier": c.tier, "per_arm": per_arm, "arms": arms,
            "expected_usd": round(sum(x for x in expected if x is not None), 2) if all(
                x is not None for x in expected) else None,
            "worst_usd": round(sum(a["worst_usd"] for a in arms), 2),
            "detectable_gap_at_per_arm": detectable_gap(per_arm, per_arm),
            "run": (f"ai-audit compare run {c.name} --budget-usd <dollars>" if c.sample else
                    f"ai-audit pack-loop --ids {','.join(ids)} --budget-usd <dollars>") if ids else "",
            "note": ("" if c in running else f"{NOT_IN_USE}: the loop deals none of these packs by it. ")
                    + "Dry run: nothing was spent. A provider's night budget and per-severity cap still bind when it "
                    "runs (auditor/limits.py), so a large sample takes several nights; Claude arms share "
                    "Anthropic's."}


# ── text ─────────────────────────────────────────────────────────────────────

def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.0f}%"


def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def render(rep: dict[str, Any]) -> str:
    lines = [f"Hash-split comparisons ({rep['config']}), {rep['generated_at']}. {rep['rule']}"]
    for c in rep["comparisons"]:
        lines += ["", f"{c['name']} · {c['tier']} · {c['rule']}" + (f" · from {c['start']}" if c["start"] else "")
                  + ("" if c["started"] else " · not started")]
        if not c["in_use"]:
            lines.append(f"  {NOT_IN_USE}: what its sessions came to while it dealt packs")
        if c.get("note"):
            lines.append(f"  {c['note']}")
        lines.append(f"  {'agent':32} {'assigned':>8} {'open':>5} {'held':>5} {'tried':>5} {'resolved':>8} "
                     f"{'rate':>14} {'wontfix':>7} {'errors':>6} {'budget skip':>11} {'$/resolved':>11} "
                     f"{'tok/resolved':>12}")
        for a in c["arms"]:
            ci = a["resolve_interval"]
            rate = _pct(a["resolve_rate"]) + (f" [{_pct(ci[0])}-{_pct(ci[1])}]" if ci else "")
            lines.append(f"  {a['agent']:32} {a['assigned']:>8} {a['assigned_open']:>5} {sum(a['held'].values()):>5} "
                         f"{a['attempted']:>5} {a['resolved']:>8} {rate:>14} {a['outcomes']['wontfix']:>7} "
                         f"{a['outcomes']['error']:>6} {a['skipped_for_budget']:>11} "
                         f"{_usd(a['cost']['usd_per_resolved']):>11} "
                         f"{(str(a['cost']['tokens_per_resolved']) if a['cost']['tokens_per_resolved'] else '-'):>12}")
            if (fc := a["forced_not_counted"])["sessions"]:
                lines.append(f"      forced on this arm's packs, not counted: {fc['packs']} packs "
                             f"({fc['sessions']} sessions, pack-loop --model)")
            if (rf := a["refused_not_counted"])["sessions"]:
                lines.append(f"      refused by the provider before any work, not counted: {rf['packs']} packs "
                             f"({rf['sessions']} sessions)")
            if (ho := a["handed_over"])["sessions"]:
                lines.append(f"      handed over, not counted: {ho['packs']} packs while the model was down "
                             f"({', '.join(ho['reasons'])}), {ho['resolved']} resolved, by "
                             + ", ".join(f"{g} {n}" for g, n in ho["to"].items()))
            if (af := a["after_outside_failed"])["packs"]:
                lines.append(f"      already failed by an outside model, not in the rate: {af['packs']} packs, "
                             + ", ".join(f"{n} {o}" for o, n in af["outcomes"].items()) + f", {_usd(af['usd'])}")
            for reason, n in a["held"].items():
                lines.append(f"      held {n}: {reason}")
            for reason, s in a["skipped"].items():
                lines.append(f"      skipped {s['packs']} packs over {s['runs']} runs: {s['text']}")
            lt = a["later"]
            if lt.get("known") and lt.get("prs"):
                lines.append(f"      later: {lt['prs']} PRs ({lt['mature']} mature), {lt['reverted']} reverted, "
                             f"{lt['harm_labelled']} harmful, {lt['harm_pending_label']} waiting for a label, "
                             f"{lt['came_back']} came back")
        if c.get("no_sessions_why"):
            lines.append(f"  {c['no_sessions_why']}")
        for p in c["pairs"]:
            lines.append(f"  {p['a']} vs {p['b']}: {p['state']}. {p['text']}")
    return "\n".join(lines)


def render_assign(a: dict[str, Any]) -> str:
    lines = [f"{a['pack_id']} ({a['repo']}, {a['severity']}, {a['status']}): tier {a['tier']}"]
    if a["excluded"]:
        lines.append(f"  never split: {a['excluded']}")
    for s in a["steps"]:
        lines.append(f"  {s.get('comparison') or '-'}: {s['outcome']}" + (f" ({s['why']})" if s.get("why") else ""))
    r = a["loop_route"]
    if a["task_routing"]:
        lines.insert(1, f"  -> {a['agent'] or 'no model'}" + (f" ({a['model']})" if a["model"] else "") + f": {r['why']}")
    else:
        if not a["excluded"]:
            lines.append(f"  -> {a['agent']} ({a['model']})" + (f" by {a['comparison']}" if a["comparison"] else
                                                                 ", the tier's model: no comparison dealt it"))
        lines.append(f"  the pack loop now: {r['agent']} ({r['why']})")
    lines.append(f"  {a['deterministic']}")
    return "\n".join(lines)


def render_sample(s: dict[str, Any]) -> str:
    sizes = [a["sample_size"] for a in s["arms"] if a.get("sample_size") is not None]
    lines = [f"Sample for {s['comparison']} ({s['tier']}), {s['per_arm']} packs per arm"
             + (f" ({sum(sizes)} in all)" if sizes else "") + f". {s['note']}"]
    for a in s["arms"]:
        e = a["estimate_per_session"]
        took = (f"{len(a['packs']):>3} left of {a['sample_size']}, {a['available']} the loop would pick now"
                if a.get("sample_size") is not None else f"{len(a['packs']):>3} of {a['available']} available")
        lines.append(f"  {a['agent']:32} {took} · expected "
                     f"{_usd(a['expected_usd'])} (~{_usd(e['usd'])}/session: {e['basis']}) · at most "
                     f"{_usd(a['worst_usd'])} · {a['provider']} night budget {_usd(a['night_budget_usd'])}, "
                     f"{a['night_packs_per_severity']} packs/severity/night")
    lines.append(f"  total expected {_usd(s['expected_usd'])}, at most {_usd(s['worst_usd'])}")
    if s["detectable_gap_at_per_arm"] is not None:
        lines.append(f"  with {s['per_arm']} per arm, only a gap over ~{s['detectable_gap_at_per_arm'] * 100:.0f} points "
                     "in resolve rate would show (worst case, 50% rates)")
    if s["run"]:
        lines.append(f"  run it: {s['run']}")
    return "\n".join(lines)
