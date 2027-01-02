"""Reliability gates for the trust upgrade (#63): what "provably reliable" means, as code.

Each gate names a component, a measured value, a threshold, and a minimum sample. Below the
minimum the gate is ``insufficient``, not passed. A gate whose component hasn't been built yet
is ``pending`` (none today). Each sampled rate also carries exact bounds
(``auditor/binomial.py``, #271), shown beside it; a gate still passes on its value. An *informational* gate (``INFORMATIONAL``) is measured and shown
like any other but kept out of the exit criteria. ``evaluate()`` writes ``reports/trust_eval.json`` and appends a line to
``trust_eval_history.jsonl``. The exit criteria for epic #64 are computed from that history:

- every gate that isn't pending or informational passed in each of two consecutive ISO weeks (the
  week's last evaluation counts), and none of those is insufficient;
- the headline trust metrics are stable or improving over the last 4 weekly snapshots of
  ``trust_history.jsonl``.

Gates read the latest trust report (#52), the seeded-defect eval of the evidence bar
(``eval_seeded``) and the seeded recall of class guards (``guard_seeded``), so evaluating is cheap
and runs after every nightly repo audit. Both seeded evals are slow (they run real test suites)
and refresh weekly.
"""
from __future__ import annotations

import json
import logging
import math
import os
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from auditor import binomial
from auditor.fsutil import append_line, atomic_write_text

logger = logging.getLogger(__name__)

BOUND_LIMIT = 0.05  # #271: the bad rate a perfect gate's bound is reported against

REPORT_NAME = "trust_eval.json"
HISTORY_NAME = "trust_eval_history.jsonl"
SEEDED_NAME = "eval_seeded.json"
GUARD_SEEDED_NAME = "guard_seeded.json"
SEEDED_MAX_AGE = timedelta(days=8)  # a weekly refresh plus slack; older results don't count
REPLAY_NAME = "history_replay.json"  # auditor.history_replay.REPORT_NAME; not imported, it loads the pack emitter


# Measured and shown, but not part of the exit criteria, with the reason.
INFORMATIONAL: dict[str, str] = {
    # Rule-attributed closures (#126) are rare by nature: most findings are semantic, and on
    # 2026-11-22 only 12 of 244 open children in ruff-expressible classes tied to any ruff hit,
    # mostly weakly. 10 closures isn't reachable soon. Guards are judged by
    # guards.seeded_recall instead (#63): every planted instance of a guarded class caught.
    "class_packs.lifecycle": "informational: guards are judged by seeded recall (#63)",
    # Variants of the seeds (#155): new, with few of them, so measured before they decide anything.
    "guards.dodge_recall": "informational until measured (#155)",
    "guards.fix_silence": "informational until measured (#155)",
    # The write-time guard hook (auditor/guard_hook.py): advice to the agent while it edits, never
    # evidence. Measured to see whether it changes what reaches the nightly scan before it decides anything.
    "guards.write_time": "informational: the write-time hook is advice, never evidence",
    # The prompt promotion gate (#224): a candidate prompt may replace the incumbent. Switching stays a commit.
    "prompts.promotion": "informational: a pass allows promoting the candidate prompt, by a commit (#224)",
    # History replay (#63): one measurement so far (2026-12-03: 96.7% of 4623 by id, 100% by id or match key), and
    # the misses are explained (packs born outside the replayed runs, emission changes mid-window). The 95% is
    # provisional until more replays show how far it moves.
    "replay.identity": "informational: provisional threshold, one replay measured (#63)",
    # Class coverage (#724): the classifier abstains when its three models disagree ("leave a finding unclassified
    # rather than guess"), so coverage and precision pull against each other. The owner chose 2026-12-12 to keep
    # precision at 95% and show coverage without requiring it: on the test set, 68% coverage at 97% precision,
    # and no voting rule or longer description tried reached both bars. An abstention only costs a shared fix.
    "classes.coverage": "informational: precision is the bar; an abstention costs a shared fix, not a wrong one (#724)",
}


@dataclass
class Gate:
    id: str
    component: str
    issue: int
    description: str
    op: str             # "<=" or ">="
    threshold: float
    min_n: int
    value: float | None = None
    n: int = 0
    status: str = "pending"  # pass | fail | insufficient | pending
    note: str = ""
    informational: bool = False  # measured and shown, kept out of the exit criteria
    # value is k of n sampled events, so it has an interval. Not for a verdict (prompts.promotion) or a census
    # that counts every member, such as every rule's fixtures, where there is no sampling to bound.
    rate: bool = True
    # #271: exact bounds on the true rate, each one-sided at 95% (auditor/binomial.py). Shown only: a gate still
    # passes on its point value; judging one on its bound is a per-gate decision recorded with harness-change.
    interval: list[float] | None = None
    # For a gate whose target is perfect (<= 0% or >= 100%): how far the worse bound is from it, and the
    # sample that would bring the bad rate's upper bound under 5% if every trial from here on were good.
    bound_note: str = ""

    def __post_init__(self) -> None:
        if self.op not in ("<=", ">="):  # judge() reads anything else as ">=": a typo would invert the gate
            raise ValueError(f"gate {self.id}: op must be '<=' or '>=', not {self.op!r}")

    def judge(self, value: float | None, n: int, note: str = "") -> Gate:
        self.value, self.n, self.note = value, n, note
        if value is None or math.isnan(value) or n < self.min_n:  # NaN: the metric could not be computed
            self.status = "insufficient"
        else:
            ok = value <= self.threshold if self.op == "<=" else value >= self.threshold
            self.status = "pass" if ok else "fail"
        self._bounds()
        return self

    def _bounds(self) -> None:
        self.interval, self.bound_note = None, ""
        if not self.rate or self.value is None or self.n <= 0 or not 0.0 <= self.value <= 1.0:
            return
        k = round(self.value * self.n)
        lo, hi = binomial.interval(k, self.n)
        self.interval = [lo, hi]
        perfect = ((self.op == "<=" and self.threshold == 0.0) or (self.op == ">=" and self.threshold == 1.0))
        if not perfect:
            return
        bad = k if self.op == "<=" else self.n - k
        worst = hi if self.op == "<=" else 1.0 - lo
        need = binomial.n_to_bound(bad, BOUND_LIMIT)
        what, whats = ("failure", "failures") if self.op == "<=" else ("miss", "misses")
        self.bound_note = (f"{bad} of {self.n}: the true {what} rate is below {worst:.1%} (95% one-sided); "
                           + (f"n >= {need} with no more {whats} brings that under {BOUND_LIMIT:.0%}"
                              if need else f"no sample brings it under {BOUND_LIMIT:.0%}"))


def _since_bar(report: dict[str, Any]) -> tuple[int, int, int, str]:
    """(resolutions the evidence gates judge, of them lint-only, of them waived, scope note).

    The trust report's rolling window when it has one, else every resolution under the bar."""
    fr = report.get("false_resolve") or {}
    w = fr.get("window")
    if w:
        return int(w.get("resolutions") or 0), int(w.get("lint_only") or 0), int(w.get("waived") or 0), \
            f"last {w.get('days')} days"
    by = fr.get("by_evidence") or {}
    return sum(by.values()), int(fr.get("lint_only_since_bar") or 0), int(by.get("waiver") or 0), "since the bar"


# trust.regressed counts a return of the same defect only (owner's decision, 2026-12-12, #724): the recurrence
# matcher's rate times the hand-measured share of its matches that are the same defect (the `matched` labelling
# round, recurrence_labels.matched_report). Only from a sample this big and this recent; else the raw rate stands.
REGRESSED_SHARE_MIN_N = 30
REGRESSED_SHARE_MAX_AGE_DAYS = 60


def regressed_share_eval(output_dir: str | Path, *, now: datetime | None = None) -> dict[str, Any]:
    """The same-defect share of the matcher's counted pairs, or ``{"why": ...}`` when it can't be used."""
    from auditor import recurrence_labels

    r = recurrence_labels.matched_report(output_dir)
    same = r.get("same_issue") or {}
    n = int(r.get("matched_labelled") or 0)
    q = recurrence_labels.load_queue(output_dir, "matched") or {}
    try:
        built = datetime.fromisoformat(str(q.get("generated_at")))
        # datetime.now().isoformat() and a date-only string have no offset; subtracting a naive
        # datetime from datetime.now(UTC) raises TypeError instead of explaining the age.
        built = built if built.tzinfo else built.replace(tzinfo=UTC)
    except ValueError:
        built = None
    if same.get("precision") is None or n < REGRESSED_SHARE_MIN_N:
        return {"why": f"same-defect share not measured ({n} of {REGRESSED_SHARE_MIN_N} counted pairs labelled)"}
    if built is None or (now or datetime.now(UTC)) - built > timedelta(days=REGRESSED_SHARE_MAX_AGE_DAYS):
        return {"why": f"same-defect share older than {REGRESSED_SHARE_MAX_AGE_DAYS} days: "
                       "label a fresh round (`ai-audit embeddings matched --rebuild`)"}
    return {"share": float(same["precision"]), "ci95": same.get("precision_ci95"), "n": n,
            "at": built.date().isoformat()}


def build_gates(trust: dict[str, Any] | None, seeded: dict[str, Any] | None,
                classes: dict[str, Any] | None = None, class_lifecycle: dict[str, Any] | None = None,
                rules_fixtures: dict[str, Any] | None = None,
                arch_contracts: dict[str, Any] | None = None,
                guard_seeded: dict[str, Any] | None = None,
                guard_hook: dict[str, Any] | None = None,
                prompt_promotion: dict[str, Any] | None = None,
                history_replay: dict[str, Any] | None = None,
                regressed_share: dict[str, Any] | None = None) -> list[Gate]:
    t = trust or {}
    gates: list[Gate] = []

    # ── #58 evidence bar ──
    n, lint, waived, scope = _since_bar(t)
    gates.append(Gate("evidence.lint_only", "evidence bar", 58,
                      f"Resolutions under the evidence bar where no tests ran ({scope})", "<=", 0.05, 20)
                 .judge(lint / n if n else None, n))
    gates.append(Gate("evidence.waiver_rate", "evidence bar", 58,
                      f"Resolutions under the evidence bar that were waived, not proven ({scope})", "<=", 0.20, 20)
                 .judge(waived / n if n else None, n))
    # #268: a person's override is the only way to resolve outside validate_patch; it should stay rare
    d = (t.get("false_resolve") or {}).get("direct") or {}
    dn = int(d.get("resolutions") or 0)
    gates.append(Gate("evidence.direct_resolve", "evidence bar", 268,
                      f"Resolutions set by a person's override instead of validate_patch (last {d.get('days', 14)} days, "
                      "since direct resolves were refused)", "<=", 0.05, 20)
                 .judge(int(d.get("overrides") or 0) / dn if dn else None, dn))
    s = seeded or {}
    fresh = bool(s) and _age(s.get("at")) <= SEEDED_MAX_AGE
    stale = "" if fresh or not s else f"seeded eval is {(_age(s.get('at'))).days} days old"
    real = s.get("scenarios") or []
    bugs = [x for x in real if x.get("case") == "fix"]
    controls = [x for x in real if x.get("case") == "control"]
    gates.append(Gate("evidence.seeded_recall", "evidence bar", 58,
                      "Seeded bugs in real repos whose real test the bar finds as the reproduction", ">=", 1.0, 5)
                 .judge(sum(x["detected"] for x in bugs) / len(bugs) if bugs and fresh else None,
                        len(bugs) if fresh else 0, stale))
    gates.append(Gate("evidence.seeded_false_proof", "evidence bar", 58,
                      "Non-fixes the bar wrongly accepts as proven (a cosmetic edit, or a test of a probe the patch adds)", "<=", 0.0, 5)
                 .judge(sum(x["detected"] for x in controls) / len(controls) if controls and fresh else None,
                        len(controls) if fresh else 0, stale))

    # ── #52 trust metrics ──
    from auditor import trust_metrics

    rc = t.get("recurrence") or {}
    recent, trend = rc.get("recent") or {}, rc.get("recent_30") or {}
    rate, share = recent.get("rate"), regressed_share or {}
    if rate is not None and "share" in share:
        value = round(rate * share["share"], 4)
        lo, hi = share.get("ci95") or (None, None)
        note = (f"{rate:.2%} matched x {share['share']:.0%} the same defect (n={share['n']}, sampled {share['at']}"
                + (f"; share 95% CI {lo:.0%}-{hi:.0%}" if lo is not None else "") + ")")
    else:
        value, note = rate, share.get("why", "")
    # the slower readings, so a slow decline or a late failure isn't lost with the short window
    beside = [f"{name} {r:.2%} matched" for name, r in ((f"last {trend.get('days')} days", trend.get("rate")),
                                                        ("all time", rc.get("rate"))) if r is not None]
    note = "; ".join(x for x in (note, ", ".join(beside)) if x)
    gates.append(Gate("trust.regressed", "trust metrics", 52,
                      f"Fixes that reached dev {trust_metrics.SETTLE_DAYS} to {trust_metrics.GATE_DAYS} days ago whose defect "
                      f"came back within {trust_metrics.SETTLE_DAYS} days (the same defect, not another in the same area: the "
                      "matcher's rate times its hand-measured same-defect share; fleet-wide, every attribution: the "
                      "trust ranks' effectiveness rate is per agent and tier, verified PRs only)", "<=", 0.05, 50)
                 .judge(value, int(recent.get("observed") or 0), note))
    prs = t.get("agent_prs") or {}
    gates.append(Gate("trust.reverted", "trust metrics", 52,
                      f"Agent fix PRs reverted at any time since merge (mature PRs only: merged "
                      f"{prs.get('mature_days') or trust_metrics.mature_days()}+ days ago; fleet-wide: in the trust ranks one "
                      f"revert is harm, which demotes its unit)", "<=", 0.02, 20)
                 .judge(prs.get("mature_rate"), int(prs.get("mature") or 0)))
    sp = t.get("scan_persistence") or {}
    gates.append(Gate("scan.persistence", "scanner", 52,
                      "Findings the next scan of unchanged code reports again", ">=", 0.85, 500)
                 .judge(sp.get("rate"), int(sp.get("findings") or 0)))

    # ── #67 pack GC ──
    g = t.get("gc") or {}
    gates.append(Gate("gc.reopen_rate", "pack GC", 67,
                      "Packs GC closed as obsolete that a scan then reported again", "<=", 0.10, 20)
                 .judge(g.get("rate"), int(g.get("closed") or 0)))

    # ── #53 finding classes: measured on the blind, held-out gold set only ──
    test = ((classes or {}).get("sets") or {}).get("test") or {}
    none = "" if classes else "no gold set (~/.config/ai-code-auditor/eval/finding_classes_*.jsonl)"
    # Judged by family (taxonomy `families:`): a same-family answer counts as right (#651, #724). Exact precision is in
    # the eval report beside it, and is never a stand-in: another field here needs a harness_changes.REDEFINED entry.
    gates.append(Gate("classes.precision", "finding classes", 53,
                      "Classifier precision on the held-out gold set, same-family answers right (labelled blind)", ">=", 0.95, 30)
                 .judge(test.get("precision_family"), int(test.get("classified") or 0), none))
    gates.append(Gate("classes.coverage", "finding classes", 53,
                      "Held-out findings the classifier assigns a class (logic_error rows included)", ">=", 0.80, 50)
                 .judge(test.get("coverage"), int(test.get("n") or 0), none))

    # ── #54 class packs ──
    cl = class_lifecycle or {}
    gates.append(Gate("class_packs.lifecycle", "class packs", 54,
                      "Findings a proven class guard closed that stayed closed (no reopen, no recurrence)", ">=", 0.95, 10)
                 .judge(cl.get("rate"), int(cl.get("n") or 0)))

    # ── #55 suite rules ──
    rf = rules_fixtures or {}
    gates.append(Gate("rules.fixtures", "suite rules", 55,
                      "Every suite rule fires on its positive fixture and not its negative", ">=", 1.0, 5,
                      rate=False)  # every rule, not a sample
                 .judge(rf.get("rate"), int(rf.get("n") or 0),
                        "" if rules_fixtures else "no suite-rules catalogue (argus-ci suite-rules/ on dev)"))

    # ── #57 architecture contracts ──
    ac = arch_contracts or {}
    failing = [r["rule"] for r in ac.get("rules") or [] if not r.get("fired")]
    note = ac.get("error") or ("no architecture rules" if not ac.get("n") else
                               f"not firing: {', '.join(failing)}" if failing else "")
    gates.append(Gate("arch.contracts", "architecture contracts", 57,
                      "Every architecture rule fires once on its seeded violation and never on a clean graph",
                      ">=", 1.0, 1, rate=False)  # every rule, not a sample
                 .judge(ac.get("rate"), int(ac.get("n") or 0), note))

    # ── #63 seeded recall of proven class guards ──
    from auditor.guard_seeded import recall_metric, variant_metric

    gs = guard_seeded or {}
    gs_fresh = bool(gs) and _age(gs.get("at")) <= SEEDED_MAX_AGE
    rm = recall_metric(gs if gs_fresh else None)
    gs_note = ("no guard seeded eval (guard_seeded.json)" if not gs else
               f"guard seeded eval is {_age(gs.get('at')).days} days old" if not gs_fresh else rm["note"])
    gates.append(Gate("guards.seeded_recall", "class packs", 63,
                      "Seeded instances of a guarded class that its proven guard's rule or proof test catches",
                      ">=", 1.0, max(2, 2 * rm["guards"]))
                 .judge(rm["rate"], rm["n"], gs_note))
    # ── #155 variants of those seeds (informational) ──
    for gid, kind, desc in (
            ("guards.dodge_recall", "dodges", "Rewritten instances of a guarded class that its guard still catches"),
            ("guards.fix_silence", "fixes", "Real fixes of a guarded class that its guard stays silent on")):
        vm = variant_metric(gs if gs_fresh else None, kind)
        gates.append(Gate(gid, "class packs", 155, desc, ">=", 1.0, 5)
                     .judge(vm["rate"], vm["n"], vm["note"] if gs_fresh else gs_note))
    # ── write-time guard hook (informational) ──
    gh = guard_hook or {}
    gates.append(Gate("guards.write_time", "guard hook", 64,
                      "Guard-rule hits shown to an agent at write time that are gone by its next check of the file",
                      ">=", 0.8, 20)
                 .judge(gh.get("rate"), int(gh.get("n") or 0),
                        "" if gh.get("n") else "no write-time hook history (guard_hook_history.jsonl)"))
    # ── #224 prompt promotion: the newest candidate against its incumbent, item by item ──
    pp = prompt_promotion or {}
    verdict = {"pass": 1.0, "fail": 0.0}.get(str(pp.get("status")))
    gates.append(Gate("prompts.promotion", "scanner", 224,
                      "The newest candidate scan prompt gains more than it loses on the eval set, losing no "
                      "MEDIUM+ issue the incumbent finds", ">=", 1.0, 20, rate=False)
                 .judge(verdict, int(pp.get("sample_n", pp.get("medium_known")) or 0) if verdict is not None else 0,
                        f"{pp.get('candidate')} against {pp.get('incumbent')} ({pp.get('eval')}): {pp.get('reason')}"
                        if pp else "no prompt gate run (scripts/model_eval.py --compare)"))
    # ── #63 history replay: the stored runs re-emitted through today's emission path ──
    hr = history_replay or {}
    hr_fresh = bool(hr) and _age(hr.get("generated_at")) <= SEEDED_MAX_AGE
    ident = hr.get("identity") or {}
    gates.append(Gate("replay.identity", "history replay", 63,
                      "Real finding packs whose id the history replay reproduces (same runs, today's emission path, "
                      "the real lifecycle applied)", ">=", 0.95, 100)
                 .judge(ident.get("rate") if hr_fresh else None, int(ident.get("real") or 0) if hr_fresh else 0,
                        "no history replay (ai-audit replay)" if not hr else
                        f"history replay is {_age(hr.get('generated_at')).days} days old (ai-audit replay)"
                        if not hr_fresh else
                        f"by id or match key {ident.get('rate_id_or_key')}; not reproduced: "
                        f"{ident.get('real_only_by_reason')}"))
    return gates


def _prompt_promotion(out: Path) -> dict[str, Any] | None:
    from auditor.prompt_gate import latest

    return latest(out)


def _age(at: Any) -> timedelta:
    try:
        when = datetime.fromisoformat(str(at))
    except ValueError:
        return timedelta.max
    return datetime.now(UTC) - (when if when.tzinfo else when.replace(tzinfo=UTC))


# ── exit criteria ────────────────────────────────────────────────────────────

def _week(at: str) -> str:
    y, w, _ = datetime.fromisoformat(at).isocalendar()
    return f"{y}-W{w:02d}"


def weekly_last(rows: list[dict[str, Any]], key: str = "at") -> list[dict[str, Any]]:
    """The last row of each ISO week, oldest first."""
    by: dict[str, dict[str, Any]] = {}
    for r in rows:
        try:
            by[_week(str(r[key]))] = r
        except (KeyError, ValueError):
            continue
    return [by[w] for w in sorted(by)]


def _monday(at: Any) -> date:
    d = at if isinstance(at, datetime) else datetime.fromisoformat(str(at))
    return d.date() - timedelta(days=d.isocalendar()[2] - 1)


def gates_exit(history: list[dict[str, Any]], *, now: datetime | None = None) -> dict[str, Any]:
    """Every non-pending gate passed (none insufficient) in each of the last two ISO weeks.

    The two weeks must be consecutive and the newer one the current or previous ISO week: a week
    with no evaluation is not green, so a gap in the history breaks the run."""
    weeks = weekly_last(history)
    def green(row: dict[str, Any]) -> bool:
        st = row.get("statuses") or {}
        live = [v for k, v in st.items() if v != "pending" and k not in INFORMATIONAL]
        return bool(live) and all(v == "pass" for v in live)
    last2 = weeks[-2:]
    adjacent = (len(last2) == 2 and _monday(last2[1]["at"]) - _monday(last2[0]["at"]) == timedelta(weeks=1)
                and _monday(last2[1]["at"]) >= _monday(now or datetime.now(UTC)) - timedelta(weeks=1))
    return {"met": adjacent and all(green(r) for r in last2),
            "weeks": [{"week": _week(r["at"]), "green": green(r)} for r in weeks[-6:]]}


# Headline metrics where lower is better / higher is better; slack absorbs noise between snapshots.
_LOWER = ("false_resolve_rate", "recurrence_rate", "revert_rate", "reopen_rate", "gc_reopen_rate")
_HIGHER = ("scan_persistence",)
_SLACK = 0.02


def metrics_exit(trust_history: list[dict[str, Any]]) -> dict[str, Any]:
    """No headline trust metric got worse (beyond slack) at any point in the last 4 weekly snapshots.

    Every snapshot is compared against the baseline (the earliest of the four), so a regression in
    the middle of the window that recovers by the last snapshot still fails; ``to`` is the worst of
    the window's values, not the last one."""
    weeks = weekly_last(trust_history)[-4:]
    if len(weeks) < 4:
        return {"met": False, "weeks": len(weeks), "worse": [], "note": f"{len(weeks)} of 4 weekly snapshots"}
    worse = []
    for k in _LOWER + _HIGHER:
        vals = [w.get(k) for w in weeks if w.get(k) is not None]
        if len(vals) < 2:
            continue
        base, lower = vals[0], k in _LOWER
        worst = max(vals[1:]) if lower else min(vals[1:])
        if (worst > base + _SLACK) if lower else (worst < base - _SLACK):
            worse.append({"metric": k, "from": base, "to": worst})
    return {"met": not worse, "weeks": 4, "worse": worse}


# ── run ──────────────────────────────────────────────────────────────────────

def classes_eval(out: Path) -> dict[str, Any] | None:
    """Score the classifier on the private gold set (cheap: no model calls); None without one."""
    from auditor import finding_class, finding_class_review

    try:
        rows = finding_class_review.load_gold()
    except (OSError, ValueError) as exc:
        logger.warning("gold set unreadable: %s", exc)
        return None
    if not rows:
        return None
    from auditor.finding_class_llm import consensus_predictor

    # The gate scores the classifier packs actually get: all-three-models consensus, from stored
    # answers (no API call). Until those exist, the title rules.
    cp = consensus_predictor(out)
    rep = finding_class.evaluate(rows, predict=cp)
    rep["classifier"] = "consensus" if cp else "rules"
    (out / finding_class.EVAL_NAME).write_text(json.dumps(rep, indent=1))
    return rep


def class_lifecycle_eval(out: Path) -> dict[str, Any] | None:
    from auditor.class_packs import lifecycle_metric

    try:
        return lifecycle_metric(out)
    except (OSError, ValueError) as exc:
        logger.warning("class pack lifecycle unreadable: %s", exc)
        return None


def guard_hook_eval(out: Path) -> dict[str, Any] | None:
    from auditor.guard_hook import write_time_metric

    try:
        return write_time_metric(out)
    except (OSError, ValueError) as exc:
        logger.warning("guard hook history unreadable: %s", exc)
        return None


def arch_contracts_eval(rules_path: str | Path | None = None) -> dict[str, Any]:
    """Every architecture rule against its seeded fixture (cheap: no scan). A rules file that fails
    to load is reported as an error with no rules, so the gate is insufficient, never passing."""
    import yaml

    from auditor.config import load_architecture_rules
    from ecosystem import arch_contracts

    try:
        return arch_contracts.fixtures(load_architecture_rules(rules_path))
    except (OSError, ValueError, yaml.YAMLError) as exc:  # a YAMLError isn't a ValueError
        logger.warning("architecture rules unreadable: %s", exc)
        return {"n": 0, "fired": 0, "rate": None, "rules": [], "error": str(exc)[:500]}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    try:
        # bad bytes only spoil their own line, which the per-line parse then skips
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for ln in lines:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def evaluate(output_dir: str | Path | None = None, *, record: bool = True,
             now: datetime | None = None) -> dict[str, Any]:
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    from auditor.trust_metrics import HISTORY_NAME as TRUST_HISTORY
    from auditor.trust_metrics import REPORT_NAME as TRUST_REPORT
    from auditor.trust_metrics import measured_without_scans

    from auditor.suite_rules import fixtures as rules_fixtures

    gates = build_gates(_read_json(out / TRUST_REPORT), _read_json(out / SEEDED_NAME), classes_eval(out),
                        class_lifecycle_eval(out), rules_fixtures(out), arch_contracts_eval(),
                        _read_json(out / GUARD_SEEDED_NAME), guard_hook_eval(out), _prompt_promotion(out),
                        _read_json(out / REPLAY_NAME), regressed_share_eval(out, now=now))
    for g in gates:
        if g.id in INFORMATIONAL:
            g.informational = True
            g.note = "; ".join(x for x in (g.note, INFORMATIONAL[g.id]) if x)
    at = (now or datetime.now(UTC)).isoformat()
    statuses = {g.id: g.status for g in gates}
    history = [*_read_jsonl(out / HISTORY_NAME), {"at": at, "statuses": statuses}]
    report = {
        "at": at,
        "gates": [asdict(g) for g in gates],
        "summary": {**{s: sum(1 for g in gates if g.status == s and not g.informational)
                       for s in ("pass", "fail", "insufficient", "pending")},
                    "informational": sum(1 for g in gates if g.informational)},
        "exit": {
            "gates_two_weeks": gates_exit(history, now=datetime.fromisoformat(at)),
            "metrics_four_weeks": metrics_exit([r for r in _read_jsonl(out / TRUST_HISTORY)
                                                if not measured_without_scans(r)]),
        },
    }
    report["exit"]["met"] = (report["exit"]["gates_two_weeks"]["met"] and report["exit"]["metrics_four_weeks"]["met"]
                             and report["summary"]["pending"] == 0)
    if record:
        append_line(out / HISTORY_NAME, json.dumps({"at": at, "statuses": statuses}))
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1))
    return report


WEEKLY = timedelta(days=7)
WHILE_HELD = timedelta(hours=20)  # once a night, whatever time the night's run reaches the gates


def _held_reports(out: Path) -> set[str]:
    """The seeded reports behind the gates an automatic suspension waits on. Those evals re-run every night while it
    holds, not weekly: a fix merged today lifts it tomorrow night, well inside its three days (suspension.DEADLINE).
    The failing report's seed is kept (``_held_seed``), so the re-run judges the very sample that failed, even once the
    ISO week has turned: a fresh sample that happens to pass is no proof of a fix."""
    from auditor.gate_reports import GATE_REPORTS
    from auditor.suspension import held_gates

    try:
        return {r for g in held_gates(out) if (r := GATE_REPORTS.get(g))}
    except Exception:  # at worst the weekly schedule stands
        logger.exception("suspension gates unreadable, seeded evals keep their weekly schedule")
        return set()


def _rerun_after(name: str, held: set[str]) -> timedelta:
    return WHILE_HELD if name in held else WEEKLY


def _held_seed(name: str, held: set[str], report: dict[str, Any] | None) -> dict[str, Any]:
    """The runner's ``seed`` while a suspension waits on *name*: the seed of the report that failed. Otherwise none,
    and the runner draws the current week's sample."""
    seed = (report or {}).get("seed") if name in held else None
    return {"seed": str(seed)} if seed is not None and seed != "" else {}


def evaluate_quietly(output_dir: str | Path | None = None, *, seeded_runner: Callable[..., Any] | None = None,
                     guard_runner: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Pipeline tail: refresh each seeded eval when it's a week old (a night old while an automatic suspension waits on
    its gates), then evaluate. Never raises."""
    if os.getenv("AI_AUDIT_TRUST_EVAL", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {"skipped": "AI_AUDIT_TRUST_EVAL=0"}
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    held = _held_reports(out)
    try:
        s = _read_json(out / SEEDED_NAME)
        if s is None or _age(s.get("at")) > _rerun_after(SEEDED_NAME, held):
            from auditor import eval_seeded

            (seeded_runner or eval_seeded.run)(out, **_held_seed(SEEDED_NAME, held, s))
    except Exception as exc:  # noqa: BLE001 — the gates report a stale seeded eval as insufficient
        logger.warning("seeded eval failed: %s", exc)
    try:
        gs = _read_json(out / GUARD_SEEDED_NAME)
        if gs is None or _age(gs.get("at")) > _rerun_after(GUARD_SEEDED_NAME, held):
            from auditor import guard_seeded

            (guard_runner or guard_seeded.run)(out, **_held_seed(GUARD_SEEDED_NAME, held, gs))
    except Exception as exc:  # noqa: BLE001 — the gate reports stale guard results as insufficient
        logger.warning("guard seeded eval failed: %s", exc)
    try:
        return evaluate(out)["summary"]
    except Exception as exc:  # noqa: BLE001 — pipeline tail: never fail the caller over the gates
        logger.warning("trust eval failed: %s", exc)
        return {"error": str(exc)[:300]}
