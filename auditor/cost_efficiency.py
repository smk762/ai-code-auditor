"""Cost efficiency (#546 task 7, #501 "value per model"): where token use could be cut without losing accuracy.

Every cost here sits beside an outcome measure, and nothing is ranked on cost alone. It is a view over the action
record (:mod:`auditor.action_record`), the pack-loop run logs, the pack index and pack feedback, rebuilt on every
read. **Cost never moves a rank**: nothing that gates, attributes or decides trust or autonomy imports this module
(``test_cost_efficiency::test_no_trust_or_autonomy_code_reads_cost``).

**Outcome buckets.** A pack-loop session, a CI fix session or a unit of interactive work ends in one of three:

=================== ==============================================================================================
``resolved``        The pack resolved with evidence (only ``validate_patch`` resolves) and is still resolved or
                    closed obsolete now. A session that opened a PR whose pack resolved later (the awaiting-evidence
                    pass) counts too. CI fix: the session pushed a fix, reran a flaky check
                    or posted a review, and the PR didn't stay blocked after it (:mod:`auditor.pr_fixes`).
``correct_verdict`` The finding was judged wrong (``wontfix`` or ``obsolete``) and the verdict stood: the pack is
                    still ``wontfix`` or ``obsolete`` now, never reopened by a person, an agent or pack GC.
``nothing``         Everything else: handed back, blocked, timed out, unverified, a validate that failed, or a
                    verdict later reopened. Only this bucket is waste.
=================== ==============================================================================================

Success is ``resolved`` + ``correct_verdict``. A stood ``wontfix`` is a correct outcome, not a failure; that it
"stood" is weak evidence (nobody may have looked again), so comparisons also show the resolved share alone.

**Cost.** ``usd`` is backed money only, as in the action record. For a pack-loop session that has both a ledger
figure and the run log's ``total_cost_usd``, the run log's is used: ledger rows written before #554 priced 1-hour
cache writes at the 5-minute rate (about 22% low); every corrected session is listed with both figures. Intervals
are each one-sided at 95% (:mod:`auditor.binomial`): 90% two-sided. Cost per success holds the mean cost per action
fixed and carries the success share's interval: ``mean / upper .. mean / lower``.

**Estimates** (``usd_estimate``) price work no ledger row backs, at API rates, and are never summed into ``usd``,
never written into an action record and never used in a verdict:

* a plan-billed pack-loop session: the run log's own figure (Claude Code's estimate at API prices);
* interactive work: one *unit* per agent and pack (its agent-token requests outside any pack-loop session, split
  where 12 hours pass with no request), priced at the mean backed pack-loop session cost of the same model, tier
  and outcome bucket (falling back to model and tier, then model, each with at least :data:`MIN_ESTIMATE_N`
  sessions); with no session of that model, another model's mean scaled by the ratio of list input prices
  (``spend_ledger.PRICES``). Its main weakness: interactive sessions are not pack-loop sessions (a person steers
  them, they run longer or shorter and often work several packs at once), so the estimate is an order of magnitude.

**Cheaper-model cells.** Within one action type and tier, each pair of models where one is cheaper: success share
and cost per success for each, the Newcombe interval of the difference, and one of ``cheaper model holds
accuracy`` (the whole interval above -10 points), ``cheaper model loses accuracy`` (the whole interval below 0) or
``insufficient``. Below the n per model that detects a 10-point difference (two-sided 5%, 80% power, at the observed
share) it is always ``insufficient``. Two arms of one hash-split comparison (``config/comparisons.yaml``, each pack
dealt by a hash of its id) are the randomised case, compared on that comparison's sessions only; every other pair is
observational. The paired report per comparison is ``auditor/comparison_report.py``.

**Size bands.** A session that names a PR (a pack-loop session's ``pr_url``, a CI run's ``url``) carries that PR's
size from the cache :mod:`auditor.pr_sizes` fills nightly: its own hand-written added lines, generated files and a
stack parent's lines left out (:mod:`auditor.diff_size`). ``efficiency_by_size`` is cost per success per action
type, model and band, tiers pooled; ``size_by_tier`` is how each tier's sessions spread over the bands. Tier is the
finding's severity, not the fix's size (in December 2026 the two barely moved together), and cost follows size
within a model, so a model handed smaller diffs within a tier looks cheaper for that alone. A PR's size is partly
the work's outcome too (a model that writes a smaller fix makes a smaller PR), so a band compares like with like but
is no verdict of its own. A session with no PR, or one not sized yet, has no band.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import statistics
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import action_record, binomial, diff_size
from auditor.action_record import ActionRecord
from auditor.fsutil import atomic_write_text

logger = logging.getLogger(__name__)

BUCKETS = ("resolved", "correct_verdict", "nothing")
SUCCESS = frozenset({"resolved", "correct_verdict"})
SESSION_TYPES = ("session", "ci_fix")
INTERACTIVE = "interactive"  # the action type a unit of interactive work is shown under
STOOD_VERDICT = frozenset({"wontfix", "obsolete"})
STOOD_RESOLVED = frozenset({"resolved", "obsolete"})
DEFAULT_DAYS = 30
UNIT_GAP = timedelta(hours=12)
MIN_ESTIMATE_N = 3
RULE_MIN_CLOSED = 5
MARGIN = 0.10  # the accuracy difference a cheaper model may not lose
ALPHA, POWER = 0.05, 0.80
SUCCESS_DEFINITIONS = {
    "session": "Pack-loop session. Resolved: the pack resolved with evidence (or the PR it opened resolved later) "
               "and is still resolved. Correct verdict: it closed the pack wontfix/obsolete and that stood (not "
               "reopened since). Nothing: handed back, blocked, unverified, failed, timed out, or a verdict "
               "reopened later. Success = resolved + correct verdict.",
    "ci_fix": "CI fix session. Resolved: it pushed a fix, reran a flaky check or posted a review, and the "
              "PR isn't known to have stayed blocked (sessions from before 2026-12-19 have no record of it). Nothing: "
              "the PR stayed blocked, it couldn't fix it, or it errored. No verdict bucket.",
    INTERACTIVE: "Interactive work outside the pack loop: one unit per agent and pack (requests with the agent's "
                 "own token, split after 12 quiet hours). Same buckets as a session, from the statuses and "
                 "validate_patch outcomes its requests wrote and the pack's status now. Never priced: its cost is "
                 "an estimate.",
}
# What could serve as the accuracy side of a lane that spends with no outcome measure. Prose, not a metric: a lane
# whose entry says "none today" has no measure to set its cost against.
LANE_MEASURES: dict[str, tuple[str, str]] = {
    "scan": ("exists, not joined",
             ("The outcome of the packs a scan emits: the share that end resolved with evidence against wontfix, per "
             "scanning model. Packs record their source (llm, semgrep …) but not the scan model or its ledger rows, "
             "so it can't be set against this spend yet.")),
    "wiki": ("none today", "No quality measure is recorded for wiki pages."),
    "eval": ("indirect",
             ("An eval is the cost of measuring something else: its gain is the harness change it judges (Agent "
             "trust, Spend vs gain), not an accuracy of its own.")),
    "judge": ("partly",
              ("classes: the class gold set scores each model (eval_classes.json); recurrence: the #336 judge was "
              "scored against hand labels; prose_rules: none. None is joined to this spend.")),
    "hunt": ("exists, not joined",
             ("The hunter eval's paired comparison (reports/hunter_eval) for the loop, and for both the share of its "
             "findings that end resolved with evidence. Not joined to this spend.")),
    "conductor": ("exists, not joined",
                  ("The night conductor's findings become packs: their resolved vs wontfix share would serve. Not "
                  "joined per model.")),
    "ask": ("none today", "No measure of answer quality is recorded."),
}


# ── statistics ───────────────────────────────────────────────────────────────

def share_interval(k: int, n: int, conf: float = binomial.CONF) -> list[float] | None:
    """The interval on k of n, each bound one-sided at *conf* (90% two-sided by default), or None for n = 0."""
    if n <= 0:
        return None
    lo, hi = binomial.interval(k, n, conf)
    return [round(lo, 4), round(hi, 4)]


def per_success(usd: float, k: int, n: int) -> tuple[float | None, list[float | None] | None]:
    """Cost per success of *n* priced actions costing *usd* in all, *k* of them successes, with the interval the
    success share's interval gives (mean cost held fixed). None when nothing succeeded or nothing was priced."""
    if n <= 0 or k <= 0:
        return None, None
    lo, hi = binomial.interval(k, n)
    mean = usd / n
    return round(usd / k, 4), [round(mean / hi, 4), round(mean / lo, 4) if lo > 0 else None]


def n_needed(p: float | None, delta: float = MARGIN, alpha: float = ALPHA, power: float = POWER) -> int:
    """Actions per model to detect a *delta* drop in a success share around *p* (two-sided *alpha*, *power*): the
    normal approximation for two proportions. *p* None (no data) is taken at 0.5, the worst case."""
    p1 = 0.5 if p is None else min(max(p, delta), 1.0)
    p2 = p1 - delta
    pbar = (p1 + p2) / 2
    z = statistics.NormalDist()
    za, zb = z.inv_cdf(1 - alpha / 2), z.inv_cdf(power)
    num = za * math.sqrt(2 * pbar * (1 - pbar)) + zb * math.sqrt(p1 * (1 - p1) + p2 * (1 - p2))
    return math.ceil(num * num / (delta * delta))


def diff_interval(k1: int, n1: int, k2: int, n2: int) -> list[float]:
    """Newcombe's interval for share1 - share2 from each share's own interval (90% two-sided)."""
    lo, hi = diff_bounds((k1 / n1, *binomial.interval(k1, n1)), (k2 / n2, *binomial.interval(k2, n2)))
    return [round(lo, 4), round(hi, 4)]


def diff_bounds(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float]:
    """The interval on a - b from each estimate's own (value, low, high)."""
    (p1, l1, u1), (p2, l2, u2) = a, b
    d = p1 - p2
    return d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)


def mean_interval(xs: list[float]) -> tuple[float, list[float] | None]:
    """The mean of *xs* and a normal-approximation 95% interval on it (None below 2 values). No values have no
    mean: NaN."""
    if not xs:
        return math.nan, None
    m = statistics.fmean(xs)
    if len(xs) < 2:
        return m, None
    half = 1.96 * statistics.stdev(xs) / math.sqrt(len(xs))
    return m, [max(0.0, m - half), m + half]


def input_price(model: str | None) -> float | None:
    """A model's list input price ($ per 1M), or None for one ``spend_ledger.PRICES`` doesn't hold."""
    from auditor.spend_ledger import PRICES

    rates = PRICES.get(str(model or ""))
    return rates[0] if rates else None


# ── what each piece of work achieved ─────────────────────────────────────────

@dataclass
class Work:
    """One session or unit of interactive work, its bucket and what it cost."""
    kind: str  # session | ci_fix | interactive
    id: str
    at: datetime
    agent: str
    model: str | None
    tier: str | None
    repo: str | None
    pack_id: str | None
    bucket: str
    cause: str | None
    billing: str
    usd: float | None = None  # backed money only
    cost_basis: str | None = None
    usd_estimate: float | None = None
    estimate_basis: str | None = None
    estimate_n: int | None = None
    estimate_interval: list[float] | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    comparison: str = ""  # the hash-split comparison that dealt the session's pack (auditor/comparisons.py)
    refused: bool = False  # its provider refused it outright before any work (pack_loop.refused_outright)
    outside_failed: bool = False  # an outside model had already failed the pack when this session got it
    title: str = ""
    pr_url: str = ""  # the PR the session worked on, when it names one
    added: int | None = None  # that PR's own hand-written added lines (auditor/pr_sizes.py), when sized
    size_band: str | None = None

    @property
    def success(self) -> bool:
        return self.bucket in SUCCESS


def _result_word(row: dict[str, Any]) -> str:
    m = re.match(r"RESULT:\s*([a-z_]+)", str(row.get("result_line") or ""))
    return m.group(1) if m else ""


def _validate_cause(reqs: Iterable[ActionRecord]) -> tuple[str | None, str | None]:
    """(cause, outcome) of the furthest validate_patch run among *reqs*."""
    best: tuple[str | None, str | None] = (None, None)
    for r in reqs:
        if r.action_type != "validate":
            continue
        if r.outcome in ("resolved",):
            return None, "resolved"
        if r.outcome == "unverified":
            best = (f"unverified: {r.error_class or 'unknown'}", "unverified")
        elif r.outcome in ("failed", "not_applied", "tripwire") and best[1] != "unverified":
            best = (f"validate {r.outcome}", r.outcome)
    return best


def classify_session(rec: ActionRecord, row: dict[str, Any], now_status: str, reqs: list[ActionRecord],
                     feedback: list[dict[str, Any]]) -> tuple[str, str | None]:
    """(bucket, cause) of one pack-loop session: what it left the pack as, checked against the pack now."""
    after = str(rec.outcome or "")
    if after == "resolved" or (row.get("pr_url") and now_status == "resolved"):
        return ("resolved", None) if now_status in STOOD_RESOLVED else ("nothing", "resolution reopened")
    if after in STOOD_VERDICT:
        return ("correct_verdict", None) if now_status in STOOD_VERDICT else ("nothing", "verdict reopened")
    if rec.error_class:
        return "nothing", f"session {rec.error_class}"
    word = _result_word(row)
    if word == "blocked":
        cats = [str(f.get("category") or "") for f in feedback if str(f.get("category") or "").startswith("blocked")
                or f.get("category") == "too_big"]
        return "nothing", f"blocked: {cats[-1]}" if cats else "blocked"
    cause, _ = _validate_cause(reqs)
    if cause:
        return "nothing", cause
    if after == "unverified" or word == "unverified":
        return "nothing", "unverified: no run in the window"
    if word == "gave_up":
        return "nothing", "gave up, pack left open"
    return "nothing", "no result"


def classify_ci(rec: ActionRecord, outcome: str = "") -> tuple[str, str | None]:
    """*outcome* is what became of the PR after the session (:func:`auditor.pr_fixes.judge`), "" when not known."""
    if rec.success and outcome == "still_blocked":
        return "nothing", "the PR stayed blocked"
    if rec.success:
        return "resolved", None
    return "nothing", (f"session {rec.error_class}" if rec.error_class and rec.error_class != "cant_fix"
                       else "can't fix")


def classify_unit(statuses: list[str], attempts: list[tuple[str, str | None]], now_status: str
                  ) -> tuple[str, str | None]:
    """(bucket, cause) of a unit of interactive work on one pack: the statuses its requests wrote on that pack, in
    order, and its validate_patch attempts there as (outcome, cause)."""
    outs = [o for o, _ in attempts]
    last = statuses[-1] if statuses else ""
    if "resolved" in statuses or "resolved" in outs:
        return ("resolved", None) if now_status in STOOD_RESOLVED else ("nothing", "resolution reopened")
    if last in STOOD_VERDICT:
        return ("correct_verdict", None) if now_status in STOOD_VERDICT else ("nothing", "verdict reopened")
    if "unverified" in outs or last == "unverified":
        cause = next((c for o, c in reversed(attempts) if o == "unverified" and c), None)
        return "nothing", f"unverified: {cause or 'unknown'}"
    if any(o in ("failed", "not_applied", "tripwire") for o in outs):
        return "nothing", "validate failed"
    if last == "open":
        return "nothing", "handed back"
    return "nothing", "no verdict recorded"


def _iso_week(at: datetime) -> str:
    y, w, _ = at.isocalendar()
    return f"{y}-W{w:02d}"


def _at(rec: ActionRecord) -> datetime:
    return datetime.fromisoformat(rec.at)


def _when(raw: Any) -> datetime | None:
    """An ISO timestamp as an aware datetime (naive ones are UTC), or None when it doesn't parse."""
    try:
        at = datetime.fromisoformat(str(raw or ""))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _session_feedback(feedback: list[dict[str, Any]], start: datetime | None,
                      next_start: datetime | None) -> list[dict[str, Any]]:
    """The feedback given during one session: from its start up to the start of the pack's next session."""
    if start is None:
        return []
    win = []
    for f in feedback:
        at = _when(f.get("at"))
        if at is not None and start <= at and (next_start is None or at < next_start):
            win.append(f)
    return win


def collect(recs: list[ActionRecord], *, loop_runs: list[dict[str, Any]], index: dict[str, dict[str, Any]],
            feedback: dict[str, list[dict[str, Any]]], packs: Iterable[dict[str, Any]] = (),
            pr_outcomes: dict[str, str] | None = None, ci_urls: dict[str, str] | None = None,
            sizes: dict[str, dict[str, Any]] | None = None) -> tuple[list[Work], list[dict[str, Any]]]:
    """Every session and unit of interactive work in *recs*, classified, with backed cost (run log preferred over
    the ledger); and the sessions whose ledger figure the run log corrected. *ci_urls* is each CI run's PR by
    session id, *sizes* the :mod:`auditor.pr_sizes` cache."""
    from auditor.pack_loop import refused_outright

    by_sid: dict[str, dict[str, Any]] = {}
    by_start: dict[tuple[str, str], dict[str, Any]] = {}
    for row in loop_runs:
        if row.get("preflight"):
            continue
        pid = str((row.get("pick") or {}).get("id") or row.get("pack_id") or "")
        if sid := str(row.get("session_id") or ""):
            by_sid[sid] = row
        by_start[(pid, str(row.get("started_at") or "")[:19])] = row
    reqs_of: dict[str, list[ActionRecord]] = defaultdict(list)
    for r in recs:
        if r.source == "action_log" and r.session_id:
            reqs_of[r.session_id].append(r)
    loop_sids = {r.session_id for r in recs if r.action_type in SESSION_TYPES and r.session_id}

    # each session's feedback window closes where the next session on the same pack starts
    starts: dict[str, list[datetime]] = defaultdict(list)
    for r in recs:
        if r.action_type == "session" and (at := _when(r.at)) is not None:
            starts[r.pack_id or ""].append(at)
    for xs in starts.values():
        xs.sort()

    out: list[Work] = []
    corrections: list[dict[str, Any]] = []
    used_run_costs: set[int] = set()
    for r in recs:
        if r.action_type not in SESSION_TYPES:
            continue
        usd, basis = r.usd, r.cost_basis
        row = {}
        run_usd = 0.0
        if r.action_type == "session":
            now_status = str((index.get(r.pack_id or "") or {}).get("status") or "")
            row = by_sid.get(r.session_id or "") or by_start.get((r.pack_id or "", r.at[:19])) or {}
            start = _when(r.at)
            next_start = next((t for t in starts.get(r.pack_id or "", []) if start is not None and t > start), None)
            win = _session_feedback(feedback.get(r.pack_id or "", []), start, next_start)
            bucket, cause = classify_session(r, row, now_status, reqs_of.get(r.session_id or "", []), win)
            if row and id(row) not in used_run_costs:
                run_usd = float(row.get("cost_usd") or 0)
                if run_usd > 0:
                    used_run_costs.add(id(row))
            if r.billing == "api" and basis == "ledger" and run_usd > 0 and abs(run_usd - (usd or 0)) > 1e-6:
                corrections.append({"session_id": r.session_id, "pack_id": r.pack_id, "at": r.at,
                                    "ledger_usd": usd, "run_log_usd": round(run_usd, 6)})
                usd, basis = round(run_usd, 6), "run_log"
        else:
            bucket, cause = classify_ci(r, (pr_outcomes or {}).get(r.session_id or r.at, ""))
        w = Work(kind=r.action_type, id=r.id, at=_at(r), agent=r.agent, model=r.model, tier=r.tier,
                 repo=str((index.get(r.pack_id or "") or {}).get("repo") or "") or r.repo,
                 pack_id=r.pack_id, bucket=bucket, cause=cause, billing=r.billing, usd=usd, cost_basis=basis,
                 tokens_in=r.tokens_in, tokens_out=r.tokens_out,
                 comparison=str(row.get("comparison") or ""),
                 refused=r.action_type == "session" and refused_outright(row),
                 outside_failed=bool((row.get("pick") or {}).get("outside_failed")),
                 title=str((index.get(r.pack_id or "") or {}).get("title") or ""),
                 pr_url=str(row.get("pr_url") or "") if r.action_type == "session"
                 else (ci_urls or {}).get(r.session_id or "", ""))
        if (sz := (sizes or {}).get(w.pr_url)) and isinstance(sz.get("added"), int):
            w.added, w.size_band = sz["added"], diff_size.band(sz["added"])
        if r.action_type == "session" and r.billing == "plan" and run_usd > 0:
            w.usd_estimate, w.estimate_basis, w.estimate_n = round(run_usd, 6), "run log (Claude Code's figure)", 1
        out.append(w)

    # interactive units: an agent's own-token requests on a pack, outside every pack-loop session. A request may
    # touch several packs (one validate_patch run resolves each pack it names): the packs' history and attempts,
    # by request id, say which and what it wrote on each.
    wrote: dict[str, list[tuple[str, str]]] = defaultdict(list)
    tried: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
    for p in packs:
        pid = str(p.get("id") or "")
        for h in p.get("history") or []:
            if rid := str(h.get("request") or ""):
                wrote[rid].append((pid, str(h.get("status") or "")))
        for a in p.get("attempts") or []:
            if rid := str(a.get("request") or ""):
                outcome, cause = action_record._validate_outcome([a], {})
                tried[rid].append((pid, str(outcome or ""), cause))
    chains: dict[tuple[str, str], list[ActionRecord]] = defaultdict(list)
    for r in recs:
        if r.source != "action_log" or r.model is None or r.session_id in loop_sids:
            continue
        rid = r.request_id or ""
        for pid in dict.fromkeys([*([r.pack_id] if r.pack_id else []), *(p for p, _ in wrote.get(rid, [])),
                                  *(p for p, _, _ in tried.get(rid, []))]):
            chains[(r.agent, pid)].append(r)
    for (agent, pid), rs in chains.items():
        rs.sort(key=_at)
        unit: list[ActionRecord] = []
        for nxt in [*rs, None]:
            if unit and (nxt is None or _at(nxt) - _at(unit[-1]) > UNIT_GAP):
                e = index.get(pid) or {}
                rids = [x.request_id or "" for x in unit]
                statuses = [st for rid in rids for p, st in wrote.get(rid, []) if p == pid]
                attempts = [(o, c) for rid in rids for p, o, c in tried.get(rid, []) if p == pid]
                bucket, cause = classify_unit(statuses, attempts, str(e.get("status") or ""))
                first = unit[0]
                out.append(Work(kind=INTERACTIVE, id=f"unit:{agent}:{pid}:{first.at}", at=_at(first), agent=agent,
                                model=first.model, tier=action_record.risk_tier(e.get("severity")) if e else first.tier,
                                repo=str(e.get("repo") or "") or first.repo, pack_id=pid, bucket=bucket, cause=cause,
                                billing="unknown", title=str(e.get("title") or "")))
                unit = []
            if nxt is not None:
                unit.append(nxt)
    out.sort(key=lambda w: (w.at, w.id))
    return out, corrections


# ── estimates ────────────────────────────────────────────────────────────────

def comparables(work: list[Work]) -> dict[tuple[str | None, str | None, str | None], list[float]]:
    """Backed pack-loop session costs by (model, tier, bucket), (model, tier, None) and (model, None, None). A
    session charged at its cap is an upper bound, not a cost: left out."""
    out: dict[tuple[str | None, str | None, str | None], list[float]] = defaultdict(list)
    for w in work:
        if w.kind != "session" or w.usd is None or w.cost_basis == "cap" or w.billing != "api":
            continue
        # a session with no bucket (or no tier) would land on one key two or three times: once each
        for key in dict.fromkeys(((w.model, w.tier, w.bucket), (w.model, w.tier, None), (w.model, None, None))):
            out[key].append(w.usd)
    return out


def estimate(model: str | None, tier: str | None, bucket: str,
             comp: dict[tuple[str | None, str | None, str | None], list[float]]) -> dict[str, Any] | None:
    """The estimated API cost of one unit of work: the mean backed session cost of its model, tier and bucket,
    falling back to model and tier, then model; else another model's, scaled by list input price. None when
    nothing comparable is priced."""
    chain = (((tier, bucket), "same model, tier and outcome"), ((tier, None), "same model and tier"),
             ((None, None), "same model"))

    def look(m: str | None, scale: float, suffix: str) -> dict[str, Any] | None:
        for (t, b), label in chain:
            xs = comp.get((m, t, b), [])
            if len(xs) >= MIN_ESTIMATE_N:
                mean, ci = mean_interval(xs)
                return {"usd": round(mean * scale, 6), "interval": [round(x * scale, 6) for x in ci] if ci else None,
                        "n": len(xs), "basis": f"{label}{suffix}"}
        return None

    if (got := look(model, 1.0, "")) is not None:
        return got
    mine = input_price(model)
    if mine is None:
        return None
    models = sorted({m for m, t, b in comp if t is None and b is None and m != model and input_price(m)},
                    key=lambda m: (-len(comp[(m, None, None)]), str(m)))  # by name on a tie, not by set order
    for ref in models:
        ratio = mine / float(input_price(ref) or 1)
        if (got := look(ref, ratio, f" of {ref}, scaled x{ratio:.3g} by list input price")) is not None:
            return got
    return None


def apply_estimates(work: list[Work]) -> dict[tuple[str | None, str | None, str | None], list[float]]:
    comp = comparables(work)
    for w in work:
        if w.kind != INTERACTIVE:
            continue
        if (e := estimate(w.model, w.tier, w.bucket, comp)) is not None:
            w.usd_estimate, w.estimate_interval, w.estimate_n, w.estimate_basis = (e["usd"], e["interval"], e["n"],
                                                                                    e["basis"])
    return comp


# ── the tables ───────────────────────────────────────────────────────────────

def _sum(xs: Iterable[float | int | None]) -> float | None:
    vals = [x for x in xs if x is not None]
    return round(sum(vals), 4) if vals else None


def efficiency_rows(work: list[Work], *, by_agent: bool = False, by_size: bool = False) -> list[dict[str, Any]]:
    """Table 1: per action type × model × tier, outcomes, backed cost and cost per success, beside the estimate.
    *by_agent*: per action type × agent × model × tier instead (each row also names its ``agent``), the cost the
    trust page shows beside each unit (``auditor/trust_status.py``). *by_size*: per action type × model × size
    band, tiers pooled (``tier`` None, each row names its ``size_band``), of the work with a band only."""
    groups: dict[tuple[str, str | None, str | None, str | None], list[Work]] = defaultdict(list)
    for w in work:
        if by_size and w.size_band is None:
            continue
        groups[(w.kind, w.agent if by_agent else None, w.model, w.size_band if by_size else w.tier)].append(w)
    rows: list[dict[str, Any]] = []
    for (kind, agent, model, cell), ws in groups.items():
        tier = None if by_size else cell
        n = len(ws)
        k = sum(w.success for w in ws)
        priced = [w for w in ws if w.usd is not None]
        usd = sum(w.usd or 0 for w in priced)
        cps, cps_ci = per_success(usd, sum(w.success for w in priced), len(priced))
        tok = [w for w in ws if w.tokens_in is not None]
        tok_k = sum(w.success for w in tok)
        est = [w for w in ws if w.usd_estimate is not None]
        rows.append({
            "action_type": kind, **({"agent": agent} if by_agent else {}), "model": model, "tier": tier,
            **({"size_band": cell} if by_size else {}), "n": n,
            **{b: sum(w.bucket == b for w in ws) for b in BUCKETS},
            "success_share": round(k / n, 4) if n else None, "success_interval": share_interval(k, n),
            "resolved_share": round(sum(w.bucket == "resolved" for w in ws) / n, 4) if n else None,
            "priced": len(priced), "priced_share": round(len(priced) / n, 4) if n else None,
            "usd": round(usd, 4) if priced else None, "mean_usd": round(usd / len(priced), 4) if priced else None,
            "usd_per_success": cps, "usd_per_success_interval": cps_ci,
            "tokens_in": _sum(w.tokens_in for w in tok), "tokens_out": _sum(w.tokens_out for w in tok),
            "tokens_per_success": round(sum((w.tokens_in or 0) + (w.tokens_out or 0) for w in tok) / tok_k)
            if tok_k else None,
            "usd_estimate": _sum(w.usd_estimate for w in est), "estimated": len(est),
            "estimate_per_success": round(sum(w.usd_estimate or 0 for w in est) / ek, 4)
            if (ek := sum(w.success for w in est)) else None,
        })
    order = {t: i for i, t in enumerate((*SESSION_TYPES, INTERACTIVE))}
    tiers = {t: i for i, t in enumerate(("HIGH", "MEDIUM", "LOW"))}
    bands = {b: i for i, b in enumerate(diff_size.BANDS)}
    rows.sort(key=lambda r: (order.get(r["action_type"], 9), tiers.get(r["tier"] or "", 9),
                             str(r["model"] or "") if by_size else "", bands.get(r.get("size_band") or "", 9),
                             -r["n"]))
    return rows


def size_by_tier(work: list[Work]) -> list[dict[str, Any]]:
    """Per action type and tier: how many sessions name a PR, how many of those are sized, the sized ones per
    band, and the median and 90th percentile of their own added lines. Interactive units name no PR."""
    groups: dict[tuple[str, str | None], list[Work]] = defaultdict(list)
    for w in work:
        if w.kind in SESSION_TYPES:
            groups[(w.kind, w.tier)].append(w)
    rows = []
    tiers = {t: i for i, t in enumerate(("HIGH", "MEDIUM", "LOW"))}
    for (kind, tier), ws in sorted(groups.items(), key=lambda kv: (SESSION_TYPES.index(kv[0][0]),
                                                                  tiers.get(kv[0][1] or "", 9))):
        sized = sorted(w.added for w in ws if w.added is not None)
        rows.append({"action_type": kind, "tier": tier, "n": len(ws), "with_pr": sum(bool(w.pr_url) for w in ws),
                     "sized": len(sized), "bands": {b: sum(w.size_band == b for w in ws) for b in diff_size.BANDS},
                     "median_added": statistics.median(sized) if sized else None,
                     # nearest rank: the 90th percentile of n sizes is the ceil(0.9n)-th, so 10 sizes give the 9th
                     "p90_added": sized[max(0, (9 * len(sized) + 9) // 10 - 1)] if sized else None})
    return rows


def waste(work: list[Work]) -> dict[str, Any]:
    """Bucket ``nothing`` by cause: backed spend and, apart, the estimate. Ordered by how often, then backed spend."""
    by: dict[str, dict[str, Any]] = {}
    for w in work:
        if w.bucket != "nothing":
            continue
        g = by.setdefault(w.cause or "unknown", {"cause": w.cause or "unknown", "sessions": 0, "units": 0,
                                                 "usd": 0.0, "priced": 0, "usd_estimate": 0.0, "estimated": 0})
        g["units" if w.kind == INTERACTIVE else "sessions"] += 1
        if w.usd is not None:
            g["usd"] += w.usd
            g["priced"] += 1
        if w.usd_estimate is not None:
            g["usd_estimate"] += w.usd_estimate
            g["estimated"] += 1
    rows = sorted(by.values(), key=lambda g: (-(g["sessions"] + g["units"]), -g["usd"]))
    for g in rows:
        g["usd"] = round(g["usd"], 4) if g["priced"] else None
        g["usd_estimate"] = round(g["usd_estimate"], 4) if g["estimated"] else None
    sessions = [w for w in work if w.kind in SESSION_TYPES]
    backed = sum(w.usd or 0 for w in sessions)
    wasted = sum(w.usd or 0 for w in sessions if w.bucket == "nothing")
    return {"by_cause": rows, "session_usd": round(backed, 4), "wasted_usd": round(wasted, 4),
            "wasted_share": round(wasted / backed, 4) if backed else None,
            "sessions": len(sessions), "wasted_sessions": sum(w.bucket == "nothing" for w in sessions)}


def _excluded(rule: str, excluded: list[str]) -> bool:
    return any(rule == x or x.endswith("." + rule) or rule.endswith("." + x) for x in excluded)


def repeat_offenders(work: list[Work], index: dict[str, dict[str, Any]], excluded: list[str]) -> list[dict[str, Any]]:
    """Scanner rules worked again in a repo after a sibling pack of the same rule there had been closed wontfix:
    per (rule, repo), the work that came after, what it ended as, and what it cost. Ordered by how often."""
    from auditor.finding_match import is_rule_id

    closed: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)  # (repo, rule) -> [(at, pack id)]
    packs: dict[tuple[str, str], int] = defaultdict(int)
    for pid, e in index.items():
        title = str(e.get("title") or "")
        if not is_rule_id(title):
            continue
        key = (str(e.get("repo") or ""), title)
        packs[key] += 1
        if e.get("status") == "wontfix":
            closed[key].append((str(e.get("status_updated_at") or ""), pid))
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for w in work:
        if w.kind == "ci_fix" or not w.pack_id or not is_rule_id(w.title):
            continue
        key = (w.repo or "", w.title)
        start = w.at.isoformat()
        if not any(at and at < start and pid != w.pack_id for at, pid in closed.get(key, [])):
            continue
        g = rows.setdefault(key, {"rule": w.title, "repo": w.repo, "sessions": 0, "units": 0, "wontfix": 0,
                                  "resolved": 0, "nothing": 0, "usd": None, "usd_estimate": None,
                                  "packs": packs[key], "packs_wontfix": len(closed[key]),
                                  "excluded_now": _excluded(w.title, excluded)})
        g["units" if w.kind == INTERACTIVE else "sessions"] += 1
        g["wontfix" if w.bucket == "correct_verdict" else w.bucket] += 1
        if w.usd is not None:
            g["usd"] = round((g["usd"] or 0) + w.usd, 4)
        if w.usd_estimate is not None:
            g["usd_estimate"] = round((g["usd_estimate"] or 0) + w.usd_estimate, 4)
    return sorted(rows.values(), key=lambda g: (-(g["sessions"] + g["units"]), -(g["usd"] or 0), g["rule"]))


def rule_outcomes(index: dict[str, dict[str, Any]], excluded: list[str], *, min_closed: int = RULE_MIN_CLOSED
                  ) -> list[dict[str, Any]]:
    """Every scanner rule still in the scans with at least *min_closed* packs closed (all time, every repo): how
    many were judged wrong (wontfix) against resolved, with the interval on the wontfix share, and how many are still
    open. A rule agents almost always close wontfix is a scanner curation question, and its open packs are spend to
    come. Ordered by the lower bound of the wontfix share: an accuracy measure, not cost."""
    from auditor.finding_match import is_rule_id

    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for e in index.values():
        title = str(e.get("title") or "")
        if is_rule_id(title) and not _excluded(title, excluded):
            counts[title][str(e.get("status") or "")] += 1
    out = []
    for rule, c in counts.items():
        closed = c["wontfix"] + c["resolved"]
        if closed < min_closed:
            continue
        ci = share_interval(c["wontfix"], closed)
        out.append({"rule": rule, "closed": closed, "wontfix": c["wontfix"], "resolved": c["resolved"],
                    "open": c["open"] + c["unverified"], "wontfix_share": round(c["wontfix"] / closed, 4),
                    "wontfix_interval": ci})
    return sorted(out, key=lambda r: (-(r["wontfix_interval"] or [0])[0], -r["closed"], r["rule"]))


def tier_models() -> dict[str, list[str]]:
    """The models the pack loop routes each tier to: ``pack_loop.route``'s for HIGH, and for a split tier its
    comparisons' arms and the tier's model (``config/comparisons.yaml``)."""
    from auditor import comparisons
    from auditor.pack_loop import TIER_MODEL, Pick, route

    sev: dict[str, str] = {}
    for severity, risk in action_record.SEVERITY_TIERS.items():  # a severity of each tier, by the record's mapping
        sev.setdefault(risk, severity)
    out: dict[str, list[str]] = {}
    for tier, s in sev.items():
        if tier in TIER_MODEL:
            out[tier] = sorted({TIER_MODEL[tier], *(a.model for c in comparisons.for_tier(tier) for a in c.arms)})
        else:
            out[tier] = [route(Pick(id="pack-cost-efficiency-0", repo="", severity=s, score=0.0, status="open",
                                    checkout="")).model]
    return out


def _randomised(tier: str, cheap: str, dear: str) -> Any:
    """The first comparison of *tier* with both models as arms, or None: its sessions are a randomised pair. A
    standing split comes before a fixed-sample test (``sample:``), which ``ai-audit compare report`` reads on its own."""
    from auditor import comparisons

    both = [c for c in comparisons.for_tier(tier) if {cheap, dear} <= {a.model for a in c.arms}]
    return next((c for c in both if not c.sample), both[0] if both else None)


def _dealt(c: Any, w: Work) -> bool:
    """*w* is a session of comparison *c* on a pack *c* dealt to *w*'s own model, and no outside model had failed the
    pack before (Claude's arms get most of those: ``comparison_report.arm_report`` keeps them apart too). Nor, in a fixed
    sample, one its provider refused outright: that is no attempt there."""
    from auditor import comparisons

    arm = comparisons.deal(c, w.pack_id or "")
    return w.comparison == c.name and not w.outside_failed and not (c.sample and w.refused) and arm is not None and arm.model == w.model


def _side(ws: list[Work]) -> dict[str, Any]:
    n = len(ws)
    k = sum(w.success for w in ws)
    priced = [w for w in ws if w.usd is not None]
    cps, ci = per_success(sum(w.usd or 0 for w in priced), sum(w.success for w in priced), len(priced))
    return {"n": n, "successes": k, "success_share": round(k / n, 4) if n else None,
            "resolved": sum(w.bucket == "resolved" for w in ws),
            "resolved_share": round(sum(w.bucket == "resolved" for w in ws) / n, 4) if n else None,
            "priced": len(priced), "usd_per_success": cps, "usd_per_success_interval": ci}


def _verdict(cheap: dict[str, Any], dear: dict[str, Any], need: int) -> tuple[str, list[float] | None]:
    """The plain verdict on one measure, and the difference's interval when there is enough to give one."""
    n1, n2 = cheap["n"], dear["n"]
    if min(n1, n2) < need:
        return f"insufficient (n={n1} vs {n2}, need {need} each)", None
    ci = diff_interval(cheap["successes"], n1, dear["successes"], n2)
    if ci[1] < 0:
        return "cheaper model loses accuracy", ci
    if ci[0] > -MARGIN:
        return "cheaper model holds accuracy", ci
    return f"insufficient (n={n1} vs {n2}: the interval {ci[0]:+.2f}..{ci[1]:+.2f} spans the 10-point margin)", ci


def cheaper_model_cells(work: list[Work]) -> list[dict[str, Any]]:
    """Every (action type, tier, cheaper model, dearer model) the pack loop routes or has data for: both sides'
    success share and cost per success, and the verdict. Two arms of one comparison are compared on that
    comparison's sessions only (randomised by pack-id hash); every other pair is observational. Interactive work is
    never compared."""
    routed = tier_models()
    out = []
    for kind in SESSION_TYPES:
        ws = [w for w in work if w.kind == kind and w.tier]
        for tier in ("HIGH", "MEDIUM", "LOW"):
            here = [w for w in ws if w.tier == tier]
            models = sorted({*(w.model for w in here if w.model), *(routed.get(tier, []) if kind == "session"
                                                                       else [])},
                            # no price sorts last; a price of 0 (a free or local model) is the cheapest
                            key=lambda m: (p if (p := input_price(m)) is not None else 1e9, m))
            for i, cheap in enumerate(models):
                for dear in models[i + 1:]:
                    pc, pd = input_price(cheap), input_price(dear)
                    if pc is None or pd is None or pc >= pd:
                        continue
                    trial = _randomised(tier, cheap, dear) if kind == "session" else None
                    pick = [w for w in here if trial is None or _dealt(trial, w)]
                    a = _side([w for w in pick if w.model == cheap])
                    b = _side([w for w in pick if w.model == dear])
                    total = a["n"] + b["n"]
                    need = max(n_needed((a["successes"] + b["successes"]) / total if total else None),
                               n_needed((a["resolved"] + b["resolved"]) / total if total else None))
                    v_success, ci = _verdict(a, b, need)
                    v_res, ci_r = _verdict({**a, "successes": a["resolved"]}, {**b, "successes": b["resolved"]},
                                           need)
                    # the worse of the two measures: a cheap model that only says wontfix must not "hold"
                    both = (v_success, v_res)
                    verdict = ("cheaper model loses accuracy" if any("loses" in v for v in both)
                               else "cheaper model holds accuracy" if all("holds" in v for v in both)
                               else next(v for v in both if v.startswith("insufficient")))
                    out.append({"action_type": kind, "tier": tier, "cheaper": cheap, "dearer": dear,
                                "design": f"randomised ({trial.name}, pack-id hash)" if trial else "observational",
                                "cheaper_side": a, "dearer_side": b, "n_needed": need,
                                "success_diff_interval": ci, "resolved_diff_interval": ci_r,
                                "verdict_success": v_success, "verdict_resolved": v_res, "verdict": verdict,
                                "price_ratio": round(pc / pd, 4)})
    return out


def lane_types_needing_measures(lane_types: dict[str, str] | None = None) -> set[str]:
    """Every action type a ledger lane is typed as, but the pack loop's own (``action_record.SESSION_LANES``, whose
    lanes carry a session's outcomes and are measured here): these are the lanes whose spend has no outcome measure,
    so each must say in :data:`LANE_MEASURES` what could serve. The excluded type is read from ``LANE_TYPES`` so
    retyping a session lane cannot leave its type out of ``LANE_MEASURES`` unnoticed."""
    table = action_record.LANE_TYPES if lane_types is None else lane_types
    return set(table.values()) - {table[lane] for lane in action_record.SESSION_LANES if lane in table}


def lanes_without_outcome(recs: list[ActionRecord]) -> list[dict[str, Any]]:
    """Every ledger action type that spends with no outcome measure here: its spend, models and what could serve."""
    lanes: dict[str, list[str]] = defaultdict(list)
    for lane, kind in action_record.LANE_TYPES.items():
        lanes[kind].append(lane)
    by: dict[str, dict[str, Any]] = {}
    for r in recs:
        if r.source != "ledger" or r.action_type in SESSION_TYPES:
            continue
        g = by.setdefault(r.action_type, {"action_type": r.action_type, "lanes": sorted(lanes[r.action_type]),
                                          "calls": 0, "usd": 0.0, "by_model": defaultdict(float)})
        g["calls"] += 1
        g["usd"] += r.usd or 0
        g["by_model"][r.model or "manual"] += r.usd or 0
    out = []
    for t, g in by.items():
        status, text = LANE_MEASURES.get(t, ("none today", "No outcome measure is recorded."))
        out.append({**g, "usd": round(g["usd"], 4),
                    "by_model": {m: round(v, 4) for m, v in sorted(g["by_model"].items(), key=lambda x: -x[1])},
                    "measure": status, "could_serve": text})
    return sorted(out, key=lambda g: -g["usd"])


def estimates_by_agent_week(work: list[Work], recs: list[ActionRecord]) -> list[dict[str, Any]]:
    """Per agent and ISO week: backed spend, the estimate for plan-billed sessions and for interactive units (with
    its interval and the units it rests on). Estimates are never added to the backed column."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}

    def row(agent: str, at: datetime) -> dict[str, Any]:
        return rows.setdefault((agent, _iso_week(at)), {
            "agent": agent, "week": _iso_week(at), "usd": 0.0, "plan_sessions": 0, "plan_estimate_usd": 0.0,
            "units": 0, "units_estimated": 0, "interactive_estimate_usd": 0.0, "interactive_low": 0.0,
            "interactive_high": 0.0, "interactive_interval_partial": False})

    for r in recs:  # the ledger's own rows (sessions are on their Work, with the corrected cost)
        if r.usd is not None and r.action_type not in SESSION_TYPES:
            row(r.agent, _at(r))["usd"] += r.usd
    for w in work:
        g = row(w.agent, w.at)
        if w.usd is not None:
            g["usd"] += w.usd
        if w.kind in SESSION_TYPES and w.billing == "plan":
            g["plan_sessions"] += 1
            g["plan_estimate_usd"] += w.usd_estimate or 0
        if w.kind == INTERACTIVE:
            g["units"] += 1
            if w.usd_estimate is not None:
                g["units_estimated"] += 1
                g["interactive_estimate_usd"] += w.usd_estimate
                lo, hi = w.estimate_interval or (None, None)
                if lo is None or hi is None:
                    g["interactive_interval_partial"] = True
                g["interactive_low"] += lo if lo is not None else w.usd_estimate
                g["interactive_high"] += hi if hi is not None else w.usd_estimate
    out = []
    for g in rows.values():
        for k in ("usd", "plan_estimate_usd", "interactive_estimate_usd", "interactive_low", "interactive_high"):
            g[k] = round(g[k], 4)
        out.append(g)
    return sorted(out, key=lambda g: (g["week"], g["agent"]), reverse=True)


def comparable_table(comp: dict[tuple[str | None, str | None, str | None], list[float]]) -> list[dict[str, Any]]:
    out = []
    for (m, t, b), xs in comp.items():
        if t is None or b is None:
            continue
        mean, ci = mean_interval(xs)
        out.append({"model": m, "tier": t, "bucket": b, "n": len(xs), "mean_usd": round(mean, 4),
                    "interval": [round(x, 4) for x in ci] if ci else None, "usable": len(xs) >= MIN_ESTIMATE_N})
    return sorted(out, key=lambda r: (str(r["model"]), str(r["tier"]), BUCKETS.index(r["bucket"])))


def _utc(at: datetime) -> datetime:
    """*at* as UTC. A naive datetime is UTC, the same rule as :func:`_when`."""
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def preflight_skips(loop_runs: list[dict[str, Any]], since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Picks the pre-flight skipped without a session ($0, :mod:`auditor.pack_preflight`), by reason.

    ``started_at`` is parsed and compared as a UTC time against ``[since, until)``. A row whose timestamp does not
    parse is skipped, not matched by its string form."""
    by: dict[str, int] = defaultdict(int)
    start, end = _utc(since), _utc(until)
    for row in loop_runs:
        if not row.get("preflight"):
            continue
        at = _when(row.get("started_at"))
        if at is not None and start <= _utc(at) < end:
            by[str(row["preflight"]).split(":", 1)[0][:80]] += 1
    return [{"reason": k, "skipped": v} for k, v in sorted(by.items(), key=lambda x: -x[1])]


def unpriced_models(work: list[Work]) -> list[dict[str, Any]]:
    """Models doing work here that ``spend_ledger.PRICES`` has no rate for: their work gets no estimate, and this
    says so rather than showing nothing. A price is added to PRICES by a person, never guessed here."""
    by: dict[str, dict[str, Any]] = {}
    for w in work:
        if w.model and input_price(w.model) is None:
            g = by.setdefault(w.model, {"model": w.model, "agents": set(), "items": 0, "kinds": set()})
            g["agents"].add(w.agent)
            g["items"] += 1
            g["kinds"].add(w.kind)
    return [{**g, "agents": sorted(g["agents"]), "kinds": sorted(g["kinds"])}
            for g in sorted(by.values(), key=lambda g: -g["items"])]


# ── the report ───────────────────────────────────────────────────────────────

def build(recs: list[ActionRecord], *, loop_runs: list[dict[str, Any]], index: dict[str, dict[str, Any]],
          feedback: dict[str, list[dict[str, Any]]], excluded_rules: list[str], since: datetime,
          until: datetime, packs: Iterable[dict[str, Any]] = (),
          pr_outcomes: dict[str, str] | None = None, ci_urls: dict[str, str] | None = None,
          sizes: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """The report from already-loaded sources. *pr_outcomes* is :func:`auditor.pr_fixes.outcomes`, *ci_urls*
    each CI run's PR by session id, *sizes* the :mod:`auditor.pr_sizes` cache."""
    work, corrections = collect(recs, loop_runs=loop_runs, index=index, feedback=feedback, packs=packs,
                                pr_outcomes=pr_outcomes, ci_urls=ci_urls, sizes=sizes)
    comp = apply_estimates(work)
    led = sum(c["ledger_usd"] or 0 for c in corrections)
    run = sum(c["run_log_usd"] for c in corrections)
    return {
        "since": since.isoformat(timespec="seconds"), "until": until.isoformat(timespec="seconds"),
        "definitions": SUCCESS_DEFINITIONS, "buckets": list(BUCKETS),
        "efficiency": efficiency_rows(work),
        "efficiency_by_agent": efficiency_rows(work, by_agent=True),
        "size_bands": list(diff_size.BANDS),
        "efficiency_by_size": efficiency_rows(work, by_size=True),
        "size_by_tier": size_by_tier(work),
        "waste": {**waste(work), "repeat_offenders": repeat_offenders(work, index, excluded_rules),
                  "rule_outcomes": rule_outcomes(index, excluded_rules),
                  "preflight_skips": preflight_skips(loop_runs, since, until)},
        "cheaper_model": cheaper_model_cells(work),
        "lanes_without_outcome": lanes_without_outcome(recs),
        "unpriced_models": unpriced_models(work),
        "estimates": {"by_agent_week": estimates_by_agent_week(work, recs), "comparables": comparable_table(comp),
                      "min_n": MIN_ESTIMATE_N,
                      "units": sum(w.kind == INTERACTIVE for w in work),
                      "units_estimated": sum(w.kind == INTERACTIVE and w.usd_estimate is not None for w in work)},
        "cost_basis": {
            "corrected_sessions": len(corrections), "ledger_usd": round(led, 4), "run_log_usd": round(run, 4),
            "ledger_low_by": round(1 - led / run, 4) if run else None, "sessions": corrections,
            "rule": "A pack-loop session with both a ledger figure and the run log's total_cost_usd is costed at the "
                    "run log's: ledger rows before #554 priced 1-hour cache writes at the 5-minute rate."},
        "method": {
            "intervals": "90% two-sided (each bound one-sided at 95%, auditor.binomial). Cost per success holds "
                         "the mean cost per action fixed and carries the success share's interval.",
            "verdict": f"Holds: the whole interval of (cheaper - dearer) success share above -{MARGIN * 100:.0f} "
                       f"points. Loses: the whole interval below 0. Otherwise, or below the n per model that detects "
                       f"a {MARGIN * 100:.0f}-point difference (two-sided {ALPHA:.0%}, {POWER:.0%} power), insufficient. "
                       "Judged on the success share and on the resolved share alone; the worse of the two stands.",
            "estimate": "Plan-billed sessions: the run log's own figure (Claude Code's estimate at API prices). "
                        "Interactive units: the mean backed pack-loop session cost of the same model, tier and "
                        f"outcome (then model and tier, then model; at least {MIN_ESTIMATE_N} sessions), else "
                        "another model's scaled by list input price. Never added to backed spend, never in a "
                        "verdict.",
            "estimate_weakness": "Interactive sessions are not pack-loop sessions: a person steers them, they run "
                                 "longer or shorter and often work several packs in one session, so a unit's "
                                 "estimate is an order of magnitude, not a bill. Scaling by input price ignores "
                                 "that a cheaper model may take more turns, and that Haiku's cache reads cost a "
                                 "larger share of its input price than Opus's.",
        },
    }


def report(output_dir: str | Path | None = None, *, since: datetime | None = None, until: datetime | None = None,
           ledger_path: str | Path | None = None) -> dict[str, Any]:
    """The cost efficiency report over ``[since, until)`` (default: the last :data:`DEFAULT_DAYS` days) from the
    real sources under *output_dir*. Read-only."""
    from auditor import action_log, agent_usage, pack_feedback, pr_fixes, pr_sizes
    from auditor.static_tools import semgrep_excludes

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    until = until or datetime.now(UTC)
    since = since or until - timedelta(days=DEFAULT_DAYS)
    index = action_record.load_index(out)
    packs = agent_usage.load_pack_records(out, since)
    loop = agent_usage.load_loop_runs(out)
    ci = action_record.load_ci_runs(out)
    led = action_record.load_ledger(since - timedelta(days=1), until, ledger_path)
    ids = {str(p.get("id")) for p in packs} | {str((r.get("pick") or {}).get("id") or "") for r in loop} | \
        {str(r.get("pack_id") or "") for r in ci}
    recs, unmapped = action_record.build(
        actions=action_log.read(out, tail_bytes=action_record.ACTION_LOG_TAIL_BYTES), packs=packs, loop_runs=loop,
        ci_runs=ci, ledger=led, index=index, since=since, until=until,
        security=action_record._security_flags(index, ids))
    worked = {r.pack_id for r in recs if r.pack_id and r.action_type in (*SESSION_TYPES, "claim", "validate")}
    feedback = {pid: pack_feedback.for_pack(out, pid) for pid in worked}
    rep = build(recs, loop_runs=loop, index=index, feedback=feedback, excluded_rules=semgrep_excludes()[0],
                since=since, until=until, packs=packs, pr_outcomes=pr_fixes.outcomes(out),
                ci_urls={str(r.get("session_id")): str(r.get("url") or "") for r in ci if r.get("session_id")},
                sizes=pr_sizes.load(out))
    return {**rep, "ledger_readable": led is not None, "unmapped": unmapped}


def parse_when(value: str | None, *, end: bool = False) -> datetime | None:
    """An ISO date or time (UTC without an offset); a bare date as an end means the end of that day."""
    return action_record._parse_when(value, end=end)


# ── the stored report: what the API serves ───────────────────────────────────

REPORT_NAME = "cost_efficiency.json"
REFRESH_TIMEOUT_S = 600


def refresh(output_dir: str | Path | None = None, *, ledger_path: str | Path | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    """Build the default window's report (the last :data:`DEFAULT_DAYS` days) and write it to
    ``<output_dir>/cost_efficiency.json`` with ``generated_at``. Building it is seconds of pure-Python work (every
    pack changed in the window is parsed), so the API serves this file and never builds it in its own process."""
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    now = now or datetime.now(UTC)
    rep = {"generated_at": now.isoformat(timespec="seconds"), "window_days": DEFAULT_DAYS,
           **report(out, until=now, ledger_path=ledger_path)}
    atomic_write_text(out / REPORT_NAME, json.dumps(rep, default=str) + "\n")
    return rep


def headline(rep: dict[str, Any]) -> dict[str, Any]:
    w = rep["waste"]
    return {"generated_at": rep.get("generated_at"), "sessions": w["sessions"], "wasted_sessions": w["wasted_sessions"],
            "session_usd": w["session_usd"], "wasted_usd": w["wasted_usd"]}


def refresh_quietly(output_dir: str | Path | None = None) -> dict[str, Any]:
    """Pipeline tail (after the trust metrics): never fail the caller over a report."""
    try:
        return headline(refresh(output_dir))
    except Exception as exc:  # pipeline tail: never fail the caller over a report
        logger.warning("cost efficiency refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:300]}


def refresh_isolated(output_dir: str | Path) -> dict[str, Any]:
    """:func:`refresh` in a child process, for the API: the build never runs in the server's own process.
    Raises TimeoutError past :data:`REFRESH_TIMEOUT_S` (the child is killed)."""
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    from concurrent.futures import TimeoutError as FutureTimeout

    from auditor.ui_topology import _reap

    ex = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"))
    try:
        # the child sees the env it inherits (the ledger path, the profile), and the output dir as an argument
        rep = ex.submit(refresh, str(output_dir)).result(timeout=REFRESH_TIMEOUT_S)
    except FutureTimeout:
        _reap(ex)
        raise TimeoutError(f"the cost efficiency build took over {REFRESH_TIMEOUT_S}s") from None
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
    if not isinstance(data, dict):
        return None
    # a report stored before the size bands has none of their keys until its next refresh: the page reads them
    for key in ("size_bands", "efficiency_by_size", "size_by_tier"):
        data.setdefault(key, [])
    return data


# ── text ─────────────────────────────────────────────────────────────────────

def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.0f}%"


def _ci(v: list[float | None] | None, fmt: Any = _usd) -> str:
    if not v:
        return ""
    return f" [{fmt(v[0])}..{fmt(v[1]) if v[1] is not None else 'inf'}]"


def _table(head: list[str], body: list[list[str]]) -> list[str]:
    if not body:
        return ["  (none)"]
    widths = [max(len(x) for x in col) for col in zip(head, *body, strict=True)]
    return ["  " + "  ".join(x.ljust(n) for x, n in zip(row, widths, strict=True)) for row in (head, *body)]


def render(rep: dict[str, Any]) -> str:
    """Plain text for ``ai-audit cost-efficiency``."""
    lines = [(f"Cost efficiency {rep['since'][:10]} to {rep['until'][:10]} UTC. Cost never moves a rank: this is for "
             "cutting tokens without losing accuracy.")]
    if not rep.get("ledger_readable", True):
        lines.append("spend ledger unreadable: only run-log figures are priced")
    lines += ["", ("Cost per successful outcome (success = resolved + correct verdict; 90% intervals; est. = "
              "estimated, never backed)")]
    lines += _table(["type", "model", "tier", "n", "res", "verd", "none", "ok%", "priced", "usd", "$/success",
                     "tok/success", "est. usd"],
                    [[r["action_type"], r["model"] or "-", r["tier"] or "-", str(r["n"]), str(r["resolved"]),
                      str(r["correct_verdict"]), str(r["nothing"]),
                      _pct(r["success_share"]) + _ci(r["success_interval"], _pct), f"{r['priced']}/{r['n']}",
                      _usd(r["usd"]), _usd(r["usd_per_success"]) + _ci(r["usd_per_success_interval"]),
                      f"{r['tokens_per_success']:,}" if r["tokens_per_success"] else "-", _usd(r["usd_estimate"])]
                     for r in rep["efficiency"]])
    if rep.get("efficiency_by_size"):
        lines += ["", ("Cost per successful outcome by the PR's own hand-written added lines (tiers pooled; generated "
                       "files and a stack parent's lines left out)")]
        lines += _table(["type", "model", "lines", "n", "ok%", "priced", "mean usd", "$/success"],
                        [[r["action_type"], r["model"] or "-", r["size_band"], str(r["n"]),
                          _pct(r["success_share"]), f"{r['priced']}/{r['n']}", _usd(r["mean_usd"]),
                          _usd(r["usd_per_success"]) + _ci(r["usd_per_success_interval"])]
                         for r in rep["efficiency_by_size"]])
    if rep.get("size_by_tier"):
        bands = rep.get("size_bands") or list(diff_size.BANDS)
        lines += ["", "Sessions per tier by the size of their PR"]
        lines += _table(["type", "tier", "n", "with PR", "sized", *bands, "median", "p90"],
                        [[r["action_type"], r["tier"] or "-", str(r["n"]), str(r["with_pr"]), str(r["sized"]),
                          *(str(r["bands"].get(b, 0)) for b in bands),
                          "-" if r["median_added"] is None else f"{r['median_added']:g}",
                          "-" if r["p90_added"] is None else str(r["p90_added"])] for r in rep["size_by_tier"]])
    w = rep["waste"]
    lines += ["", (f"Waste: {w['wasted_sessions']} of {w['sessions']} sessions resolved nothing, "
              f"{_usd(w['wasted_usd'])} of {_usd(w['session_usd'])} backed ({_pct(w['wasted_share'])})")]
    lines += _table(["cause", "sessions", "units", "usd", "est. usd"],
                    [[g["cause"], str(g["sessions"]), str(g["units"]), _usd(g["usd"]), _usd(g["usd_estimate"])]
                     for g in w["by_cause"]])
    lines += ["", "Scanner rules worked again after a sibling pack was closed wontfix in the same repo"]
    lines += _table(["rule", "repo", "sessions", "units", "wontfix", "resolved", "usd", "est. usd", "packs wontfix",
                     "excluded now"],
                    [[g["rule"], g["repo"] or "-", str(g["sessions"]), str(g["units"]), str(g["wontfix"]),
                      str(g["resolved"]), _usd(g["usd"]), _usd(g["usd_estimate"]),
                      f"{g['packs_wontfix']}/{g['packs']}", "yes" if g["excluded_now"] else "no"]
                     for g in w["repeat_offenders"][:20]])
    lines += ["", "Scanner rules still in the scans, by the share of their closed packs judged wrong (all time)"]
    lines += _table(["rule", "closed", "wontfix", "resolved", "open now", "wontfix share"],
                    [[g["rule"], str(g["closed"]), str(g["wontfix"]), str(g["resolved"]), str(g["open"]),
                      _pct(g["wontfix_share"]) + _ci(g["wontfix_interval"], _pct)] for g in w["rule_outcomes"][:15]])
    lines += ["", "Cheaper-model cells (never a recommendation off an underpowered sample)"]
    lines += _table(["type", "tier", "cheaper vs dearer", "design", "ok% cheap", "ok% dear", "$/success",
                     "verdict"],
                    [[c["action_type"], c["tier"], f"{c['cheaper']} vs {c['dearer']}", c["design"],
                      f"{_pct(c['cheaper_side']['success_share'])} (n={c['cheaper_side']['n']})",
                      f"{_pct(c['dearer_side']['success_share'])} (n={c['dearer_side']['n']})",
                      f"{_usd(c['cheaper_side']['usd_per_success'])} vs {_usd(c['dearer_side']['usd_per_success'])}",
                      c["verdict"]] for c in rep["cheaper_model"]])
    lines += ["", "Lanes that spend with no outcome measure here"]
    lines += _table(["type", "lanes", "calls", "usd", "measure"],
                    [[g["action_type"], ",".join(g["lanes"]), f"{g['calls']:,}", _usd(g["usd"]), g["measure"]]
                     for g in rep["lanes_without_outcome"]])
    e = rep["estimates"]
    lines += ["", (f"Estimated API cost of unpriced work ({e['units_estimated']} of {e['units']} interactive units "
              "estimated; never added to backed spend)")]
    lines += _table(["week", "agent", "backed usd", "plan est.", "interactive est.", "units"],
                    [[g["week"], g["agent"], _usd(g["usd"]), _usd(g["plan_estimate_usd"] or None),
                      (_usd(g["interactive_estimate_usd"]) + _ci([g["interactive_low"], g["interactive_high"]]))
                      if g["units_estimated"] else "-", f"{g['units_estimated']}/{g['units']}"]
                     for g in e["by_agent_week"] if g["usd"] or g["units"] or g["plan_sessions"]])
    cb = rep["cost_basis"]
    lines += ["", f"Cost basis: {cb['corrected_sessions']} sessions costed from the run log instead of the ledger "
              f"({_usd(cb['ledger_usd'])} -> {_usd(cb['run_log_usd'])}; the ledger was {_pct(cb['ledger_low_by'])} "
              "low). " + cb["rule"]]
    for u in rep.get("unpriced_models") or []:
        lines.append(f"Unpriced model in use: {u['model']} ({u['items']} items by {', '.join(u['agents'])}): no rate in "
                     "spend_ledger.PRICES, so its work has no estimate")
    lines += ["", "Estimate method: " + rep["method"]["estimate"], "Weakness: " + rep["method"]["estimate_weakness"]]
    return "\n".join(lines)
