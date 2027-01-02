"""The action record (#546 task 3): one normalised line per agent action, joined from the records that already hold
each fact. Nothing here is a new write path: it is a view, rebuilt on every read.

=================  ==========================================================================================
Source             What it gives
=================  ==========================================================================================
``action_log``     ``reports/api_actions.jsonl`` (:mod:`auditor.action_log`): one line per write request, its
                   caller (the agent the server resolved from the token), route, status, time, request id, and
                   since #544 its origin, session label and ``detail``. ``/mcp`` is left out: the MCP server
                   forwards each tool call to the API, where it is logged again under its own route.
``pack_loop``      ``reports/pack_loop/<date>.jsonl``: one line per pack-loop session, with its model, billing,
                   cost, the pack's status after, the PR, the session id and (from this change) the session
                   token's sha256 prefix and its token counts.
``ci_log``         ``reports/pack_loop/ci-<date>.jsonl`` (from this change): one line per CI fix session.
``ledger``         The spend ledger (:mod:`auditor.spend_ledger`), read-only: every model call's tokens and price
                   by lane and model. A ``pack_loop`` row is joined to its session by the session id in its key
                   (or, before keys, by its pack and time); a row of any other lane is an action of its own.
=================  ==========================================================================================

Pack facts (repo, severity, class, the cited file) come from the pack index; the status a request wrote and the
outcome of a ``validate_patch`` run from the packs' ``status_history`` and ``verification.attempts``, by request id.

**Fields.** ``agent`` is the server's: the token's agent on a request, the agent a pack-loop session ran as, or
``system`` for a ledger row no agent spent; the shared token is ``token``. ``model`` is the session's model, or
on a request the model the token's agent id names (``claude-code:claude-opus-5.5`` → ``claude-opus-5-5``);
None for the shared token. ``tier`` is the pack's risk tier, from its severity by :func:`risk_tier` (the mapping
``pack_loop.route`` routes by); ``security`` is a flag beside it, never a tier. ``outcome`` and ``error_class``
reuse the words already in the records: the attempt outcomes (``agent_usage.PASSED_OUTCOMES`` /
``FAILED_OUTCOMES``), ``validate_patch``'s outcomes from #544 (``tripwire``, ``not_applied`` …), the
``outcome_causes`` cause of an ``unverified`` run, a session's ``status_after`` and Claude Code's error subtype.

**Cost is never estimated.** ``usd`` is set only when a ledger row (``cost_basis: ledger``) or the run log's own
figure for an API-billed session (``run_log``) backs it; a session the ledger charged at its cap because its real
cost never came back is ``cap``, an upper bound. A plan-billed session is ``billing: plan`` with no ``usd``: its
figure is Claude Code's estimate of plan usage, not money. A request costs no model call of its own: its ``usd``
is None and the money is on the session it belongs to (``session_id``). An interactive session's usage is in no
server record: its actions are here, unpriced, ``billing: unknown``.

**Trace.** A request's ``request_id`` is on the pack history entry and the validation attempt it wrote; a
pack-loop session's requests carry its ``session_id``, joined by the session token's sha256 prefix and the
session's time window (before the run log kept the prefix: the agent, the pack and the window). This record,
keyed by those two ids, is the trace: no tracing backend is kept (#527 task 8).

Read-only and display only: cost and every self-described field (origin, session label) are for economic
efficiency, never for trust. Nothing that gates, resolves or attributes work imports this module
(``test_action_record::test_no_gate_reads_the_action_record``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, get_args

from auditor import risk
from auditor.risk import Tier
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

ActionType = Literal[
    # a pack's status, by what a request asked for (``status`` when the line doesn't say)
    "claim", "release", "resolve", "unverified", "wontfix", "obsolete", "status",
    # the rest of the pack loop's requests
    "validate", "feedback", "guard",
    # the server merging an agent's PR on its request (#546 task 5), merged or refused
    "merge",
    # the server tagging a repo nightly, rc or release on a request (#608), tagged or refused
    "tag",
    # an agent registering the PR it opened (#1022); the record is information only
    "pr_open",
    # an agent recording the review it gave a PR (#713); the record is information only
    "pr_review",
    # an agent taking or dropping the lease on its own blocked PR (auditor/unblock.py), or asking for a cleanup pass
    "unblock",
    # model sessions: a pack-loop session, a CI fix session
    "session", "ci_fix",
    # model calls of the server's own jobs, by ledger lane
    "scan", "wiki", "ask", "judge", "eval", "hunt", "conductor",
    # a person's or job's other writes
    "label", "decision", "merge_refresh", "git", "admin",
]
ACTION_TYPES: tuple[str, ...] = get_args(ActionType)
Billing = Literal["api", "plan", "unknown"]
BILLINGS: tuple[str, ...] = get_args(Billing)
TIERS: tuple[str, ...] = risk.TIERS  # one definition with pack_loop.route and the trust ranks (auditor/risk.py)
Source = Literal["action_log", "pack_loop", "ci_log", "ledger"]
SOURCES: tuple[str, ...] = get_args(Source)
CostBasis = Literal["ledger", "run_log", "cap"]
COST_BASES: tuple[str, ...] = get_args(CostBasis)

STATUS_ROUTE = "/audit/packs/{pack_id}/status"
VALIDATE_ROUTE = "/audit/validate_patch"
SKIP_ROUTES = frozenset({"/mcp"})  # the transport: each tool call it forwards is logged again under its own route
# Every write route of the API and the action it is. ``None``: the pack status route, typed by the status it wrote.
# A route missing here fails test_action_record::test_every_write_route_has_an_action_type.
ROUTE_TYPES: dict[str, ActionType | None] = {
    "POST " + STATUS_ROUTE: None,
    "POST " + VALIDATE_ROUTE: "validate",
    "POST /audit/validate": "validate",
    "POST /audit/packs/{pack_id}/feedback": "feedback",
    "POST /audit/packs/{pack_id}/move": "wontfix",
    "POST /audit/packs/{pack_id}/guard": "guard",
    "POST /audit/run": "scan",
    "POST /audit/runs/{run_id}/cancel": "admin",
    "DELETE /audit/runs/{run_id}": "admin",
    "POST /audit/diff": "scan",
    "POST /audit/wiki/{repo}/regenerate": "wiki",
    "POST /audit/wiki/{repo}/ask": "ask",
    "POST /audit/wiki/{repo}/report": "wiki",
    "POST /audit/extraction/{candidate_id}/decision": "decision",
    "DELETE /audit/extraction/{candidate_id}/decision": "decision",
    "POST /audit/cycles/{cycle_id}/decision": "decision",
    "DELETE /audit/cycles/{cycle_id}/decision": "decision",
    "POST /audit/chancellor/defer": "decision",
    "POST /audit/chancellor/reject": "decision",
    "POST /audit/cycles/{cycle_id}/proposal": "decision",
    "POST /audit/class-relabel": "label",
    "POST /audit/class-gold": "label",
    "POST /audit/class-gold/recheck": "label",
    "POST /audit/class-gold/settle": "label",
    "POST /audit/outcome-labels": "label",
    "POST /audit/repro-labels": "label",
    "POST /audit/recurrence-labels": "label",
    "POST /audit/trust/harm-labels": "label",
    "POST /audit/packs/{pack_id}/decision": "decision",
    "DELETE /audit/packs/{pack_id}/decision": "decision",
    "POST /audit/introduced-labels": "label",
    "POST /audit/agents/tokens": "admin",
    "POST /audit/autonomy/merge": "merge",
    "POST /audit/landing/run": "merge",
    "POST /audit/landing/submit": "merge",
    "POST /audit/landing/hold": "decision",
    "POST /audit/autonomy/grants": "admin",
    "POST /audit/autonomy/grants/{grant_id}/revoke": "admin",
    "POST /audit/autonomy/tag": "tag",
    "POST /audit/prs/opened": "pr_open",
    "POST /audit/prs/reviewed": "pr_review",
    "POST /audit/prs/audit/answers": "pr_review",
    "POST /audit/pr-body": "pr_open",
    "POST /audit/issue-body": "pr_open",
    "POST /audit/work/unblock/{repo}/{pr}/claim": "unblock",
    "POST /audit/work/unblock/{repo}/{pr}/release": "unblock",
    "POST /audit/cleanup/{bot}/run": "unblock",
    "POST /audit/autonomy/tag-grants": "admin",
    "POST /audit/autonomy/tag-grants/{grant_id}/revoke": "admin",
    "POST /audit/agents/tokens/revoke": "admin",
    "POST /audit/agents/tokens/{sha_prefix}/rotate": "admin",
    "POST /audit/usage/credit": "admin",
    "POST /audit/prs/refresh": "merge_refresh",
    "POST /audit/pack-savings/refresh": "admin",
    "POST /audit/packs/gc": "admin",
    "POST /audit/trust/refresh": "admin",
    "POST /audit/trust/comparisons/refresh": "admin",
    "POST /audit/cost/refresh": "admin",
    "POST /audit/validate/circuits/clear": "admin",
    "POST /audit/merge": "merge_refresh",
    "POST /audit/hooks/github": "merge_refresh",
    "POST /audit/git/diff": "git",
    "POST /audit/git/branch": "git",
    "POST /audit/git/commit": "git",
    "POST /audit/git/push": "git",
    "POST /audit/ingest": "admin",
    "POST /audit/actions/refresh": "admin",
}
STATUS_TYPES: dict[str, ActionType] = {
    "claimed": "claim", "in_progress": "claim", "open": "release", "resolved": "resolve",
    "unverified": "unverified", "wontfix": "wontfix", "obsolete": "obsolete",
}
# Every spend-ledger lane and the action its calls are. A lane missing here fails
# test_action_record::test_every_ledger_lane_has_an_action_type.
LANE_TYPES: dict[str, ActionType] = {
    "audit": "scan", "audit_batch": "scan", "pr_audit": "scan", "wiki": "wiki", "ask": "ask", "classes": "judge", "recurrence": "judge",
    "prose_rules": "judge", "eval": "eval", "fixer_eval": "eval", "taste": "eval", "hunter_loop": "hunt", "hunter_weekly": "hunt",
    "conductor": "conductor", "pack_loop": "session", "pr_scanner": "session",
    "issues_audit": "judge", "harm_council": "judge",
}
SESSION_LANES = ("pack_loop", "pr_scanner")  # lanes whose rows are a pack-loop session's (the PR scanner runs them too)
SEVERITY_TIERS: dict[str, Tier] = {sev: t for t, sevs in risk.SEVERITIES.items() for sev in sevs}
SYSTEM = "system"  # the agent of a ledger row no agent spent: the server's own jobs
SHARED = "token"  # the shared AI_AUDIT_API_TOKEN (people, the CLI; the host's jobs until AI_AUDIT_JOB_TOKEN is set)
GROUP_KEYS = ("agent", "model", "tier", "security", "action_type", "repo", "finding_class", "billing", "source",
              "outcome", "error_class", "origin")
MAX_LIMIT = 5000
SESSION_SLACK = timedelta(minutes=2)  # a session's last request and its ledger row land just after it ends
ACTION_LOG_TAIL_BYTES = 128 << 20


@dataclass(frozen=True)
class ActionRecord:
    at: str
    id: str
    agent: str
    model: str | None
    tier: str | None
    security: bool | None
    action_type: str
    repo: str | None
    pack_id: str | None
    finding_class: str | None
    path: str | None
    outcome: str | None
    success: bool | None
    error_class: str | None
    tokens_in: int | None
    tokens_out: int | None
    usd: float | None
    cost_basis: str | None
    billing: str
    duration_ms: int | None
    request_id: str | None
    session_id: str | None
    origin: str | None
    source: str

    def __post_init__(self) -> None:
        """The closed sets hold, and money is never there without what backs it."""
        if self.action_type not in ACTION_TYPES:
            raise ValueError(f"unknown action type {self.action_type!r}")
        if self.billing not in BILLINGS:
            raise ValueError(f"unknown billing {self.billing!r}")
        if self.source not in SOURCES:
            raise ValueError(f"unknown source {self.source!r}")
        if self.tier is not None and self.tier not in TIERS:
            raise ValueError(f"unknown tier {self.tier!r}")
        if (self.usd is None) != (self.cost_basis is None) or (self.cost_basis is not None and self.cost_basis not in COST_BASES):
            raise ValueError(f"usd {self.usd!r} with cost basis {self.cost_basis!r}")
        if self.usd is not None and self.billing != "api":
            raise ValueError(f"usd on a {self.billing} record: only API billing is money")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def risk_tier(severity: str | None) -> Tier | None:
    """LOW, MEDIUM or HIGH from a pack's severity, as ``pack_loop.route`` routes it (CRITICAL and HIGH to Opus,
    MEDIUM to Sonnet, LOW and INFO to the Haiku/Sonnet trial); None for an unknown severity."""
    return SEVERITY_TIERS.get(str(severity or "").upper())


def model_of_agent(agent: str) -> str | None:
    """The model an agent id names (``claude-code:claude-opus-5.5`` → ``claude-opus-5-5``, the inverse of
    ``pack_loop.agent_for``), or None for a caller that isn't an agent. Only a Claude id's version was dotted: an
    outside model's keeps its own (``fix-loop:grok-4.7`` → ``grok-4.7``, the name the ledger prices)."""
    _, sep, model = agent.partition(":")
    if not sep or not model:
        return None
    return re.sub(r"-(\d+)\.(\d+)$", r"-\1-\2", model) if model.startswith("claude") else model


# ── loading ──────────────────────────────────────────────────────────────────

def _ts(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (ValueError, OverflowError, OSError):
            return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="seconds")


def load_index(output_dir: Path) -> dict[str, dict[str, Any]]:
    """``{pack id: index entry}`` from the pack index ({} when it can't be read)."""
    from auditor.work import _index_entries

    return {str(e["id"]): e for e in _index_entries(output_dir) if isinstance(e, dict) and e.get("id")}


def load_ci_runs(output_dir: Path) -> list[dict[str, Any]]:
    """Every CI fix session line (``pack_loop/ci-<date>.jsonl``)."""
    out: list[dict[str, Any]] = []
    for path in sorted((output_dir / "pack_loop").glob("ci-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl")):
        try:
            lines = read_text_lenient(path).splitlines()
        except OSError as exc:
            logger.info("action record: skip unreadable CI log %s: %s", path.name, exc)
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                # RecursionError: json.loads on a pathologically nested line (thousands of brackets), which is
                # not a ValueError: skipping only that line keeps one bad row from losing every CI log.
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def load_ledger(since: datetime, until: datetime, path: str | Path | None = None,
                profile: str | None = None) -> list[dict[str, Any]] | None:
    """The spend rows of one profile ('' = the default's; None = this process's) with ``since <= ts < until``,
    read-only. None when the ledger can't be read, so unreadable spend is never read as none."""
    from auditor.spend_ledger import DEFAULT_PATH

    db = Path(path or os.getenv("AI_AUDIT_SPEND_DB") or DEFAULT_PATH)
    if not db.is_file():
        return None
    if profile is None:
        from auditor.profile import name

        profile = name()
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        logger.warning("action record: spend ledger %s unreadable: %s", db, exc)
        return None
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(spend)")}
        if not cols:
            return None
        # A ledger without its time or its cost cannot be summed honestly: a NULL cost_usd reads as zero spend in
        # every total, so that is unreadable, not an empty or zero-cost ledger.
        if not {"ts", "cost_usd"} <= cols:
            logger.warning("action record: spend ledger %s has no %s column", db,
                           " or ".join(c for c in ("ts", "cost_usd") if c not in cols))
            return None
        want = ["rowid", "ts", "lane", "model", "input_tokens", "output_tokens", "cache_write", "cache_read",
                "cost_usd", "note", "request_key", "agent"]
        sel = ", ".join(c if c in cols or c == "rowid" else f"NULL AS {c}" for c in want)
        q = f"SELECT {sel} FROM spend WHERE ts >= ? AND ts < ?"
        args: list[Any] = [since.timestamp(), until.timestamp()]
        if "profile" in cols:
            q += " AND profile = ?"
            args.append(profile)
        elif profile:
            return []
        return [dict(zip(want, r, strict=True)) for r in conn.execute(q + " ORDER BY ts", args)]
    except sqlite3.Error as exc:
        logger.warning("action record: spend ledger %s unreadable: %s", db, exc)
        return None
    finally:
        conn.close()


# ── the join ─────────────────────────────────────────────────────────────────

@dataclass
class _Session:
    """A pack-loop or CI fix session while the join runs: its window and what the ledger charged it."""
    row: dict[str, Any]
    kind: ActionType  # session | ci_fix
    sid: str
    pack_id: str
    agent: str
    model: str
    billing: str
    start: datetime | None
    end: datetime | None
    token_sha: str
    ledger_usd: float = 0.0
    ledger_rows: int = 0
    ledger_cap: bool = False
    ledger_in: int = 0
    ledger_out: int = 0

    def holds(self, at: datetime | None) -> bool:
        return at is not None and self.start is not None and self.end is not None and \
            self.start <= at <= self.end + SESSION_SLACK


def _pack_facts(pid: str | None, index: dict[str, dict[str, Any]], security: dict[str, bool]) -> dict[str, Any]:
    from auditor.work import _rel

    e = index.get(pid or "") or {}
    repo = str(e.get("repo") or "") or None
    path = str(e.get("file_path") or "")
    return {"repo": repo, "pack_id": pid or None, "tier": risk_tier(e.get("severity")) if e else None,
            "security": security.get(pid or "") if e else None,
            "finding_class": str(e.get("finding_class") or "") or None,
            "path": (_rel(repo, path) if repo else path) or None}


def _security_flags(index: dict[str, dict[str, Any]], ids: Iterable[str]) -> dict[str, bool]:
    """Whether each pack counts as security, by ``pack_loop.security_reason`` (autonomy's config read once)."""
    from auditor import autonomy
    from auditor.pack_loop import Pick, security_reason

    try:
        cfg: autonomy.Config | None = autonomy.load_config()
    except (OSError, ValueError) as exc:
        logger.info("action record: autonomy config unreadable, security flags by class and title only: %s", exc)
        cfg = None
    out = {}
    for pid in set(ids):
        e = index.get(pid)
        if not e:
            continue
        pick = Pick(id=pid, repo=str(e.get("repo") or ""), severity=str(e.get("severity") or ""), score=0.0,
                    status="", checkout="", title=str(e.get("title") or ""),
                    finding_class=str(e.get("finding_class") or ""), file_path=str(e.get("file_path") or ""))
        out[pid] = bool(security_reason(pick, cfg=cfg))
    return out


def _session_error(row: dict[str, Any]) -> str | None:
    """The run log's own words for why a session didn't finish, or None."""
    if row.get("limited"):
        return "usage_limit"
    sub = str(row.get("subtype") or "")
    if sub.startswith("error"):
        return sub
    err = str(row.get("error") or "")
    if not err:
        return "error" if row.get("is_error") else None
    for needle, cls in (("timed out", "timeout"), ("no agent token", "no_agent_token"),
                        ("hand-off skipped", "handoff_skipped"), ("budget", "budget")):
        if needle in err:
            return cls
    return "error"


def _result_word(line: str) -> str:
    m = re.match(r"RESULT:\s*([a-z_]+)", line or "")
    return m.group(1) if m else ""


def _tokens(row: dict[str, Any]) -> tuple[int | None, int | None]:
    t = row.get("tokens") if isinstance(row.get("tokens"), dict) else None
    if not t:
        return None, None
    return (int(t.get("in") or 0) + int(t.get("cache_read") or 0) + int(t.get("cache_write") or 0),
            int(t.get("out") or 0))


def _ledger_key_sid(key: str | None) -> str:
    """The session id in a pack-loop row's idempotency key (``pack_loop:<sid>[:<model>]``, or ``pr_scanner:``), or ""."""
    parts = str(key or "").split(":")
    return parts[1] if len(parts) >= 2 and parts[0] in SESSION_LANES else ""


def _note_pack(note: str) -> tuple[ActionType, str]:
    """(session | ci_fix, pack id) from a pack-loop row's note (``pack:<id>``, ``ci-fix:<id>``)."""
    head = str(note or "").split(" ", 1)[0]
    kind, _, pid = head.partition(":")
    return ("ci_fix" if kind == "ci-fix" else "session"), pid


_ORDER = ("resolved", "unverified", "passed", "in_progress", "skipped", "failed", "not_applied")


def _validate_outcome(attempts: list[dict[str, Any]], detail: dict[str, Any]) -> tuple[str | None, str | None]:
    """(outcome, error class) of one validate_patch run: from the attempts it wrote on its packs (the furthest
    any pack got), else the outcome #544 noted on its line."""
    from auditor import outcome_causes

    outs = [str(a.get("outcome") or "") for a in attempts]
    best = next((o for o in _ORDER if o in outs), None)
    if best is None:
        noted = str(detail.get("outcome") or "") or None
        return noted, noted if noted in ("failed", "not_applied", "tripwire") else None
    if best == "unverified":
        a = next(a for a in attempts if a.get("outcome") == "unverified")
        cause, _ = outcome_causes.classify("unverified", {"reason": a.get("reason"), "waiver": a.get("waiver"),
                                                          "kind": a.get("evidence")})
        return best, cause
    return best, best if best in ("failed", "not_applied") else None


def build(*, actions: Iterable[dict[str, Any]], packs: Iterable[dict[str, Any]], loop_runs: Iterable[dict[str, Any]],
          ci_runs: Iterable[dict[str, Any]], ledger: Iterable[dict[str, Any]] | None,
          index: dict[str, dict[str, Any]], since: datetime, until: datetime,
          security: dict[str, bool] | None = None) -> tuple[list[ActionRecord], dict[str, int]]:
    """The records with ``since <= at < until``, oldest first, from already-loaded sources, and the count of lines
    that couldn't be typed (``{"route POST /x": n}``): shown, never dropped silently."""
    from auditor import agent_usage
    from auditor.pack_loop import UNRECORDED_MODEL, agent_for

    def inside(at: datetime | None) -> bool:
        return at is not None and since <= at < until

    unmapped: dict[str, int] = defaultdict(int)
    # request id → the status it wrote and the attempts it left, per pack
    wrote: dict[str, tuple[str, str]] = {}
    attempts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for p in packs:
        pid = str(p.get("id") or "")
        for h in p.get("history") or []:
            if rid := str(h.get("request") or ""):
                wrote[rid] = (pid, str(h.get("status") or ""))
        for a in p.get("attempts") or []:
            if rid := str(a.get("request") or ""):
                attempts[rid].append({**a, "pack": pid})

    # sessions: the pack loop's run log and the CI log
    sessions: list[_Session] = []
    for row, kind in [*((r, "session") for r in loop_runs if not r.get("preflight")),
                      *((r, "ci_fix") for r in ci_runs
                        # a session its provider or the agent box turned away before it cost anything did nothing to
                        # the PR, and is retried for as long as it is refused (pack_loop.CiResult.untried): not an action
                        if not ((r.get("refused") or r.get("limited") or r.get("box_refused")) and not r.get("cost_usd")))]:
        # a pick the pre-flight skipped ran no session and spent nothing (pack_preflight): not an action
        pick: dict[str, Any] = row["pick"] if isinstance(row.get("pick"), dict) else {}
        # a line from before the tiers names no model: the one that ran it, never the loop's model of today
        model = str(row.get("model") or "") or (UNRECORDED_MODEL if kind == "session" else "")
        start = _ts(row.get("started_at"))
        dur = float(row.get("duration_s") or 0)
        end = _ts(row.get("ended_at")) or (start + timedelta(seconds=dur) if start else None)
        sessions.append(_Session(row=row, kind=kind, sid=str(row.get("session_id") or ""),  # type: ignore[arg-type]
                                 pack_id=str(pick.get("id") or row.get("pack_id") or ""),
                                 agent=str(row.get("agent") or "") or (agent_for(model) if model else ""), model=model,
                                 billing=str(row.get("billing") or "api"), start=start, end=end,
                                 token_sha=str(row.get("token_sha") or "")))
    by_sid = {s.sid: s for s in sessions if s.sid}

    # the ledger: pack-loop rows onto their session, every other row an action of its own
    out: list[ActionRecord] = []
    for led in ledger or []:
        at = _ts(led.get("ts"))
        lane = str(led.get("lane") or "")
        usd = float(led.get("cost_usd") or 0.0)
        lin = int(led.get("input_tokens") or 0) + int(led.get("cache_write") or 0) + int(led.get("cache_read") or 0)
        lout = int(led.get("output_tokens") or 0)
        cap = "cost unknown" in str(led.get("note") or "")
        if lane in SESSION_LANES:
            kind, pid = _note_pack(str(led.get("note") or ""))
            s = by_sid.get(_ledger_key_sid(led.get("request_key")))
            if s is None:
                s = next((x for x in sessions if x.kind == kind and x.pack_id == pid and x.holds(at)), None)
            if s is not None:
                s.ledger_usd += usd
                s.ledger_rows += 1
                s.ledger_cap = s.ledger_cap or cap
                s.ledger_in += lin
                s.ledger_out += lout
                continue
        # only in-window rows are typed or counted: the ledger is loaded from a day earlier so a session's
        # spend can join it, and an unmapped lane in that extra history must not inflate "couldn't be typed"
        if not inside(at) or at is None:
            continue
        atype = LANE_TYPES.get(lane)
        if atype is None:
            unmapped[f"lane {lane}"] += 1
            continue
        pid = _note_pack(str(led.get("note") or ""))[1] if lane in SESSION_LANES else ""
        model = str(led.get("model") or "")
        out.append(ActionRecord(
            at=_iso(at), id=f"ledger:{led.get('rowid')}", agent=str(led.get("agent") or "") or SYSTEM,
            model=None if model == "manual" else model or None,
            action_type=atype, **_pack_facts(pid or None, index, security or {}),
            outcome=None, success=None, error_class=None, tokens_in=lin, tokens_out=lout, usd=round(usd, 6),
            cost_basis="cap" if cap else "ledger", billing="api", duration_ms=None, request_id=None,
            session_id=_ledger_key_sid(led.get("request_key")) or None, origin=None, source="ledger"))

    for s in sessions:
        if not inside(s.start) or s.start is None:
            continue
        row = s.row
        tin, tout = _tokens(row)
        cost: float | None = None
        basis: str | None = None
        if s.billing == "api":
            if s.ledger_rows:
                cost, basis = round(s.ledger_usd, 6), "cap" if s.ledger_cap else "ledger"
                tin, tout = (tin, tout) if tin is not None else (s.ledger_in or None, s.ledger_out or None)
            elif row.get("cost_usd"):
                cost, basis = round(float(row["cost_usd"]), 6), "run_log"
        word = _result_word(str(row.get("result_line") or ""))
        err = _session_error(row)
        if s.kind == "session":
            outcome = str(row.get("status_after") or "") or None
            success: bool | None = bool(row.get("status_after") == "resolved" or row.get("pr_url"))
        else:
            outcome = word or (str(row.get("action") or "") or None)
            success = not err and word in ("pushed", "rerun", "reviewed")
            err = err or (word if word == "cant_fix" else None)
        facts = _pack_facts(s.pack_id or None, index, security or {})
        if facts["repo"] is None and s.kind == "ci_fix":  # a registered PR has no pack to name its repo
            facts["repo"] = str(row.get("repo") or "") or None
        out.append(ActionRecord(
            at=_iso(s.start), id=f"{s.kind}:{s.sid or _iso(s.start)}", agent=s.agent or SYSTEM, model=s.model or None,
            action_type=s.kind, **facts, outcome=outcome,
            success=success, error_class=err, tokens_in=tin, tokens_out=tout, usd=cost, cost_basis=basis,
            billing=s.billing if s.billing in BILLINGS else "unknown",
            duration_ms=round(float(row.get("duration_s") or 0) * 1000) or None, request_id=None,
            session_id=s.sid or None, origin="pack-loop", source="pack_loop" if s.kind == "session" else "ci_log"))

    def session_of(caller_agent: str, token_sha: str, at: datetime | None, pids: list[str]) -> _Session | None:
        """The pack-loop session that made a request: same agent, inside its window, and the session's token
        (or, on a run log line from before the token's prefix was kept, the session's pack). Sessions of one agent
        that overlap (``pack_loop.night_sessions``) share its token: then the one whose pack the request names."""
        first: _Session | None = None
        for s in sessions:
            if s.agent != caller_agent or not s.holds(at):
                continue
            mine = s.pack_id in pids
            if (s.token_sha == token_sha) if s.token_sha and token_sha else mine:
                if mine:
                    return s
                first = first or s
        return first

    for r in actions:
        if r.get("method") == "CLI" or str(r.get("route") or "") in SKIP_ROUTES:
            continue
        at = _ts(r.get("at"))
        if not inside(at) or at is None:
            continue
        key = f"{r.get('method')} {r.get('route')}"
        if key not in ROUTE_TYPES:
            unmapped[f"route {key}"] += 1
            continue
        rid = str(r.get("id") or "")
        detail: dict[str, Any] = r["detail"] if isinstance(r.get("detail"), dict) else {}
        try:
            status = int(r.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        atype = ROUTE_TYPES[key]
        ids: dict[str, Any] = r["ids"] if isinstance(r.get("ids"), dict) else {}
        pid = str(ids.get("pack_id") or "")
        runs = attempts.get(rid, [])
        if atype is None:  # the status route: the status it wrote, else the one it asked for (#544)
            asked = wrote.get(rid, ("", ""))[1] or str(detail.get("to") or "")
            atype = STATUS_TYPES.get(asked, "status")
        pids = [pid] if pid else []
        pids += [str(a["pack"]) for a in runs if a["pack"] not in pids]
        pids += [str(x) for x in detail.get("packs") or [] if str(x) not in pids]
        caller = str(r.get("caller") or "none")
        agent = caller.removeprefix("agent:") if caller.startswith("agent:") else caller
        s = session_of(agent, str(r.get("token_sha") or ""), at, pids) if caller.startswith("agent:") else None
        if atype == "validate" and 0 < status < 400:
            outcome, err = _validate_outcome(runs, detail)
            success = None if outcome is None else outcome in agent_usage.PASSED_OUTCOMES
        else:
            outcome = "refused" if 400 <= status < 500 else "error" if status >= 500 else "done"
            success = status < 400
            err = f"http_{status}" if status >= 400 else None
        facts = _pack_facts(pids[0] if pids else None, index, security or {})
        if facts["repo"] is None and isinstance(detail.get("repo"), str):
            facts["repo"] = detail["repo"]
        if facts["repo"] is None and ids.get("repo"):
            facts["repo"] = str(ids["repo"])
        out.append(ActionRecord(
            at=_iso(at), id=f"request:{rid}", agent=agent,
            model=(s.model if s else model_of_agent(agent) if caller.startswith("agent:") else None),
            action_type=atype, **facts, outcome=outcome, success=success, error_class=err, tokens_in=None,
            tokens_out=None, usd=None, cost_basis=None,
            billing=(s.billing if s and s.billing in BILLINGS else "unknown"),
            duration_ms=int(r.get("ms") or 0), request_id=rid or None,
            session_id=(s.sid or None) if s else (str(r.get("session") or "") or None),
            origin=str(r.get("origin") or "") or None, source="action_log"))
    out.sort(key=lambda x: (x.at, x.id))
    return out, dict(unmapped)


def records(output_dir: str | Path | None = None, *, since: datetime | None = None, until: datetime | None = None,
            ledger_path: str | Path | None = None) -> tuple[list[ActionRecord], dict[str, Any]]:
    """The records of ``[since, until)`` (default: the last 7 days) from the real sources under *output_dir*, and
    what was read: ``{"since", "until", "ledger_readable", "unmapped"}``."""
    from auditor import action_log, agent_usage

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    until = until or datetime.now(UTC)
    since = since or until - timedelta(days=7)
    index = load_index(out)
    packs = agent_usage.load_pack_records(out, since)
    loop = agent_usage.load_loop_runs(out)
    ci = load_ci_runs(out)
    # a session that started before the window may have spent in it: read the ledger from a day earlier
    led = load_ledger(since - timedelta(days=1), until, ledger_path)
    ids = {str(p.get("id")) for p in packs} | {str((r.get("pick") or {}).get("id") or "") for r in loop} | \
        {str(r.get("pack_id") or "") for r in ci}
    recs, unmapped = build(actions=action_log.read(out, tail_bytes=ACTION_LOG_TAIL_BYTES), packs=packs,
                           loop_runs=loop, ci_runs=ci, ledger=led, index=index, since=since, until=until,
                           security=_security_flags(index, ids))
    return recs, {"since": _iso(since), "until": _iso(until), "ledger_readable": led is not None,
                  "unmapped": unmapped}


# ── filtering and grouping ───────────────────────────────────────────────────

FILTER_KEYS = ("agent", "model", "tier", "action_type", "repo")


def matching(recs: Iterable[ActionRecord], **filters: str | None) -> Iterator[ActionRecord]:
    """The records whose field equals each filter given (None or "" = any)."""
    bad = set(filters) - set(FILTER_KEYS)
    if bad:
        raise ValueError(f"unknown filter {sorted(bad)}; one of {', '.join(FILTER_KEYS)}")
    want = {k: v for k, v in filters.items() if v}
    if (t := want.get("action_type")) and t not in ACTION_TYPES:
        raise ValueError(f"unknown action type {t!r}; one of {', '.join(ACTION_TYPES)}")
    if (t := want.get("tier")) and t not in TIERS:
        raise ValueError(f"unknown tier {t!r}; one of {', '.join(TIERS)}")
    for r in recs:
        if all(getattr(r, k) == v for k, v in want.items()):
            yield r


def summarise(recs: Iterable[ActionRecord], group_by: Iterable[str]) -> list[dict[str, Any]]:
    """One row per group: count, success share (of those with a known result), cost and tokens. ``usd`` sums only
    backed figures; ``priced`` says how many records had one, so a total over few priced records reads as such."""
    keys = list(group_by)
    if bad := [k for k in keys if k not in GROUP_KEYS]:
        raise ValueError(f"can't group by {bad}; one of {', '.join(GROUP_KEYS)}")
    groups: dict[tuple[Any, ...], list[ActionRecord]] = defaultdict(list)
    for r in recs:
        groups[tuple(getattr(r, k) for k in keys)].append(r)
    rows = []
    for g, rs in groups.items():
        known = [r.success for r in rs if r.success is not None]
        priced = [r.usd for r in rs if r.usd is not None]
        tin = [r.tokens_in for r in rs if r.tokens_in is not None]
        tout = [r.tokens_out for r in rs if r.tokens_out is not None]
        rows.append({**dict(zip(keys, g, strict=True)), "count": len(rs), "with_result": len(known),
                     "succeeded": sum(known), "success_share": round(sum(known) / len(known), 4) if known else None,
                     "priced": len(priced), "usd": round(sum(priced), 4) if priced else None,
                     "mean_usd": round(sum(priced) / len(priced), 4) if priced else None,
                     "with_tokens": len(tin), "tokens_in": sum(tin) if tin else None,
                     "tokens_out": sum(tout) if tout else None})
    rows.sort(key=lambda x: (-(x["usd"] or 0), -x["count"]))
    return rows


def coverage(recs: list[ActionRecord]) -> dict[str, Any]:
    """The share of records with a model, a tier and a backed cost: what the join can and can't say."""
    n = len(recs)

    def share(pred: Any) -> float | None:
        return round(sum(1 for r in recs if pred(r)) / n, 4) if n else None

    return {"records": n, "with_model": share(lambda r: r.model), "with_tier": share(lambda r: r.tier),
            "with_usd": share(lambda r: r.usd is not None), "with_session": share(lambda r: r.session_id),
            "by_billing": {b: sum(1 for r in recs if r.billing == b) for b in BILLINGS}}


def _parse_when(value: str | None, *, end: bool = False) -> datetime | None:
    """An ISO date or time (UTC when it has no offset); a bare date as *until* means the end of that day."""
    if not value:
        return None
    at = _ts(value)
    if at is None:
        raise ValueError(f"not an ISO date or time: {value!r}")
    if end and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        at += timedelta(days=1)
    return at


def query(output_dir: str | Path | None = None, *, since: str | None = None, until: str | None = None,
          group_by: str | None = None, limit: int = 500, offset: int = 0, ledger_path: str | Path | None = None,
          **filters: str | None) -> dict[str, Any]:
    """What the API and the CLI return: the records newest first (paged, at most :data:`MAX_LIMIT`), or with
    *group_by* (comma-separated :data:`GROUP_KEYS`) one summary row per group. Raises ValueError on a bad
    argument."""
    keys = [k.strip() for k in (group_by or "").split(",") if k.strip()]
    if keys:
        summarise([], keys)  # validate before reading anything
    list(matching([], **filters))
    recs, meta = records(output_dir, since=_parse_when(since), until=_parse_when(until, end=True),
                         ledger_path=ledger_path)
    picked = list(matching(recs, **filters))
    base = {**meta, "filters": {k: v for k, v in filters.items() if v}, "coverage": coverage(picked)}
    if keys:
        return {**base, "group_by": keys, "groups": summarise(picked, keys)}
    limit = max(1, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset))
    newest = picked[::-1]
    return {**base, "total": len(newest), "offset": offset, "limit": limit,
            "records": [r.to_dict() for r in newest[offset:offset + limit]]}


def render(rep: dict[str, Any]) -> str:
    """Plain text for ``ai-audit actions``."""
    cov = rep["coverage"]
    lines = [(f"Actions {rep['since'][:16]} to {rep['until'][:16]} UTC · {cov['records']} records · "
              f"model {_pct(cov['with_model'])}, tier {_pct(cov['with_tier'])}, priced {_pct(cov['with_usd'])}")]
    if not rep.get("ledger_readable"):
        lines.append("spend ledger unreadable: no record is priced from it")
    if rep.get("unmapped"):
        lines.append("not typed (add to action_record): " + ", ".join(f"{k} ×{v}" for k, v in rep["unmapped"].items()))
    if "groups" in rep:
        head = [*rep["group_by"], "count", "ok%", "priced", "usd", "mean", "tok in", "tok out"]
        body = [[*(str(g[k]) for k in rep["group_by"]), str(g["count"]), _pct(g["success_share"]), str(g["priced"]),
                 _usd(g["usd"]), _usd(g["mean_usd"]), _num(g["tokens_in"]), _num(g["tokens_out"])]
                for g in rep["groups"]]
    else:
        head = ["at", "agent", "model", "tier", "type", "repo", "pack", "outcome", "usd", "billing"]
        body = [[r["at"][5:16], r["agent"], r["model"] or "-", r["tier"] or "-", r["action_type"], r["repo"] or "-",
                 r["pack_id"] or "-", r["outcome"] or "-", _usd(r["usd"]), r["billing"]] for r in rep["records"]]
        lines.append(f"showing {len(body)} of {rep['total']} from {rep['offset']}")
    widths = [max(len(x) for x in col) for col in zip(head, *body, strict=True)]
    lines += ["  ".join(x.ljust(n) for x, n in zip(row, widths, strict=True)) for row in (head, *body)]
    return "\n".join(lines)


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:.0f}%"


def _usd(v: float | None) -> str:
    return "-" if v is None else f"${v:,.2f}"


def _num(v: int | None) -> str:
    return "-" if v is None else f"{v:,}"
