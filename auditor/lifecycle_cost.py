"""In-family PR lifecycle cost ledger (#2263, Epic #2262).

Joins nightly ``pack_loop/YYYY-MM-DD.jsonl`` sessions with downstream ``pack_loop/ci-YYYY-MM-DD.jsonl``
follow-up sessions (red CI, merge conflicts, missing tests, and pre-merge review) across the
``task_type × severity_tier`` matrix.

Read-only telemetry and economics only: nothing here mutates trust ranks, autonomy gates, or routing
state, and no trust or autonomy module imports this module.

Key invariants
--------------
* **Backed USD vs. plan estimates.** Only ``billing == "api"`` sessions accumulate into
  ``initial_cost_usd``, ``ci_fix_cost_usd``, ``conflict_cost_usd``, ``review_cost_usd``,
  ``in_family_followup_usd``, ``external_review_usd``, and ``total_cost_usd``. Sessions with
  ``billing == "plan"`` are tracked separately in ``plan_estimated_usd`` so backed USD is never
  polluted by estimates (matching :mod:`auditor.cost_efficiency`).
* **In-family commits vs. external review oversight.** Commits pushed to fix red CI, conflicts, or
  missing tests belong to the author agent's family (``in_family_followup_usd``). Review sessions run
  by a *different* agent/model than the PR author are accounted separately under
  ``external_review_usd`` while still contributing to ``review_cost_usd`` and ``total_cost_usd``.
* **Stood outcomes.** When ``agent_packs/INDEX.json`` is available, pack outcomes are cross-checked
  against current pack status (crediting PRs resolved later via ``awaiting-evidence`` and marking
  reopened resolutions or verdicts as ``"nothing"``).
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import comparisons, risk, trailers, yamlio
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

# ── Canonical constants & classifiers ────────────────────────────────────────

TASK_TYPES: tuple[str, ...] = ("bug_security", "architecture", "module_cycle", "cortex_dedupe")
BUG_SECURITY_SUBCLASSES: tuple[str, ...] = risk.BUG_SECURITY_SUBCLASSES
classify_bug_security_subclass = risk.classify_bug_security_subclass
SEVERITY_TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH")
POOLS: tuple[str, ...] = ("trial", "standby", "regular_share", "pinned")

_POOL_SET = frozenset(POOLS)
_MODULE_CYCLE_KINDS = frozenset({"module_cycle", "private_import", "structure"})
_MODULE_CYCLE_CLASSES = frozenset({"module_cycle", "private_import"})
_CORTEX_DEDUPE_CLASSES = frozenset({"cortex_copy", "shared_helper", "duplicate_logic"})

_STOOD_VERDICT = frozenset({"wontfix", "obsolete"})
_STOOD_RESOLVED = frozenset({"resolved", "obsolete"})
_NON_SESSION_CI_ACTIONS = frozenset({"none", "left", "leased", "suspended"})
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SAMPLE_CACHE: tuple[str, int, frozenset[str]] | None = None


def classify_task_type(*, kind: str = "", finding_class: str = "") -> str:
    """Map a pack's *kind* and *finding_class* to one of :data:`TASK_TYPES`."""
    norm_kind = str(kind or "").strip().lower()
    norm_class = str(finding_class or "").strip().lower()
    if norm_kind in _MODULE_CYCLE_KINDS or norm_class in _MODULE_CYCLE_CLASSES:
        return "module_cycle"
    if norm_kind == "extraction" or norm_class in _CORTEX_DEDUPE_CLASSES:
        return "cortex_dedupe"
    if norm_kind == "architecture":
        return "architecture"
    return "bug_security"


def classify_severity_tier(severity: str) -> str:
    """Map a raw pack severity to ``LOW``, ``MEDIUM``, or ``HIGH`` (aligned with :mod:`auditor.risk`)."""
    return risk.tier_of(severity)


def load_sample_comparisons(config_path: str | Path | None = None) -> frozenset[str]:
    """Return comparison names in ``config/comparisons.yaml`` that declare a fixed ``sample:``."""
    global _SAMPLE_CACHE
    path = Path(config_path) if config_path is not None else comparisons.config_file()
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return frozenset()
    cached = _SAMPLE_CACHE
    if cached is not None and cached[0] == str(path) and cached[1] == mtime:
        return cached[2]
    try:
        raw = yamlio.safe_load(read_text_lenient(path))
    except (OSError, yaml.YAMLError) as exc:
        logger.info("lifecycle cost: skip unreadable comparisons config %s: %s", path, exc)
        return frozenset()
    names: set[str] = set()
    if isinstance(raw, Mapping):
        items = raw.get("comparisons")
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, Mapping) and str(entry.get("sample") or "").strip():
                    if name := str(entry.get("name") or "").strip():
                        names.add(name)
    found = frozenset(names)
    _SAMPLE_CACHE = (str(path), mtime, found)
    return found


def infer_pool(row: Mapping[str, Any], *, sample_comparisons: Collection[str] = ()) -> str:
    """Infer one of :data:`POOLS` for a pack-loop row.

    Prefers an explicit ``row["deal"]["pool"]`` when valid; otherwise falls back to historical
    December 2026 semantics where fixed-sample comparisons map to ``"trial"`` and everything else
    maps to ``"regular_share"``.
    """
    deal = row.get("deal")
    if isinstance(deal, Mapping):
        explicit = str(deal.get("pool") or "").strip()
        if explicit in _POOL_SET:
            return explicit
    comp = str(row.get("comparison") or "").strip()
    if comp:
        samples = sample_comparisons if sample_comparisons else load_sample_comparisons()
        if comp in samples:
            return "trial"
    return "regular_share"


# ── Canonical records ────────────────────────────────────────────────────────

@dataclass
class WorkLifecycleRecord:
    """One pack/PR unit of work with its initial and downstream follow-up lifecycle costs."""

    pack_id: str
    pr_url: str
    repo: str
    task_type: str
    severity_tier: str
    raw_severity: str
    agent: str
    model: str
    pool: str
    billing: str
    initial_cost_usd: float = 0.0
    ci_fix_cost_usd: float = 0.0
    conflict_cost_usd: float = 0.0
    review_cost_usd: float = 0.0
    total_cost_usd: float = 0.0
    initial_sessions: int = 0
    ci_fix_sessions: int = 0
    conflict_sessions: int = 0
    review_sessions: int = 0
    in_family_followup_usd: float = 0.0
    external_review_usd: float = 0.0
    plan_estimated_usd: float = 0.0
    outcome: str = "nothing"
    status_after: str = ""
    started_at: str = ""
    # False: only the charges of sessions whose provider never answered. Spend, but no attempt of the model.
    attempted: bool = True
    finding_class: str = ""
    subclass: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in (
            "initial_cost_usd",
            "ci_fix_cost_usd",
            "conflict_cost_usd",
            "review_cost_usd",
            "total_cost_usd",
            "in_family_followup_usd",
            "external_review_usd",
            "plan_estimated_usd",
        ):
            data[key] = round(float(data[key]), 6)
        return data


@dataclass
class CellSummary:
    """Aggregated lifecycle cost and outcome metrics per ``(task_type, severity_tier, agent, model)``."""

    task_type: str
    severity_tier: str
    agent: str
    model: str
    n_total: int
    n_resolved: int
    n_correct_verdict: int
    n_nothing: int
    n_with_pr: int
    n_followup_prs: int
    resolve_rate: float
    success_rate: float
    followup_rate: float
    initial_usd: float
    followup_usd: float
    total_usd: float
    mean_lifecycle_usd: float
    usd_per_resolved: float | None
    usd_per_success: float | None
    cleanup_overhead_ratio: float
    in_family_followup_usd: float = 0.0
    external_review_usd: float = 0.0
    plan_estimated_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Helpers: timestamps, parsing, loading ────────────────────────────────────

def _parse_ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            numeric = float(value)
            if not math.isfinite(numeric):
                return None
            return datetime.fromtimestamp(numeric, UTC)
        except (ValueError, OverflowError, OSError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo else at.replace(tzinfo=UTC)


def _parse_bound(value: str, *, end: bool = False) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    at = _parse_ts(text)
    if at is None:
        raise ValueError(f"invalid ISO date or timestamp: {value!r}")
    if end and _DATE_ONLY_RE.fullmatch(text):
        at += timedelta(days=1)
    return at


def _safe_usd(value: Any) -> float:
    try:
        amount = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):  # OverflowError: a JSON integer past what a float holds
        return 0.0
    return amount if math.isfinite(amount) and amount > 0.0 else 0.0


def _safe_turns(value: Any) -> int:
    try:
        turns = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return turns if turns > 0 else 0


def _turned_away(row: Mapping[str, Any]) -> bool:
    """Whether the row's provider turned its session away (:func:`auditor.pack_loop.turned_away`).

    A turn count no number holds (:func:`_safe_turns`) is a corrupt figure: it says nothing of a refusal."""
    from auditor.pack_loop import turned_away

    try:
        return turned_away(dict(row))
    except (OverflowError, ValueError):
        return False


def _normalize_url(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


def _normalize_billing(value: Any) -> str:
    billing = str(value or "").strip().lower()
    return billing if billing else "api"


def _resolve_agent(row: Mapping[str, Any]) -> str:
    agent = str(row.get("agent") or "").strip()
    if agent:
        return agent
    model = str(row.get("model") or "").strip()
    if not model:
        return ""
    try:
        return trailers.session_agent(model)
    except ValueError:
        return model


def _is_skipped_loop_row(row: Mapping[str, Any]) -> bool:
    cost = _safe_usd(row.get("cost_usd"))
    if _turned_away(row):  # its provider's refusal, not the model's failure
        return cost == 0.0
    turns = _safe_turns(row.get("turns"))
    if row.get("preflight") and cost == 0.0 and turns == 0:
        return True
    if row.get("started") is False and cost == 0.0 and turns == 0:
        return True
    return bool(row.get("box_refused")) and cost == 0.0 and turns == 0


def _is_skipped_ci_row(row: Mapping[str, Any]) -> bool:
    cost = _safe_usd(row.get("cost_usd"))
    if _turned_away(row):
        return cost == 0.0
    turns = _safe_turns(row.get("turns"))
    if (row.get("refused") or row.get("limited") or row.get("box_refused")) and cost == 0.0 and turns == 0:
        return True
    action = str(row.get("action") or "").strip().lower()
    return action in _NON_SESSION_CI_ACTIONS and cost == 0.0 and turns == 0 and not str(row.get("session_id") or "")


def _classify_ci_kind(row: Mapping[str, Any]) -> str:
    state = str(row.get("state") or "").strip().lower()
    action = str(row.get("action") or "").strip().lower()
    bot = str(row.get("bot") or "").strip().lower()
    if state == "review" or action == "review" or bot == "review_bot":
        return "review"
    if state == "conflict" or bot == "conflict_resolution_bot":
        return "conflict"
    return "ci_fix"


def _is_external_review(record: WorkLifecycleRecord, ci_agent: str, ci_model: str) -> bool:
    if ci_agent and record.agent:
        return ci_agent != record.agent
    if ci_model and record.model:
        return ci_model != record.model
    return False


def _classify_outcome(status_after: str, pr_url: str, index_entry: Mapping[str, Any] | None) -> str:
    after = str(status_after or "").strip().lower()
    now_status = str(index_entry.get("status") or "").strip().lower() if isinstance(index_entry, Mapping) else ""
    if now_status:
        if after == "resolved" or (pr_url and now_status == "resolved"):
            return "resolved" if now_status in _STOOD_RESOLVED else "nothing"
        if after in _STOOD_VERDICT:
            return "correct_verdict" if now_status in _STOOD_VERDICT else "nothing"
        return "nothing"
    if after == "resolved":
        return "resolved"
    if after in _STOOD_VERDICT:
        return "correct_verdict"
    return "nothing"


def _load_jsonl_files(paths: Iterable[Path]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            lines = read_text_lenient(path).splitlines()
        except OSError as exc:
            logger.info("lifecycle cost: skip unreadable log %s: %s", path.name, exc)
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(parsed, dict):
                rows.append(parsed)
    return rows


def _load_pack_index(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = output_dir / "agent_packs" / "INDEX.json"
    if not path.is_file():
        return {}
    try:
        raw = json.loads(read_text_lenient(path))
    except (OSError, ValueError) as exc:
        logger.info("lifecycle cost: skip unreadable pack index %s: %s", path, exc)
        return {}
    if not isinstance(raw, dict):
        return {}
    packs = raw.get("packs")
    if not isinstance(packs, list):
        return {}
    return {str(entry["id"]): entry for entry in packs if isinstance(entry, dict) and entry.get("id")}


# ── Lifecycle join & aggregation ─────────────────────────────────────────────

def _ci_before_record(ci_at: datetime | None, rec_at: datetime | None) -> bool:
    return ci_at is not None and rec_at is not None and ci_at < rec_at


def _pick_ci_target(
    candidates: list[WorkLifecycleRecord],
    *,
    ci_pack_id: str,
    ci_agent: str,
    ci_model: str,
) -> WorkLifecycleRecord | None:
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def rank(rec: WorkLifecycleRecord) -> tuple[int, int, int, str]:
        same_pack = int(bool(ci_pack_id) and rec.pack_id == ci_pack_id)
        same_actor = int(
            (bool(ci_agent) and rec.agent == ci_agent)
            or (not ci_agent and bool(ci_model) and rec.model == ci_model)
        )
        has_pr = int(bool(rec.pr_url))
        return (same_pack, same_actor, has_pr, rec.started_at)

    return max(candidates, key=rank)


def _charges_of(rec: WorkLifecycleRecord) -> WorkLifecycleRecord:
    """An empty record beside *rec* for what its unanswered follow-up sessions were charged."""
    return WorkLifecycleRecord(
        pack_id=rec.pack_id, pr_url=rec.pr_url, repo=rec.repo, task_type=rec.task_type, severity_tier=rec.severity_tier,
        raw_severity=rec.raw_severity, agent=rec.agent, model=rec.model, pool=rec.pool, billing=rec.billing,
        started_at=rec.started_at, attempted=False, finding_class=rec.finding_class, subclass=rec.subclass)


def join_lifecycle_records(
    loop_runs: Iterable[Mapping[str, Any]],
    ci_runs: Iterable[Mapping[str, Any]],
    *,
    index: Mapping[str, Mapping[str, Any]] | None = None,
    sample_comparisons: Collection[str] = (),
    since: str = "",
    until: str = "",
) -> list[WorkLifecycleRecord]:
    """Join initial ``pack_loop`` rows with downstream ``ci-*`` follow-up rows into lifecycle records.

    What a session its provider never answered was charged goes to a record of its own (``attempted`` False)."""
    since_dt = _parse_bound(since, end=False)
    until_dt = _parse_bound(until, end=True)
    idx_map = index or {}

    filtered_loop: list[tuple[datetime, int, Mapping[str, Any]]] = []
    epoch = datetime.min.replace(tzinfo=UTC)
    for order, row in enumerate(loop_runs):
        if _is_skipped_loop_row(row):
            continue
        at = _parse_ts(row.get("started_at"))
        if since_dt is not None and (at is None or at < since_dt):
            continue
        if until_dt is not None and (at is None or at >= until_dt):
            continue
        filtered_loop.append((at or epoch, order, row))
    filtered_loop.sort(key=lambda item: (item[0], item[1]))

    records_by_key: dict[tuple[str, str, str, bool], WorkLifecycleRecord] = {}
    records: list[WorkLifecycleRecord] = []
    rec_started_ts: dict[int, datetime | None] = {}

    for _, order, row in filtered_loop:
        raw_pick = row.get("pick")
        pick: Mapping[str, Any] = raw_pick if isinstance(raw_pick, Mapping) else {}
        pack_id = str(pick.get("id") or row.get("pack_id") or "").strip()
        pr_url = _normalize_url(row.get("pr_url"))
        idx_entry = idx_map.get(pack_id) if pack_id else None
        repo = str(pick.get("repo") or row.get("repo") or (idx_entry.get("repo") if idx_entry else "") or "").strip()
        kind = str(pick.get("kind") or row.get("kind") or (idx_entry.get("kind") if idx_entry else "") or "").strip()
        finding_class = str(
            pick.get("finding_class")
            or row.get("finding_class")
            or (idx_entry.get("finding_class") if idx_entry else "")
            or ""
        ).strip()
        raw_severity = str(
            pick.get("severity")
            or row.get("severity")
            or (idx_entry.get("severity") if idx_entry else "")
            or ""
        ).strip().upper()
        model = str(row.get("model") or "").strip()
        agent = _resolve_agent(row)
        billing = _normalize_billing(row.get("billing"))
        cost = _safe_usd(row.get("cost_usd"))
        status_after = str(row.get("status_after") or "").strip()
        started_at = str(row.get("started_at") or "").strip()

        unit_id = pack_id or pr_url or str(row.get("session_id") or f"row:{order}")
        attempted = not _turned_away(row)
        key = (unit_id, agent, model, attempted)
        rec = records_by_key.get(key)
        if rec is None:
            resolved_task_type = classify_task_type(kind=kind, finding_class=finding_class)
            resolved_subclass = (
                classify_bug_security_subclass(finding_class) if resolved_task_type == "bug_security" else ""
            )
            rec = WorkLifecycleRecord(
                pack_id=pack_id,
                pr_url=pr_url,
                repo=repo,
                task_type=resolved_task_type,
                severity_tier=classify_severity_tier(raw_severity),
                raw_severity=raw_severity,
                agent=agent,
                model=model,
                pool=infer_pool(row, sample_comparisons=sample_comparisons),
                billing=billing,
                status_after=status_after,
                started_at=started_at,
                attempted=attempted,
                finding_class=finding_class,
                subclass=resolved_subclass,
            )
            records_by_key[key] = rec
            records.append(rec)
            rec_started_ts[id(rec)] = _parse_ts(started_at)
        else:
            if pr_url and not rec.pr_url:
                rec.pr_url = pr_url
            if status_after:
                rec.status_after = status_after
            if billing == "api" and rec.billing not in ("api", "plan") and rec.plan_estimated_usd == 0.0:
                rec.billing = "api"
            elif billing == "plan":
                rec.billing = "plan"

        rec.initial_sessions += attempted
        if billing == "api":
            rec.initial_cost_usd += cost
        elif billing == "plan":
            rec.plan_estimated_usd += cost

    by_pr_url: dict[str, list[WorkLifecycleRecord]] = defaultdict(list)
    by_pack_id: dict[str, list[WorkLifecycleRecord]] = defaultdict(list)
    for rec in records:
        if not rec.attempted:
            continue
        if rec.pr_url:
            by_pr_url[rec.pr_url].append(rec)
        if rec.pack_id:
            by_pack_id[rec.pack_id].append(rec)

    filtered_ci: list[tuple[datetime, int, datetime | None, Mapping[str, Any]]] = []
    for order, row in enumerate(ci_runs):
        if _is_skipped_ci_row(row):
            continue
        at = _parse_ts(row.get("started_at"))
        if since_dt is not None and (at is None or at < since_dt):
            continue
        if until_dt is not None and (at is None or at >= until_dt):
            continue
        filtered_ci.append((at or epoch, order, at, row))
    filtered_ci.sort(key=lambda item: (item[0], item[1]))

    charges: dict[int, WorkLifecycleRecord] = {}  # by the record whose follow-up was never answered
    for _, _, ci_at, row in filtered_ci:
        ci_url = _normalize_url(row.get("url") or row.get("pr_url"))
        ci_pack_id = str(row.get("pack_id") or "").strip()
        ci_agent = _resolve_agent(row)
        ci_model = str(row.get("model") or "").strip()

        candidates: list[WorkLifecycleRecord] = []
        if ci_url:
            candidates = [
                r
                for r in by_pr_url.get(ci_url, ())
                if not _ci_before_record(ci_at, rec_started_ts.get(id(r)))
            ]
        if not candidates and ci_pack_id:
            candidates = [
                r
                for r in by_pack_id.get(ci_pack_id, ())
                if (not ci_url or not r.pr_url or r.pr_url == ci_url)
                and not _ci_before_record(ci_at, rec_started_ts.get(id(r)))
            ]
        rec = _pick_ci_target(candidates, ci_pack_id=ci_pack_id, ci_agent=ci_agent, ci_model=ci_model)
        if rec is None:
            continue
        attempted = not _turned_away(row)
        if not attempted:
            rec = charges.get(id(rec)) or charges.setdefault(id(rec), _charges_of(rec))
        elif ci_url and not rec.pr_url:
            rec.pr_url = ci_url
            by_pr_url[ci_url].append(rec)

        ci_kind = _classify_ci_kind(row)
        ci_billing = _normalize_billing(row.get("billing"))
        ci_cost = _safe_usd(row.get("cost_usd"))

        if ci_kind == "review":
            rec.review_sessions += attempted
            if ci_billing == "api":
                rec.review_cost_usd += ci_cost
                if _is_external_review(rec, ci_agent, ci_model):
                    rec.external_review_usd += ci_cost
                else:
                    rec.in_family_followup_usd += ci_cost
            elif ci_billing == "plan":
                rec.plan_estimated_usd += ci_cost
        elif ci_kind == "conflict":
            rec.conflict_sessions += attempted
            if ci_billing == "api":
                rec.conflict_cost_usd += ci_cost
                rec.in_family_followup_usd += ci_cost
            elif ci_billing == "plan":
                rec.plan_estimated_usd += ci_cost
        else:
            rec.ci_fix_sessions += attempted
            if ci_billing == "api":
                rec.ci_fix_cost_usd += ci_cost
                rec.in_family_followup_usd += ci_cost
            elif ci_billing == "plan":
                rec.plan_estimated_usd += ci_cost

    records += charges.values()
    for rec in records:
        rec.initial_cost_usd = round(rec.initial_cost_usd, 6)
        rec.ci_fix_cost_usd = round(rec.ci_fix_cost_usd, 6)
        rec.conflict_cost_usd = round(rec.conflict_cost_usd, 6)
        rec.review_cost_usd = round(rec.review_cost_usd, 6)
        rec.in_family_followup_usd = round(rec.in_family_followup_usd, 6)
        rec.external_review_usd = round(rec.external_review_usd, 6)
        rec.plan_estimated_usd = round(rec.plan_estimated_usd, 6)
        rec.total_cost_usd = round(
            rec.initial_cost_usd + rec.ci_fix_cost_usd + rec.conflict_cost_usd + rec.review_cost_usd,
            6,
        )
        rec.outcome = _classify_outcome(rec.status_after, rec.pr_url, idx_map.get(rec.pack_id))

    return records


def _aggregate_metrics(every: list[WorkLifecycleRecord]) -> dict[str, Any]:
    """Counts, rates and prices of the attempts in *every*; the spend totals are of all of it."""
    recs = [r for r in every if r.attempted]
    n_total = len(recs)
    n_resolved = sum(1 for r in recs if r.outcome == "resolved")
    n_correct_verdict = sum(1 for r in recs if r.outcome == "correct_verdict")
    n_nothing = sum(1 for r in recs if r.outcome == "nothing")
    n_success = n_resolved + n_correct_verdict
    n_with_pr = sum(1 for r in recs if bool(r.pr_url))
    n_followup_prs = sum(1 for r in recs if r.pr_url and (r.ci_fix_sessions + r.conflict_sessions) > 0)

    initial_usd = round(sum(r.initial_cost_usd for r in every), 6)
    in_family_followup_usd = round(sum(r.in_family_followup_usd for r in every), 6)
    external_review_usd = round(sum(r.external_review_usd for r in every), 6)
    followup_usd = round(
        sum(r.ci_fix_cost_usd + r.conflict_cost_usd + r.review_cost_usd for r in every),
        6,
    )
    total_usd = round(sum(r.total_cost_usd for r in every), 6)
    plan_estimated_usd = round(sum(r.plan_estimated_usd for r in every), 6)

    priced = [r for r in recs if r.billing == "api" and r.plan_estimated_usd == 0.0]
    priced_usd = sum(r.total_cost_usd for r in priced)
    priced_resolved = sum(1 for r in priced if r.outcome == "resolved")
    priced_success = sum(1 for r in priced if r.outcome in ("resolved", "correct_verdict"))

    return {
        "n_total": n_total,
        "n_resolved": n_resolved,
        "n_correct_verdict": n_correct_verdict,
        "n_nothing": n_nothing,
        "n_with_pr": n_with_pr,
        "n_followup_prs": n_followup_prs,
        "resolve_rate": round(n_resolved / n_total, 4) if n_total else 0.0,
        "success_rate": round(n_success / n_total, 4) if n_total else 0.0,
        "followup_rate": round(n_followup_prs / n_with_pr, 4) if n_with_pr else 0.0,
        "initial_usd": initial_usd,
        "followup_usd": followup_usd,
        "in_family_followup_usd": in_family_followup_usd,
        "external_review_usd": external_review_usd,
        "total_usd": total_usd,
        "plan_estimated_usd": plan_estimated_usd,
        "mean_lifecycle_usd": round(priced_usd / len(priced), 6) if priced else 0.0,
        "usd_per_resolved": round(priced_usd / priced_resolved, 6) if priced_resolved else None,
        "usd_per_success": round(priced_usd / priced_success, 6) if priced_success else None,
        "cleanup_overhead_ratio": round(followup_usd / total_usd, 4) if total_usd > 0.0 else 0.0,
    }


def summarize_cells(records: Iterable[WorkLifecycleRecord]) -> list[CellSummary]:
    """Aggregate lifecycle records per ``(task_type, severity_tier, agent, model)``."""
    groups: dict[tuple[str, str, str, str], list[WorkLifecycleRecord]] = defaultdict(list)
    for rec in records:
        groups[(rec.task_type, rec.severity_tier, rec.agent, rec.model)].append(rec)

    task_order = {name: i for i, name in enumerate(TASK_TYPES)}
    sev_order = {name: i for i, name in enumerate(SEVERITY_TIERS)}

    cells = [
        CellSummary(
            task_type=task_type,
            severity_tier=severity_tier,
            agent=agent,
            model=model,
            **_aggregate_metrics(group),
        )
        for (task_type, severity_tier, agent, model), group in groups.items()
    ]
    cells.sort(
        key=lambda c: (
            task_order.get(c.task_type, len(TASK_TYPES)),
            sev_order.get(c.severity_tier, len(SEVERITY_TIERS)),
            -c.n_total,
            c.agent,
            c.model,
        )
    )
    return cells


def build_lifecycle_report(output_dir: str | Path, *, since: str = "", until: str = "") -> dict[str, Any]:
    """Build the JSON-serializable PR lifecycle cost report from ``<output_dir>/pack_loop/``."""
    out = Path(output_dir)
    loop_dir = out / "pack_loop"
    loop_paths = (
        sorted(loop_dir.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl"))
        if loop_dir.is_dir()
        else []
    )
    ci_paths = (
        sorted(loop_dir.glob("ci-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl"))
        if loop_dir.is_dir()
        else []
    )

    loop_runs = _load_jsonl_files(loop_paths)
    ci_runs = _load_jsonl_files(ci_paths)
    index = _load_pack_index(out)
    sample_comps = load_sample_comparisons()

    records = join_lifecycle_records(
        loop_runs,
        ci_runs,
        index=index,
        sample_comparisons=sample_comps,
        since=since,
        until=until,
    )
    cells = summarize_cells(records)

    by_ts_records: dict[tuple[str, str], list[WorkLifecycleRecord]] = defaultdict(list)
    for rec in records:
        by_ts_records[(rec.task_type, rec.severity_tier)].append(rec)

    by_ts_cells: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for cell in cells:
        by_ts_cells[(cell.task_type, cell.severity_tier)].append(cell.to_dict())

    by_task_severity: dict[str, dict[str, Any]] = {}
    for task_type in TASK_TYPES:
        for severity_tier in SEVERITY_TIERS:
            bucket = by_ts_records.get((task_type, severity_tier))
            if not bucket:
                continue
            key = f"{task_type}:{severity_tier}"
            by_task_severity[key] = {
                "task_type": task_type,
                "severity_tier": severity_tier,
                **_aggregate_metrics(bucket),
                "agents": by_ts_cells[(task_type, severity_tier)],
            }

    overall = _aggregate_metrics(records)
    by_pool = {pool: sum(1 for r in records if r.attempted and r.pool == pool) for pool in POOLS}

    return {
        "since": since,
        "until": until,
        "task_types": list(TASK_TYPES),
        "severity_tiers": list(SEVERITY_TIERS),
        "pools": list(POOLS),
        "records": {
            "total": overall["n_total"],
            "resolved": overall["n_resolved"],
            "correct_verdict": overall["n_correct_verdict"],
            "nothing": overall["n_nothing"],
            "with_pr": overall["n_with_pr"],
            "followup_prs": overall["n_followup_prs"],
            "initial_usd": overall["initial_usd"],
            "followup_usd": overall["followup_usd"],
            "in_family_followup_usd": overall["in_family_followup_usd"],
            "external_review_usd": overall["external_review_usd"],
            "total_usd": overall["total_usd"],
            "plan_estimated_usd": overall["plan_estimated_usd"],
            "by_pool": by_pool,
        },
        "cells": [cell.to_dict() for cell in cells],
        "by_task_severity": by_task_severity,
    }
