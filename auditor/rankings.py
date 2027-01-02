"""Unified ``task_type x severity`` economic & accuracy rankings engine (#2268, Epic #2260).

Computes deterministic per-cell rankings over full pack lifecycle telemetry (initial fix session plus
follow-up/CI cleanup sessions), pairing economic efficiency (``usd_per_resolved``) with accuracy
(``resolve_rate`` + exact 95% Clopper-Pearson confidence intervals via :mod:`auditor.binomial`), circuit
breaker health (``routing_circuit.json``), and read-only safety context from ``autonomy.json``.

**Spend never moves rank.** Nothing in ``auditor/autonomy.py`` or the trust/merge gates imports this
module, and this module never mutates ``autonomy.json`` or any ``config/*.yaml`` file.

When :mod:`auditor.lifecycle_cost` is available, lifecycle records are delegated to
``lifecycle_cost.build_lifecycle_report``. Until that module lands (or when invoked standalone), a
compact built-in reader joins ``<output_dir>/pack_loop/*.jsonl`` with ``ci-*.jsonl`` and optional
pack index metadata so rankings run standalone against ``dev``.
"""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import math
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auditor import accuracy_bar, binomial, risk
from auditor.contracts import utc_now_iso

logger = logging.getLogger(__name__)

TASK_TYPES: tuple[str, ...] = ("bug_security", "architecture", "module_cycle", "cortex_dedupe")
BUG_SECURITY_SUBCLASSES: tuple[str, ...] = risk.BUG_SECURITY_SUBCLASSES
classify_bug_security_subclass = risk.classify_bug_security_subclass
SEVERITY_TIERS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH")
GROUP_BY_MODES: tuple[str, ...] = ("task_severity", "task", "severity", "subclass_severity")

MIN_CONFIDENT_N = 30
SHORT_SAMPLE_N = 10
# Two-sided 95% Clopper-Pearson interval => each one-sided tail is 2.5% (conf=0.975 in binomial.interval).
CI_ONE_SIDED_CONF = 0.975

_RESULT_RE = re.compile(r"RESULT:\s*([a-z_]+)")
_SESSION_LOG_RE = re.compile(r"\d{4}-\d\d-\d\d\.jsonl")
_CI_LOG_RE = re.compile(r"ci-\d{4}-\d\d-\d\d\.jsonl")
_STOOD_VERDICT = frozenset({"wontfix", "obsolete"})
_STOOD_RESOLVED = frozenset({"resolved", "obsolete"})
_AUTONOMY_RANK_ORDER: dict[str, int] = {
    "report": 0,
    "pr": 1,
    "merge": 2,
}
_AUTONOMY_TIER_RE = re.compile(r"^(?:LOW|MEDIUM|HIGH|CRITICAL|INFO|S\d+)$", re.IGNORECASE)

_CYCLE_STRUCTURED = frozenset({"module_cycle", "private_import", "structure"})
_DEDUPE_KINDS = frozenset({"extraction", "cortex_dedupe", "dedupe"})
_DEDUPE_CLASSES = frozenset({"cortex_dedupe", "cortex_copy", "shared_helper", "duplicate_logic", "extraction"})
_ARCH_KINDS = frozenset({"architecture", "arch"})
_ARCH_CLASSES = frozenset({"architecture", "layer_violation", "boundary_violation"})
_BUG_SEC_KINDS = frozenset({"bug", "security", "bughunt", "bug_security", "nightly", "diff_audit", "finding", "class_guard"})


@dataclass(frozen=True)
class LifecycleRecord:
    """Normalized full-lifecycle outcome and spend for one pack/work item."""

    pack_id: str
    agent: str
    model: str
    task_type: str
    severity: str
    resolved: bool
    success: bool
    initial_usd: float
    cleanup_usd: float
    started_at: str = ""
    pr_url: str = ""
    plan_usd_estimate: float = 0.0
    has_plan_billing: bool = False
    finding_class: str = ""
    subclass: str = ""

    @property
    def total_lifecycle_usd(self) -> float:
        return round(self.initial_usd + self.cleanup_usd, 6)


def classify_task_type(
    *,
    task_type: str = "",
    kind: str = "",
    finding_class: str = "",
    rule: str = "",
    title: str = "",
    pack_id: str = "",
) -> str:
    """Classify a pack or telemetry row into one of :data:`TASK_TYPES` (structured fields first)."""
    explicit = str(task_type or "").strip().lower()
    if explicit in TASK_TYPES:
        return explicit

    k = str(kind or "").strip().lower()
    fc = str(finding_class or "").strip().lower()

    if k in _CYCLE_STRUCTURED or fc in _CYCLE_STRUCTURED:
        return "module_cycle"
    if k in _DEDUPE_KINDS or fc in _DEDUPE_CLASSES:
        return "cortex_dedupe"
    if k in _ARCH_KINDS or fc in _ARCH_CLASSES:
        return "architecture"
    if k in _BUG_SEC_KINDS or fc in risk.SECURITY_CLASSES or fc in {"bug", "security"}:
        return "bug_security"

    # Fall back only to explicit structured identifiers in rule/pack_id (never bare substrings in free-text title).
    id_blob = " ".join(part.strip().lower() for part in (str(rule or ""), str(pack_id or "")) if part)
    if "module_cycle" in id_blob or "private_import" in id_blob or "import_cycle" in id_blob:
        return "module_cycle"
    if "cortex_dedupe" in id_blob or "cortex-dedupe" in id_blob or "pack-extract" in id_blob:
        return "cortex_dedupe"
    if "pack-arch" in id_blob or "layer_violation" in id_blob:
        return "architecture"
    _ = title  # kept in signature for caller compatibility; free-text titles never override structured classification
    return "bug_security"


def classify_severity(raw_severity: Any) -> str:
    """Map a severity string to :data:`SEVERITY_TIERS` via :func:`auditor.risk.tier_of`."""
    return risk.tier_of(str(raw_severity or ""))


def _parse_ts(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _within_window(started_at: str, *, since: str = "", until: str = "") -> bool:
    if not since and not until:
        return True
    at = _parse_ts(started_at)
    if at is None:
        return False
    if since:
        since_dt = _parse_ts(since)
        if since_dt is not None and at < since_dt:
            return False
    if until:
        until_dt = _parse_ts(until)
        if until_dt is not None:
            # Treat bare YYYY-MM-DD as inclusive through the end of that UTC day.
            if len(until.strip()) == 10 and "T" not in until:
                if at.date() > until_dt.date():
                    return False
            elif at >= until_dt:
                return False
    return True


def _safe_float(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    try:
        val = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return val if math.isfinite(val) and val >= 0.0 else 0.0


def _result_word(row: dict[str, Any]) -> str:
    m = _RESULT_RE.match(str(row.get("result_line") or "").strip())
    return m.group(1) if m else ""


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("rankings: skip unreadable jsonl %s: %s", path, exc)
        return rows
    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError) as exc:
            logger.debug("rankings: skip malformed jsonl %s:%d: %s", path.name, line_no, exc)
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _load_pack_index(output_dir: Path) -> dict[str, dict[str, Any]]:
    """Read optional pack index metadata (read-only) to enrich severity, kind, and current status."""
    candidates = (
        output_dir / "agent_packs" / "INDEX.json",
        output_dir / "INDEX.json",
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("rankings: skip unreadable pack index %s: %s", path, exc)
            continue
        entries = data.get("packs") if isinstance(data, dict) else data
        if isinstance(entries, list):
            return {str(e["id"]): e for e in entries if isinstance(e, dict) and e.get("id")}
        if isinstance(entries, dict):
            return {str(k): v for k, v in entries.items() if isinstance(v, dict)}
    return {}


def _normalize_lifecycle_item(item: dict[str, Any], index: dict[str, dict[str, Any]]) -> LifecycleRecord | None:
    """Convert one lifecycle record dict (from ``lifecycle_cost`` or normalized payload) to :class:`LifecycleRecord`."""
    pack_id = str(item.get("pack_id") or item.get("id") or "").strip()
    idx = index.get(pack_id) or {}
    model = str(item.get("model") or item.get("initial_model") or "").strip()
    agent = str(item.get("agent") or item.get("initial_agent") or "").strip()
    if not model and not agent:
        return None
    if not agent:
        agent = model
    if not model:
        model = agent

    fc = str(
        item.get("finding_class")
        or item.get("class")
        or idx.get("finding_class")
        or idx.get("class")
        or ""
    ).strip()
    task_type = classify_task_type(
        task_type=str(item.get("task_type") or ""),
        kind=str(item.get("kind") or idx.get("kind") or ""),
        finding_class=fc,
        rule=str(item.get("rule") or idx.get("rule") or ""),
        title=str(item.get("title") or idx.get("title") or ""),
        pack_id=pack_id,
    )
    explicit_sub = str(item.get("subclass") or "").strip().lower()
    subclass = (
        (explicit_sub if explicit_sub in BUG_SECURITY_SUBCLASSES else classify_bug_security_subclass(fc))
        if task_type == "bug_security"
        else ""
    )
    raw_sev = item.get("severity_tier") or item.get("severity") or item.get("tier") or item.get("raw_severity") or idx.get("severity") or ""
    severity = classify_severity(raw_sev)

    initial_usd = _safe_float(item.get("initial_usd", item.get("initial_cost_usd", item.get("session_usd", 0.0))))
    explicit_cleanup = item.get("cleanup_usd", item.get("followup_usd", item.get("ci_usd")))
    if explicit_cleanup is not None:
        cleanup_usd = _safe_float(explicit_cleanup)
    else:
        cleanup_usd = round(
            _safe_float(item.get("ci_fix_cost_usd", item.get("ci_cost_usd", 0.0)))
            + _safe_float(item.get("conflict_cost_usd", 0.0)) + _safe_float(item.get("review_cost_usd", 0.0)), 6
        )
    total_explicit = item.get("total_lifecycle_usd", item.get("total_cost_usd", item.get("total_usd", item.get("lifecycle_usd"))))
    if total_explicit is not None and initial_usd == 0.0 and cleanup_usd == 0.0:
        initial_usd = _safe_float(total_explicit)
    elif total_explicit is not None:
        total_val = _safe_float(total_explicit)
        if total_val > initial_usd + cleanup_usd + 1e-6:
            cleanup_usd = round(total_val - initial_usd, 6)

    billing = str(item.get("billing") or "api").strip().lower()
    plan_usd_estimate = _safe_float(item.get("plan_usd_estimate", item.get("plan_estimated_usd", 0.0)))
    has_plan_billing = bool(item.get("has_plan_billing")) or billing == "plan" or plan_usd_estimate > 0.0
    if billing == "plan":
        plan_usd_estimate = round(plan_usd_estimate + initial_usd + cleanup_usd, 6)
        initial_usd = 0.0
        cleanup_usd = 0.0

    outcome = str(item.get("outcome") or "").strip().lower()
    status = str(item.get("status_after") or item.get("status") or idx.get("status") or "").strip().lower()
    resolved = bool(item["resolved"]) if "resolved" in item else (outcome == "resolved" if outcome else status in _STOOD_RESOLVED)
    success = bool(item["success"]) if "success" in item else (outcome in ("resolved", "correct_verdict") if outcome else (resolved or status in _STOOD_VERDICT))

    return LifecycleRecord(
        pack_id=pack_id,
        agent=agent,
        model=model,
        task_type=task_type,
        severity=severity,
        resolved=resolved,
        success=success,
        initial_usd=round(initial_usd, 6),
        cleanup_usd=round(cleanup_usd, 6),
        started_at=str(item.get("started_at") or item.get("at") or ""),
        pr_url=str(item.get("pr_url") or ""),
        plan_usd_estimate=round(plan_usd_estimate, 6),
        has_plan_billing=has_plan_billing,
        finding_class=fc,
        subclass=subclass,
    )


def _records_from_lifecycle_report(
    raw: Any,
    *,
    index: dict[str, dict[str, Any]],
    since: str = "",
    until: str = "",
) -> list[LifecycleRecord] | None:
    """Extract :class:`LifecycleRecord` items from a ``lifecycle_cost.build_lifecycle_report`` result."""
    items: Any = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("lifecycles", "records", "packs", "items"):
            candidate = raw.get(key)
            if isinstance(candidate, list):
                items = candidate
                break
    if not isinstance(items, list):
        return None

    records: list[LifecycleRecord] = []
    for item in items:
        to_dict = getattr(item, "to_dict", None)
        row = to_dict() if callable(to_dict) else item
        if not isinstance(row, dict) or row.get("attempted") is False:  # charged, but its provider never answered
            continue
        rec = _normalize_lifecycle_item(row, index)
        if rec is None:
            continue
        if rec.started_at and not _within_window(rec.started_at, since=since, until=until):
            continue
        records.append(rec)
    return records


def _load_pack_loop_logs(output_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read dated ``pack_loop/YYYY-MM-DD.jsonl`` and ``ci-YYYY-MM-DD.jsonl`` logs."""
    loop_dir = output_dir / "pack_loop"
    if not loop_dir.is_dir():
        return [], []
    loop_rows: list[dict[str, Any]] = []
    ci_rows: list[dict[str, Any]] = []
    for path in sorted(loop_dir.glob("*.jsonl")):
        if _CI_LOG_RE.fullmatch(path.name):
            ci_rows.extend(_read_jsonl(path))
        elif _SESSION_LOG_RE.fullmatch(path.name):
            loop_rows.extend(_read_jsonl(path))
    return loop_rows, ci_rows


def _load_via_lifecycle_cost(
    output_dir: Path,
    *,
    index: dict[str, dict[str, Any]],
    since: str = "",
    until: str = "",
) -> list[LifecycleRecord] | None:
    """Delegate to ``auditor.lifecycle_cost`` (``join_lifecycle_records`` or ``build_lifecycle_report``)."""
    try:
        lifecycle_cost = importlib.import_module("auditor.lifecycle_cost")
    except ImportError:
        return None

    joiner = getattr(lifecycle_cost, "join_lifecycle_records", None)
    if callable(joiner):
        try:
            loop_rows, ci_rows = _load_pack_loop_logs(output_dir)
            sample_loader = getattr(lifecycle_cost, "load_sample_comparisons", None)
            sample_comps = sample_loader() if callable(sample_loader) else ()
            raw_joined = joiner(loop_rows, ci_rows, index=index, sample_comparisons=sample_comps, since=since, until=until)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("rankings: lifecycle_cost.join_lifecycle_records failed, using fallback: %s", exc)
            return None
        return _records_from_lifecycle_report(raw_joined, index=index, since=since, until=until)

    builder = getattr(lifecycle_cost, "build_lifecycle_report", None)
    if not callable(builder):
        return None

    kwargs: dict[str, Any] = {}
    params: Mapping[str, inspect.Parameter] = {}
    try:
        params = inspect.signature(builder).parameters
    except (TypeError, ValueError):
        params = {}
    if since and "since" in params:
        kwargs["since"] = since
    if until and "until" in params:
        kwargs["until"] = until

    try:
        raw = builder(output_dir, **kwargs)
    except (OSError, ValueError, TypeError) as exc:
        logger.warning("rankings: lifecycle_cost.build_lifecycle_report failed, using fallback: %s", exc)
        return None
    return _records_from_lifecycle_report(raw, index=index, since=since, until=until)


def _own_resolves(records: list[LifecycleRecord], output_dir: Path) -> list[LifecycleRecord]:
    """*records* with a resolve that belongs to another agent taken back. A pack one model failed and a later one
    resolved reads as resolved in both sessions, so the first one's accuracy grew with every retry. Only the server's
    own record of who resolved it takes one back: a pack it has no named agent for keeps what its session said."""
    from auditor.comparison_report import load_credits

    credits = load_credits(output_dir)
    out: list[LifecycleRecord] = []
    for rec in records:
        by = {agent for _, agent in credits.get(rec.pack_id, []) if agent}
        others = rec.resolved and by and rec.agent not in by
        out.append(replace(rec, resolved=False, success=False) if others else rec)
    return out


def _is_untried(row: dict[str, Any]) -> bool:
    return bool(
        (row.get("refused") or row.get("limited") or row.get("box_refused"))
        and (row.get("unanswered") or _safe_float(row.get("cost_usd")) == 0.0)
    )


def _load_fallback_lifecycles(
    output_dir: Path,
    *,
    index: dict[str, dict[str, Any]],
    since: str = "",
    until: str = "",
) -> list[LifecycleRecord]:
    """Standalone reader for ``<output_dir>/pack_loop/*.jsonl`` + ``ci-*.jsonl``.

    Joins initial fix sessions with follow-up sessions and CI cleanup sessions on the same
    ``pack_id`` or ``pr_url`` so models pay full lifecycle cost (initial + cleanup).

    The index's status is the pack's, not an attempt's: it counts as a row's resolve only when the index names that
    row's PR, or the server credits that row's agent with resolving the pack.
    """
    from auditor.comparison_report import load_credits
    from auditor.pack_loop import turned_away

    raw_loop, raw_ci = _load_pack_loop_logs(output_dir)
    if not raw_loop and not raw_ci:
        return []
    initial_rows = [r for r in raw_loop if not r.get("preflight") and not _is_untried(r) and not turned_away(r)]
    ci_rows = [r for r in raw_ci if not _is_untried(r) and not turned_away(r)]

    credits = load_credits(output_dir)

    # Group initial + follow-up sessions per (pack_id, agent, model), preserving chronological order.
    lifecycles: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_pack_keys: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    by_pr_owner: dict[str, tuple[str, str, str]] = {}

    def _row_sort_key(row: dict[str, Any]) -> str:
        return str(row.get("started_at") or row.get("at") or "")

    initial_rows.sort(key=_row_sort_key)
    for seq, row in enumerate(initial_rows):
        started_at = str(row.get("started_at") or row.get("at") or "")
        raw_pick = row.get("pick")
        pick: dict[str, Any] = raw_pick if isinstance(raw_pick, dict) else {}
        pack_id = str(pick.get("id") or row.get("pack_id") or "").strip()
        model = str(row.get("model") or "").strip()
        agent = str(row.get("agent") or "").strip() or model
        if not model:
            model = agent
        if not model and not agent:
            continue

        key_pack = pack_id or str(row.get("session_id") or f"anon-{seq}")
        lc_key = (key_pack, agent, model)
        # Track all known lifecycles per pack (even outside the date window) so filtered views
        # never mistake a multi-model pack for a single-model pack on pack_id-only CI rows.
        if pack_id:
            by_pack_keys[pack_id].add(lc_key)
        if started_at and not _within_window(started_at, since=since, until=until):
            continue
        idx = index.get(pack_id) or {}
        cost = _safe_float(row.get("cost_usd"))
        is_plan = str(row.get("billing") or "api").strip().lower() == "plan"
        status_after = str(row.get("status_after") or "").strip().lower()
        word = _result_word(row)
        pr_url = str(row.get("pr_url") or "").strip()
        now_status = str(idx.get("status") or "").strip().lower()
        index_pr = str(idx.get("draft_pr_url") or "").strip()
        own_pr = bool(pr_url) and (
            pr_url.rstrip("/") == index_pr.rstrip("/") or any(by == agent for _, by in credits.get(pack_id, []))
        )

        row_resolved = bool(
            row.get("resolved") is True
            or status_after == "resolved"
            or word == "resolved"
            or (own_pr and now_status in _STOOD_RESOLVED)
        )
        row_success = bool(
            row.get("success") is True
            or row_resolved
            or status_after in _STOOD_VERDICT
            or word == "wontfix"
        )

        if lc_key not in lifecycles:
            raw_sev = pick.get("severity") or row.get("severity") or row.get("tier") or idx.get("severity") or ""
            fc = str(
                pick.get("class")
                or pick.get("finding_class")
                or row.get("finding_class")
                or idx.get("finding_class")
                or idx.get("class")
                or ""
            ).strip()
            task_type = classify_task_type(
                task_type=str(pick.get("task_type") or row.get("task_type") or ""),
                kind=str(pick.get("kind") or row.get("kind") or idx.get("kind") or ""),
                finding_class=fc,
                rule=str(pick.get("rule") or row.get("rule") or idx.get("rule") or ""),
                title=str(pick.get("title") or row.get("title") or idx.get("title") or ""),
                pack_id=pack_id,
            )
            lifecycles[lc_key] = {
                "pack_id": pack_id,
                "agent": agent,
                "model": model,
                "task_type": task_type,
                "finding_class": fc,
                "subclass": classify_bug_security_subclass(fc) if task_type == "bug_security" else "",
                "severity": classify_severity(raw_sev),
                "initial_usd": 0.0 if is_plan else cost,
                "cleanup_usd": 0.0,
                "plan_usd_estimate": cost if is_plan else 0.0,
                "has_plan_billing": is_plan,
                "resolved": row_resolved,
                "success": row_success,
                "started_at": started_at,
                "pr_url": pr_url,
            }
        else:
            entry = lifecycles[lc_key]
            # Subsequent attempts on the same pack count as follow-up/cleanup spend (plan estimates kept separate).
            if is_plan:
                entry["plan_usd_estimate"] += cost
                entry["has_plan_billing"] = True
            else:
                entry["cleanup_usd"] += cost
            entry["resolved"] = entry["resolved"] or row_resolved
            entry["success"] = entry["success"] or row_success
            if pr_url and not entry["pr_url"]:
                entry["pr_url"] = pr_url

        if pr_url:
            by_pr_owner[pr_url] = lc_key

    # Join CI / follow-up cleanup sessions onto the owning initial lifecycle by pr_url, or by
    # pack_id only when exactly one lifecycle exists for that pack (never guess across models)
    # and the PR URLs do not conflict.
    ci_rows.sort(key=_row_sort_key)
    for row in ci_rows:
        started_at = str(row.get("started_at") or row.get("at") or "")
        if started_at and not _within_window(started_at, since=since, until=until):
            continue
        pr_url = str(row.get("url") or row.get("pr_url") or "").strip()
        pack_id = str(row.get("pack_id") or "").strip()
        owner = by_pr_owner.get(pr_url) if pr_url else None
        if owner is None and pack_id:
            candidates = by_pack_keys.get(pack_id)
            if candidates and len(candidates) == 1:
                candidate = next(iter(candidates))
                if candidate in lifecycles:
                    owner_pr = lifecycles[candidate]["pr_url"]
                    if not pr_url or not owner_pr or owner_pr == pr_url:
                        owner = candidate
                    else:
                        logger.debug(
                            "rankings: skipping conflicting pr_url CI cleanup attribution for %s (%r != %r)",
                            pack_id,
                            pr_url,
                            owner_pr,
                        )
            elif candidates:
                logger.debug(
                    "rankings: skipping ambiguous pack_id CI cleanup attribution for %s (%d lifecycles, pr_url=%r)",
                    pack_id,
                    len(candidates),
                    pr_url,
                )
        if owner is not None:
            ci_cost = _safe_float(row.get("cost_usd"))
            if str(row.get("billing") or "api").strip().lower() == "plan":
                lifecycles[owner]["plan_usd_estimate"] += ci_cost
                lifecycles[owner]["has_plan_billing"] = True
            else:
                lifecycles[owner]["cleanup_usd"] += ci_cost

    out = [
        LifecycleRecord(
            pack_id=e["pack_id"],
            agent=e["agent"],
            model=e["model"],
            task_type=e["task_type"],
            severity=e["severity"],
            resolved=bool(e["resolved"]),
            success=bool(e["success"]),
            initial_usd=round(e["initial_usd"], 6),
            cleanup_usd=round(e["cleanup_usd"], 6),
            started_at=e["started_at"],
            pr_url=e["pr_url"],
            plan_usd_estimate=round(e["plan_usd_estimate"], 6),
            has_plan_billing=bool(e["has_plan_billing"]),
            finding_class=str(e.get("finding_class") or ""),
            subclass=str(e.get("subclass") or ""),
        )
        for e in lifecycles.values()
    ]
    out.sort(key=lambda r: (r.started_at, r.pack_id, r.agent, r.model))
    return out


def load_autonomy_context(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Read ``<output_dir>/autonomy.json`` (read-only) for safety rank and harm counts per unit."""
    path = Path(output_dir) / "autonomy.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("rankings: skip unreadable autonomy.json at %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        return {}
    units = data.get("units")
    if isinstance(units, dict):
        return {str(k): v for k, v in units.items() if isinstance(v, dict)}
    return {}


def _extract_harm_count(unit: dict[str, Any]) -> int:
    for key in ("harm_events", "harms", "harm_count"):
        val = unit.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return max(0, val)
        # An empty list is an absent source, not a zero count. Returning
        # len([]) here would hide harms/harm_count/harm_prs on the same unit.
        if isinstance(val, list) and val:
            return len(val)
    harm_prs = unit.get("harm_prs")
    if isinstance(harm_prs, list):
        return len(harm_prs)
    return 0


def _declared_autonomy_ids(unit: dict[str, Any]) -> set[str]:
    agent = str(unit.get("agent") or "").strip()
    if agent:
        return {agent}
    model = str(unit.get("model") or "").strip()
    return {model} if model else set()


def _autonomy_unit_matches(key: str, unit: dict[str, Any], candidates: set[str]) -> bool:
    """Return True when *unit* belongs to one of *candidates* by declared agent/model or exact key identity."""
    declared_ids = _declared_autonomy_ids(unit)
    if declared_ids:
        return bool(declared_ids & candidates)
    if key in candidates:
        return True
    sep_idx = max(key.rfind("/"), key.rfind("|"))
    if sep_idx <= 0 or sep_idx == len(key) - 1:
        return False
    ident, tier = key[:sep_idx], key[sep_idx + 1 :]
    if ident not in candidates:
        return False
    declared_tier = str(unit.get("tier") or "").strip()
    return (bool(declared_tier) and tier.upper() == declared_tier.upper()) or bool(
        _AUTONOMY_TIER_RE.match(tier)
    )


def _lookup_autonomy(
    units: dict[str, dict[str, Any]],
    *,
    agent: str,
    model: str,
    severity: str | None,
) -> tuple[str, int]:
    """Read-only lookup of ``(autonomy_rank, harm_events)`` for an agent/model and optional severity tier."""
    if not units:
        return "unknown", 0

    candidates = list(dict.fromkeys(c for c in (str(agent or "").strip(), str(model or "").strip()) if c))
    if not candidates:
        return "unknown", 0
    candidate_set = set(candidates)
    if severity:
        severity = severity.upper()
        for ident in candidates:
            for sep in ("/", "|"):
                direct = units.get(f"{ident}{sep}{severity}")
                if isinstance(direct, dict):
                    declared_ids = _declared_autonomy_ids(direct)
                    declared_tier = str(direct.get("tier") or "").strip().upper()
                    if (not declared_ids or ident in declared_ids) and (
                        not declared_tier or declared_tier == severity
                    ):
                        return str(direct.get("rank") or "unknown"), _extract_harm_count(direct)
            for unit in units.values():
                if ident in _declared_autonomy_ids(unit) and str(unit.get("tier") or "").strip().upper() == severity:
                    return str(unit.get("rank") or "unknown"), _extract_harm_count(unit)

    # Aggregate across tiers when severity is pooled (by="task") or no tier-specific match exists.
    matched = [unit for key, unit in units.items() if _autonomy_unit_matches(key, unit, candidate_set)]
    if not matched:
        return "unknown", 0
    ranks = [str(u.get("rank") or "unknown") for u in matched]
    known_ranks = [r for r in ranks if r in _AUTONOMY_RANK_ORDER]
    rank = min(known_ranks, key=lambda r: _AUTONOMY_RANK_ORDER[r]) if known_ranks else ranks[0]
    harms = sum(_extract_harm_count(u) for u in matched)
    return rank, harms


def _failure_count(entry: Mapping[str, Any]) -> int:
    """The failures in a row that tripped a breaker: under ``metrics`` as ``task_routing`` writes it. 0 when unreadable."""
    metrics = entry.get("metrics")
    raw = entry.get("consecutive_failures") or entry.get("failures") or (
        metrics.get("consecutive_failures") if isinstance(metrics, Mapping) else 0)
    return int(_safe_float(raw))


def load_routing_circuit(output_dir: str | Path) -> list[dict[str, Any]]:
    """Read ``<output_dir>/routing_circuit.json`` (read-only) and return normalized tripped circuit entries."""
    path = Path(output_dir) / "routing_circuit.json"
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("rankings: skip unreadable routing_circuit.json at %s: %s", path, exc)
        return []

    raw_entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                raw_entries.append((str(item.get("model") or item.get("agent") or ""), item))
    elif isinstance(data, dict):
        container: Any = None
        for key in ("tripped", "circuits", "models", "breakers"):
            if isinstance(data.get(key), (dict, list)):
                container = data[key]
                break
        if isinstance(container, list):
            for item in container:
                if isinstance(item, dict):
                    raw_entries.append((str(item.get("model") or item.get("agent") or ""), item))
        elif isinstance(container, dict):
            for k, v in container.items():
                if isinstance(v, dict):
                    raw_entries.append((str(k), v))
                elif isinstance(v, bool) and v:
                    raw_entries.append((str(k), {"tripped": True}))
        else:
            for k, v in data.items():
                if isinstance(v, dict):
                    raw_entries.append((str(k), v))

    tripped: list[dict[str, Any]] = []
    for key, entry in raw_entries:
        state = str(entry.get("state") or entry.get("status") or "").strip().lower()
        is_tripped = bool(
            entry.get("tripped") is True
            or entry.get("is_tripped") is True
            or state in ("tripped", "open", "halted", "disabled")
        )
        if not is_tripped:
            continue
        model = str(entry.get("model") or "").strip()
        agent = str(entry.get("agent") or "").strip()
        task_type = str(entry.get("task_type") or "").strip().lower()
        severity = str(entry.get("severity") or entry.get("tier") or "").strip().upper()  # task_routing writes "tier"
        if not model and not agent and key:
            parts = key.split("|")
            if len(parts) == 3 and parts[0] in TASK_TYPES:
                task_type = task_type or parts[0]
                severity = severity or parts[1].upper()
                model = parts[2]
            elif len(parts) == 3 and parts[1] in TASK_TYPES:
                model = parts[0]
                task_type = task_type or parts[1]
                severity = severity or parts[2].upper()
            else:
                model = key
        tripped.append(
            {
                "key": key or model or agent,
                "model": model,
                "agent": agent,
                "task_type": task_type,
                "severity": severity,
                "reason": str(entry.get("reason") or entry.get("error") or "circuit breaker tripped"),
                "tripped_at": str(entry.get("tripped_at") or entry.get("since") or ""),
                "consecutive_failures": _failure_count(entry),
            }
        )
    return tripped


def _canonical_id(raw: str) -> str:
    text = str(raw or "").strip()
    return text.rsplit("/", 1)[-1] if "/" in text else text


def _match_circuit_trip(
    tripped_entries: list[dict[str, Any]],
    *,
    agent: str,
    model: str,
    task_type: str | None,
    severity: str | None,
) -> tuple[bool, str]:
    targets = {model, agent, _canonical_id(model)}
    for entry in tripped_entries:
        entry_ids = {
            x
            for x in (entry["model"], _canonical_id(entry["model"]), entry["agent"], entry["key"], _canonical_id(entry["key"]))
            if x
        }
        if not (entry_ids & targets):
            continue
        if entry["task_type"] and entry["task_type"] != task_type:
            continue
        if entry["severity"] and entry["severity"] != severity:
            continue
        return True, entry["reason"]
    return False, ""


def _confidence_label(n_total: int, min_confident_n: int) -> str:
    if n_total >= min_confident_n:
        return "high"
    if n_total >= SHORT_SAMPLE_N:
        return "short"
    return "low"


def _rank_sort_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """Deterministic economic & accuracy sort key.

    1. Non-tripped models before circuit-tripped models.
    2. Proven models first (:mod:`auditor.accuracy_bar`: sample and the bottom of the interval), then those the
       floor doesn't rule out yet (a sufficient sample before a small one, so one lucky pack doesn't outrank a
       hundred), then below-floor models, then tripped models last.
    3. Within each tier: lowest ``usd_per_resolved``, then highest ``resolve_rate``, then highest
       ``resolve_ci_low``, then highest ``n_total``, then lexical ``(model, agent)``.
    """
    tripped = bool(row["circuit_tripped"])
    proven = bool(row["accuracy_proven"])
    meets_floor = bool(row["meets_accuracy_floor"])
    upr = row["usd_per_resolved"]

    if tripped:
        tier = 3
    elif proven and upr is not None:
        tier = 0
    elif meets_floor and upr is not None:
        tier = 1
    else:
        tier = 2

    cost_key = float(upr) if upr is not None else math.inf
    return (
        tier,
        tier == 1 and not row["sufficient_sample"],
        cost_key,
        -float(row["resolve_rate"]),
        -float(row["resolve_ci_low"]),
        -int(row["n_total"]),
        str(row["model"]),
        str(row["agent"]),
    )


def _brief_recommendation(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "agent": row["agent"],
        "model": row["model"],
        "usd_per_resolved": row["usd_per_resolved"],
        "resolve_rate": row["resolve_rate"],
        "resolve_ci_low": row["resolve_ci_low"],
        "resolve_ci_high": row["resolve_ci_high"],
        "n_total": row["n_total"],
        "confidence": row["confidence"],
        "autonomy_rank": row["autonomy_rank"],
    }


def compute_rankings(
    output_dir: str | Path,
    *,
    by: str = "task_severity",
    task_type: str = "",
    severity: str = "",
    subclass: str = "",
    min_sample: int = 1,
    since: str = "",
    until: str = "",
    min_confident_n: int = MIN_CONFIDENT_N,
) -> dict[str, Any]:
    """Compute unified ``task_type x severity`` economic and accuracy rankings.

    Reads lifecycle telemetry via :mod:`auditor.lifecycle_cost` when available, falling back to
    ``<output_dir>/pack_loop/*.jsonl`` + ``ci-*.jsonl``. Attaches read-only ``autonomy.json``
    context and ``routing_circuit.json`` circuit breaker state. Never mutates state or config.
    """
    if by not in GROUP_BY_MODES:
        raise ValueError(f"by must be one of {GROUP_BY_MODES}, got {by!r}")
    if min_sample < 1:
        raise ValueError(f"min_sample must be >= 1, got {min_sample}")
    if min_confident_n < 1:
        raise ValueError(f"min_confident_n must be >= 1, got {min_confident_n}")
    for bound, given in (("since", since), ("until", until)):
        if given and _parse_ts(given) is None:  # ignored, it would rank every run as if in the window
            raise ValueError(f"{bound} must be an ISO date or time, such as 2026-12-01, got {given!r}")

    out_path = Path(output_dir)
    index = _load_pack_index(out_path)
    records = _load_via_lifecycle_cost(out_path, index=index, since=since, until=until)
    source = "lifecycle_cost"
    if records is None:
        records = _load_fallback_lifecycles(out_path, index=index, since=since, until=until)
        source = "pack_loop_fallback"
    records = _own_resolves(records, out_path)

    want_task = str(task_type or "").strip().lower()
    want_sev = str(severity or "").strip().upper()
    want_sub = str(subclass or "").strip().lower()
    if want_sev and want_sev not in SEVERITY_TIERS:
        want_sev = classify_severity(want_sev)

    filtered = [
        r
        for r in records
        if (not want_task or r.task_type == want_task)
        and (not want_sev or r.severity == want_sev)
        and (by != "subclass_severity" or r.task_type == "bug_security")
        and (not want_sub or r.subclass == want_sub)
    ]

    autonomy_units = load_autonomy_context(out_path)
    tripped_entries = load_routing_circuit(out_path)

    grouped: dict[tuple[str | None, str | None, str | None], dict[tuple[str, str], list[LifecycleRecord]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for rec in filtered:
        if by == "task_severity":
            gkey: tuple[str | None, str | None, str | None] = (rec.task_type, rec.severity, None)
        elif by == "subclass_severity":
            gkey = (rec.task_type, rec.severity, rec.subclass or "general")
        elif by == "task":
            gkey = (rec.task_type, None, None)
        else:
            gkey = (None, rec.severity, None)
        grouped[gkey][(rec.agent, rec.model)].append(rec)

    task_order = {t: i for i, t in enumerate(TASK_TYPES)}
    sev_order = {s: i for i, s in enumerate(SEVERITY_TIERS)}
    sub_order = {sub: i for i, sub in enumerate(BUG_SECURITY_SUBCLASSES)}

    groups: list[dict[str, Any]] = []
    confident_cells = 0
    tripped_models: set[str] = set()

    for (g_task, g_sev, g_sub), by_candidate in sorted(
        grouped.items(),
        key=lambda kv: (
            task_order.get(kv[0][0] or "", 99),
            sub_order.get(kv[0][2] or "", 99),
            sev_order.get(kv[0][1] or "", 99),
        ),
    ):
        ranked_models: list[dict[str, Any]] = []
        for (agent, model), recs in by_candidate.items():
            n_total = len(recs)
            if n_total < min_sample:
                continue
            n_resolved = sum(1 for r in recs if r.resolved)
            n_success = sum(1 for r in recs if r.success)
            resolve_rate = round(n_resolved / n_total, 4)
            success_rate = round(n_success / n_total, 4)
            ci_low, ci_high = binomial.interval(n_resolved, n_total, conf=CI_ONE_SIDED_CONF)
            resolve_ci_low = round(ci_low, 4)
            resolve_ci_high = round(ci_high, 4)

            backed_recs = [r for r in recs if not r.has_plan_billing]
            n_plan = len(recs) - len(backed_recs)
            plan_usd_estimate = round(sum(r.plan_usd_estimate for r in recs), 4)
            initial_usd = round(sum(r.initial_usd for r in backed_recs), 4)
            cleanup_usd = round(sum(r.cleanup_usd for r in backed_recs), 4)
            total_lifecycle_usd = round(sum(r.total_lifecycle_usd for r in backed_recs), 4)
            backed_resolved = sum(1 for r in backed_recs if r.resolved)
            backed_success = sum(1 for r in backed_recs if r.success)
            usd_per_resolved = round(total_lifecycle_usd / backed_resolved, 4) if backed_resolved > 0 else None
            usd_per_success = round(total_lifecycle_usd / backed_success, 4) if backed_success > 0 else None
            cleanup_overhead_ratio = (
                round(cleanup_usd / total_lifecycle_usd, 4) if total_lifecycle_usd > 0.0 else 0.0
            )

            sufficient_sample = n_total >= min_confident_n
            confidence = _confidence_label(n_total, min_confident_n)
            meets_accuracy_floor = accuracy_bar.could_meet(n_resolved, ci_high, g_sev)
            accuracy_proven = sufficient_sample and accuracy_bar.proven(ci_low, g_sev)

            circuit_tripped, circuit_reason = _match_circuit_trip(
                tripped_entries,
                agent=agent,
                model=model,
                task_type=g_task or want_task or None,
                severity=g_sev or want_sev or None,
            )
            if circuit_tripped:
                tripped_models.add(model)

            autonomy_rank, harm_events = _lookup_autonomy(
                autonomy_units,
                agent=agent,
                model=model,
                severity=g_sev,
            )

            ranked_models.append(
                {
                    "agent": agent,
                    "model": model,
                    "n_total": n_total,
                    "n_resolved": n_resolved,
                    "n_success": n_success,
                    "resolve_rate": resolve_rate,
                    "success_rate": success_rate,
                    "resolve_ci_low": resolve_ci_low,
                    "resolve_ci_high": resolve_ci_high,
                    "sufficient_sample": sufficient_sample,
                    "confidence": confidence,
                    "meets_accuracy_floor": meets_accuracy_floor,
                    "accuracy_proven": accuracy_proven,
                    "accuracy_floor": accuracy_bar.floor_for(g_sev),
                    "initial_usd": initial_usd,
                    "cleanup_usd": cleanup_usd,
                    "total_lifecycle_usd": total_lifecycle_usd,
                    "plan_usd_estimate": plan_usd_estimate,
                    "n_plan": n_plan,
                    "usd_per_resolved": usd_per_resolved,
                    "usd_per_success": usd_per_success,
                    "cleanup_overhead_ratio": cleanup_overhead_ratio,
                    "circuit_tripped": circuit_tripped,
                    "circuit_reason": circuit_reason,
                    "autonomy_rank": autonomy_rank,
                    "harm_events": harm_events,
                }
            )

        if not ranked_models:
            continue

        ranked_models.sort(key=_rank_sort_key)
        for idx_rank, row in enumerate(ranked_models, 1):
            row["rank"] = idx_rank

        # Small-n noise never masquerades as an authoritative primary winner.
        primary_row = next(
            (
                r
                for r in ranked_models
                if not r["circuit_tripped"]
                and r["accuracy_proven"]
                and r["usd_per_resolved"] is not None
            ),
            None,
        )
        standby_row = next(
            (
                r
                for r in ranked_models
                if r is not primary_row
                and not r["circuit_tripped"]
                and r["meets_accuracy_floor"]
                and r["usd_per_resolved"] is not None
            ),
            None,
        )
        if primary_row is not None:
            confident_cells += 1

        if by == "task_severity":
            group_key = f"{g_task}|{g_sev}"
        elif by == "subclass_severity":
            group_key = f"{g_task}:{g_sub}|{g_sev}"
        elif by == "task":
            group_key = str(g_task)
        else:
            group_key = str(g_sev)

        group_row: dict[str, Any] = {
            "key": group_key,
            "task_type": g_task,
            "severity": g_sev,
            **({"subclass": g_sub} if g_sub is not None else {}),
            "ranked_models": ranked_models,
            "recommended_primary": _brief_recommendation(primary_row) if primary_row else None,
            "recommended_standby": _brief_recommendation(standby_row) if standby_row else None,
        }
        groups.append(group_row)

    filters_out: dict[str, Any] = {
        "task_type": want_task or None,
        "severity": want_sev or None,
        "min_sample": min_sample,
        "min_confident_n": min_confident_n,
        "since": since or None,
        "until": until or None,
    }
    if by == "subclass_severity" or want_sub:
        filters_out["subclass"] = want_sub or None

    return {
        "generated_at": utc_now_iso(),
        "source": source,
        "by": by,
        "filters": filters_out,
        "groups": groups,
        "summary": {
            "total_groups": len(groups),
            "total_records": len(filtered),
            "total_lifecycle_usd": round(sum(r.total_lifecycle_usd for r in filtered if not r.has_plan_billing), 4),
            "total_cleanup_usd": round(sum(r.cleanup_usd for r in filtered if not r.has_plan_billing), 4),
            "total_plan_usd_estimate": round(sum(r.plan_usd_estimate for r in filtered), 4),
            "confident_cells": confident_cells,
            "tripped_models": sorted(tripped_models),
        },
    }
