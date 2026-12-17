"""Usage per agent (#501): what each agent identity did and spent, this budget month and over the last 7 days.

One row per caller. An agent is a per-agent work token's agent (#491, ``auditor/agent_tokens.py``): every agent
in the token store gets a row even when idle, and any other agent the records name gets one too. Calls made with
the shared ``AI_AUDIT_API_TOKEN`` (people and the CLI) are the ``token`` row, never folded into an agent's;
``local`` is a pack change with no API request behind it (the CLI, a nightly job). Other auth modes (``jwt``,
``auth_code``, ``open``, ``none``) get their own rows when they appear, and ``unknown`` holds what can't be tied to
a caller (a request older than the action log's tail).

=================  ===========================================================================================
Column             Source, and how it is attributed
=================  ===========================================================================================
api_calls          ``reports/api_actions.jsonl`` (``auditor/action_log.py``): write requests (the log has no
api_refused        reads), by the caller the server resolved from the token. ``/mcp`` is left out: the MCP
                   server forwards each tool call to the API, where it is logged again under its own token.
                   ``api_refused`` is the 4xx among them.
claims             Pack ``status_history`` entries (``reports/agent_packs/*.yaml``) moving to ``claimed``. An
resolved           entry's ``agent`` is the token's, stamped by the server; an entry without one is tied to its
unverified         caller through its ``request`` id in the action log. One count per pack, status and caller
wontfix            in a window.
validate_runs      Action-log ``POST /audit/validate_patch`` requests that were served (status < 400).
validate_passed    Each pack's kept ``validate_patch`` attempts, one run per request id: passed when the patch
validate_failed    applied and the suite passed, failed when it didn't apply or the suite failed. A run is tied
                   to its caller through the action log, never through the attempt's own ``agent``, which a
                   shared-token request may have named itself. Runs that named no pack have no attempt, and a
                   pack keeps only its last 10, so these two can sum to less than ``validate_runs``.
prs_opened         A pack-loop PR, under the agent the loop ran, and from ``reports/prs_opened.jsonl`` a PR an agent
                   registered with its own token, under that agent. A PR in both counts once, under the loop's
                   agent: the run log is the server's record, a registration only a token's claim. A later
                   registration is an attempt and is not counted.
prs_merged         The trust metrics' PR cache (``reports/trust_prs.json``), by merge date. **Attributed by the
                   PRs' own ``Agent:`` trailers (or known Co-Authored-By lines)**, which the agent writes: display
                   only, never a basis for trust or spend. A PR no trailer names counts under ``unattributed``.
prs_merged_        The same PRs credited the way the trust metrics' scopes credit them (#546): to the agent whose
verified           own token ran validate_patch on the PR's exact diff (``trust_metrics.attribute``, as of the last
                   trust refresh, ``reports/trust_pr_attribution.json``). A PR the server can't tie to one agent
                   counts under no one.
spend_usd          The spend ledger's ``agent`` column (``auditor/spend_ledger.py``), which only the pack loop
                   sets, from the session it ran (``pack_loop.record_spend``). ``None`` ("not recorded") for an
                   agent the ledger has never charged: an interactive session's spend is billed to its own
                   account and isn't recorded here. Pack-loop rows from before the column are reported apart as
                   ``unattributed_pack_loop_usd``; plan-billed sessions are no money and aren't in the ledger.
=================  ===========================================================================================

**By machine** (#512): each agent row has ``by_label`` sub-rows, one per token label (the machine a token is for,
``agent_tokens.label_of``), from the action log's ``token_sha`` on each request: API calls, refusals, validate runs
and pack outcomes, which are tied to a request. PRs and spend aren't (``None``). A token without a label is
``no label``; a request logged before ``token_sha`` was recorded is ``not recorded``. Trust and autonomy stay keyed
by the agent id: the split is display only.

Windows are half-open, ``[since, until)``: the budget month starts at 00:00 UTC on ``spend.reset_day``
(``spend_ledger.budget_month_start``), and the 7-day window is the 7 × 24 hours before now.

Read-only. Nothing here changes a pack, and nothing that resolves, closes or promotes packs reads this report.
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import yamlio
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

SHARED = "token"  # the caller the action log writes for the shared AI_AUDIT_API_TOKEN
LOCAL = "local"  # a pack change made with no API request (the CLI, a nightly job)
UNKNOWN = "unknown"  # a request id the action log's tail no longer holds
UNATTRIBUTED = "unattributed"  # a merged PR no trailer names
VALIDATE_ROUTE = "/audit/validate_patch"
SKIP_ROUTES = frozenset({"/mcp"})  # the transport: each tool call it forwards is logged again with its own caller
COUNTED_STATUSES = ("claimed", "resolved", "unverified", "wontfix")
PASSED_OUTCOMES = frozenset({"passed", "resolved", "unverified", "in_progress"})
FAILED_OUTCOMES = frozenset({"failed", "not_applied"})
ACTION_LOG_TAIL_BYTES = 128 << 20  # a month of write requests is a few MiB; read well past that
NO_LABEL = "no label"  # a token with no label
NOT_RECORDED = "not recorded"  # a request logged before the action log recorded the token's sha256 prefix
LABEL_COLUMNS = ("api_calls", "api_refused", "claims", "validate_runs", "validate_passed", "validate_failed",
                 "resolved", "unverified", "wontfix")  # what a request ties to a machine; PRs and spend aren't
COLUMNS = ("api_calls", "api_refused", "claims", "validate_runs", "validate_passed", "validate_failed",
           "resolved", "unverified", "wontfix", "prs_opened", "prs_merged", "prs_merged_verified", "spend_usd")
SOURCES = {
    "api_calls": "API action log (write requests, by the caller the server resolved from the token; /mcp left out)",
    "claims": "pack status_history, by the token's agent stamped on each entry, else its request in the action log",
    "resolved / unverified / wontfix": "pack status_history, attributed like claims",
    "validate_runs": "API action log, POST /audit/validate_patch served",
    "validate_passed / validate_failed": "packs' kept validate_patch attempts, one run per request, attributed "
                                         "through the action log (never the attempt's own agent field)",
    "prs_opened": "pack-loop run logs, under the agent the loop ran, plus prs_opened.jsonl: a PR an agent "
                  "registered with its own token; a PR in both counts once, under the loop's agent",
    "prs_merged": "trust_prs.json by merge date, attributed by the PRs' own Agent: trailers: display only",
    "prs_merged_verified": "the same PRs, credited to the agent whose token validated the merged diff (the trust "
                           "metrics' attribution, as of the last trust refresh)",
    "spend_usd": "spend ledger rows naming an agent: set only by the pack loop, from the session it ran",
}
CAVEATS = (
    "API calls count write requests only: the action log keeps no reads.",
    ("validate_passed + validate_failed can be less than validate_runs: a run that named no pack leaves no attempt, "
     "and a pack keeps its last 10."),
    ("prs_opened counts a pack-loop PR (the loop's agent) and a registration (the token's agent) of a PR the loop "
     "didn't open. A PR in both counts once. A later registration of the same PR is logged and not counted."),
    "prs_merged trusts the PRs' Agent: trailers, which the agent writes itself.",
    ("spend_usd is pack-loop spend only; an interactive agent's own spend isn't in the ledger (\"not recorded\")."),
)

# ── time ─────────────────────────────────────────────────────────────────────

def _ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)  # rows are written in UTC


def windows(now: datetime | None = None, *, month_start: date | None = None) -> dict[str, tuple[datetime, datetime]]:
    """``{"month": (since, until), "7d": (since, until)}``, half-open."""
    from auditor.spend_ledger import budget_month_start

    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    start = month_start or budget_month_start(now.astimezone(UTC).date())
    return {"month": (datetime(start.year, start.month, start.day, tzinfo=UTC), now),
            "7d": (now - timedelta(days=7), now)}


def _in(at: datetime | None, win: tuple[datetime, datetime]) -> bool:
    return at is not None and win[0] <= at < win[1]


_GH_PR = re.compile(r"github\.com/[^/\s]+/([^/\s]+)/pull/(\d+)\b")


def _github_pr(url: str) -> tuple[str, int] | None:
    """``(repo, number)`` from a GitHub pull URL, or None. The repo is the name, not ``owner/name``."""
    m = _GH_PR.search(url)
    return (m.group(1), int(m.group(2))) if m else None


# ── sources ──────────────────────────────────────────────────────────────────

def _caller_key(caller: str) -> str:
    """A row key from the action log's caller: ``agent:<id>`` for an agent's token, the auth mode otherwise."""
    return caller or "none"


def token_labels() -> dict[str, str]:
    """``{sha256 prefix: label}`` of every token in the store ("" for one without a label). {} when unreadable."""
    from auditor import agent_tokens

    try:
        return {str(r["sha256"]): str(r.get("label") or "") for r in agent_tokens.listing() if r.get("sha256")}
    except Exception as exc:  # noqa: BLE001 — the report without the machine split is still a report
        # the class only: a YAML error quotes the line it choked on, and the store is token material
        logger.info("agent usage: agent store unreadable: %s", type(exc).__name__)
        return {}


def known_agents() -> list[str]:
    """Every agent in the token store (metadata only, never a token). [] when the store can't be read."""
    from auditor import agent_tokens

    try:
        return sorted({str(r["agent"]) for r in agent_tokens.listing()
                       if r.get("agent") and not agent_tokens.is_job(str(r["agent"]))})  # the jobs: a caller row
    except Exception as exc:  # noqa: BLE001 — a report without the idle agents is still a report
        # the class only: a YAML error quotes the line it choked on, and the store is token material
        logger.info("agent usage: agent store unreadable: %s", type(exc).__name__)
        return []


def load_pack_records(output_dir: str | Path, since: datetime) -> list[dict[str, Any]]:
    """``{id, history, attempts}`` of every pack file written at or after *since*. A status change or attempt
    rewrites its pack, so a file last written before the window holds nothing in it: skipping it costs a stat."""
    out = []
    cutoff = since.timestamp()
    for path in sorted((Path(output_dir) / "agent_packs").glob("*.yaml")):
        try:
            if path.stat().st_mtime < cutoff:
                continue
            data = yamlio.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.info("agent usage: skip unreadable pack %s: %s", path.name, exc)
            continue
        if not isinstance(data, dict):
            continue
        hist = data.get("status_history")
        ver = data.get("verification") if isinstance(data.get("verification"), dict) else {}
        att = ver.get("attempts")
        out.append({"id": str(data.get("work_item_id") or path.stem),
                    "history": [h for h in hist if isinstance(h, dict)] if isinstance(hist, list) else [],
                    "attempts": [a for a in att if isinstance(a, dict)] if isinstance(att, list) else []})
    return out


def load_loop_runs(output_dir: str | Path) -> list[dict[str, Any]]:
    """Every pack-loop session line (``pack_loop/<date>.jsonl``)."""
    out = []
    for path in sorted((Path(output_dir) / "pack_loop").glob("[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].jsonl")):
        try:
            lines = read_text_lenient(path).splitlines()
        except OSError as exc:
            logger.info("agent usage: skip unreadable run log %s: %s", path.name, exc)
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


# ── the table ────────────────────────────────────────────────────────────────

def _empty() -> dict[str, Any]:
    return {c: 0 for c in COLUMNS if c != "spend_usd"} | {"spend_usd": None}


def compute(*, actions: Iterable[dict[str, Any]], packs: Iterable[dict[str, Any]], loop_runs: Iterable[dict[str, Any]],
            merged_prs: Iterable[dict[str, Any]] | None, spend: dict[str, dict[str, dict[str, Any]]] | None,
            spend_ever: set[str] | None, unattributed_spend: dict[str, float] | None,
            wins: dict[str, tuple[datetime, datetime]], agents: Iterable[str] = (),
            labels: dict[str, str] | None = None,
            attribution: dict[str, dict[str, Any]] | None = None,
            opened: Iterable[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The per-caller table from already-loaded records (see the module docstring for each column).

    *spend* is ``{window: ledger.spent_by_agent(...)}`` and *spend_ever* the agents the ledger has ever charged;
    None for either means the ledger couldn't be read, and every spend cell stays None. *labels* is
    :func:`token_labels`, for each agent's split by machine. *attribution* is ``trust_metrics.load_attribution``."""
    from auditor.pack_loop import agent_for
    from auditor.trust_metrics import UNKNOWN_AGENT, claimed_agents, credited

    rows: dict[str, dict[str, dict[str, Any]]] = defaultdict(lambda: {w: _empty() for w in wins})
    for a in [*agents, *(spend_ever or ())]:  # the token store's agents, and any the ledger has charged
        _ = rows[f"agent:{a}"]
    _ = rows[SHARED]
    labels = labels or {}
    by_label: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(
        lambda: defaultdict(lambda: {w: {c: 0 for c in LABEL_COLUMNS} for w in wins}))

    def count(key: str, label: str, w: str, col: str, n: int = 1) -> None:
        rows[key][w][col] += n
        if key.startswith("agent:") and n:
            by_label[key][label][w][col] += n

    # the action log: calls, refusals, validate runs, and who made each request (and with which token)
    caller_of: dict[str, str] = {}
    label_of: dict[str, str] = {}
    for r in actions:
        if r.get("method") == "CLI":
            continue  # a token change made on the host, not a request
        key = _caller_key(str(r.get("caller") or ""))
        sha = str(r.get("token_sha") or "")
        lab = (labels.get(sha) or NO_LABEL) if sha else NOT_RECORDED
        if rid := str(r.get("id") or ""):
            caller_of[rid] = key
            label_of[rid] = lab
        if str(r.get("route") or "") in SKIP_ROUTES:
            continue
        at = _ts(r.get("at"))
        try:
            status = int(r.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        for w, win in wins.items():
            if not _in(at, win):
                continue
            count(key, lab, w, "api_calls")
            count(key, lab, w, "api_refused", int(400 <= status < 500))
            count(key, lab, w, "validate_runs", int(r.get("route") == VALIDATE_ROUTE and 0 < status < 400))

    def who(entry: dict[str, Any]) -> str:
        if agent := str(entry.get("agent") or ""):  # stamped by the server from the token (#270)
            return f"agent:{agent}"
        rid = str(entry.get("request") or "")
        return caller_of.get(rid, UNKNOWN) if rid else LOCAL

    def machine(entry: dict[str, Any]) -> str:
        return label_of.get(str(entry.get("request") or ""), NOT_RECORDED)

    # pack status history, and validate_patch attempts (one run per request, its caller from the action log)
    runs: dict[str, dict[str, Any]] = {}
    for p in packs:
        seen: set[tuple[str, str, str]] = set()
        for h in p.get("history") or []:
            status = str(h.get("status") or "")
            if status not in COUNTED_STATUSES:
                continue
            at, key = _ts(h.get("at")), who(h)
            for w, win in wins.items():
                if _in(at, win) and (w, status, key) not in seen:
                    seen.add((w, status, key))
                    count(key, machine(h), w, "claims" if status == "claimed" else status)
        for a in p.get("attempts") or []:
            rid = str(a.get("request") or "")
            if not rid:
                continue  # no request to tie it to a caller: an attempt's own agent field is never trusted
            run = runs.setdefault(rid, {"at": _ts(a.get("at")), "outcomes": set()})
            run["outcomes"].add(str(a.get("outcome") or ""))
    for rid, run in runs.items():
        key = caller_of.get(rid, UNKNOWN)
        col = ("validate_passed" if run["outcomes"] & PASSED_OUTCOMES
               else "validate_failed" if run["outcomes"] & FAILED_OUTCOMES else "")
        for w, win in wins.items():
            if col and _in(run["at"], win):
                count(key, label_of.get(rid, NOT_RECORDED), w, col)

    # PRs opened: a pack-loop PR under the agent the server launched, and a registered PR the loop didn't open.
    # A PR in both counts once, under the loop's agent: a registration is a token's claim, the run log the
    # server's own record. Attempt lines are not records, so they are not here.
    opened_by_loop: dict[tuple[str, int] | str, tuple[str, datetime | None]] = {}
    for o in loop_runs:
        url, model = str(o.get("pr_url") or ""), str(o.get("model") or "")
        if not url or not model:
            continue
        opened_by_loop.setdefault(_github_pr(url) or url,
                                  (f"agent:{o.get('agent') or agent_for(model)}", _ts(o.get("started_at"))))
    registered: dict[tuple[str, int], tuple[str, datetime | None]] = {}
    for o in opened or ():
        repo, pr, opener = str(o.get("repo") or ""), o.get("pr"), str(o.get("agent") or "")
        if repo and isinstance(pr, int) and opener and (repo, pr) not in opened_by_loop:
            registered.setdefault((repo, pr), (f"agent:{opener}", _ts(o.get("at"))))
    for key, at in [*opened_by_loop.values(), *registered.values()]:
        for w, win in wins.items():
            rows[key][w]["prs_opened"] += _in(at, win)
    for pr in merged_prs or []:
        at = _ts(pr.get("merged_at"))
        for key in [f"agent:{a}" for a in claimed_agents(pr)] or [UNATTRIBUTED]:
            for w, win in wins.items():
                rows[key][w]["prs_merged"] += _in(at, win)
        # the server's record: the agent the trust metrics' scopes credit, never a trailer
        verified = credited((attribution or {}).get(str(pr.get("url") or "")) or {})
        if verified != UNKNOWN_AGENT:
            for w, win in wins.items():
                rows[f"agent:{verified}"][w]["prs_merged_verified"] += _in(at, win)

    # spend: the ledger's agent column, agents only
    for key, cells in rows.items():
        agent = key.removeprefix("agent:") if key.startswith("agent:") else ""
        if not agent or spend is None or spend_ever is None or agent not in spend_ever:
            continue
        for w in wins:
            cells[w]["spend_usd"] = round(float(((spend.get(w) or {}).get(agent) or {}).get("usd") or 0.0), 4)

    def shown(key: str) -> bool:  # every agent and the shared token always; another caller once it did something
        return key.startswith("agent:") or key == SHARED or any(
            v for cell in rows[key].values() for c, v in cell.items() if c != "spend_usd")

    def order(key: str) -> tuple[int, str]:
        rank = 0 if key.startswith("agent:") else 1 if key == SHARED else 2
        return rank, key

    def label(key: str) -> str:
        if key.startswith("agent:"):
            return key.removeprefix("agent:")
        if key.startswith("job:"):
            return "host jobs' token (revalidate, awaiting-evidence, pack loop, merge poll)"
        return {SHARED: "shared token (people, CLI)", LOCAL: "no API request (CLI, nightly jobs)",
                UNKNOWN: "request not in the action log", UNATTRIBUTED: "no Agent: trailer"}.get(key, key)

    def split(key: str) -> list[dict[str, Any]]:
        """The agent's sub-rows by machine; the columns a request can't tie to one are None."""
        out = []
        for lab in sorted(by_label.get(key, {}), key=lambda x: (x in (NO_LABEL, NOT_RECORDED), x)):
            cells = {w: {c: by_label[key][lab][w].get(c) if c in LABEL_COLUMNS else None for c in COLUMNS}
                     for w in wins}
            out.append({"label": lab, "windows": cells})
        return out

    return {
        "windows": {w: {"since": s.isoformat(timespec="seconds"), "until": u.isoformat(timespec="seconds")}
                    for w, (s, u) in wins.items()},
        "columns": list(COLUMNS),
        "rows": [{"key": k, "kind": "agent" if k.startswith("agent:") else "caller", "label": label(k),
                  "windows": rows[k], **({"by_label": split(k)} if k.startswith("agent:") else {})}
                 for k in sorted(rows, key=order) if shown(k)],
        "label_columns": list(LABEL_COLUMNS),
        "unattributed_pack_loop_usd": ({w: round(v, 4) for w, v in unattributed_spend.items()}
                                       if unattributed_spend is not None else None),
        "ledger_readable": spend is not None,
        "sources": SOURCES,
        "caveats": list(CAVEATS),
    }


def usage(output_dir: str | Path | None = None, *, now: datetime | None = None, ledger: Any = None) -> dict[str, Any]:
    """The per-agent table from the real records under *output_dir* (default ``AI_AUDIT_OUTPUT_DIR`` or reports)."""
    import os

    from auditor import action_log, trust_metrics
    from auditor.opened_prs import records as opened_records

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    wins = windows(now)
    earliest = min(s for s, _ in wins.values())
    spend: dict[str, dict[str, Any]] | None = None
    ever: set[str] | None = None
    unattributed: dict[str, float] | None = None
    try:
        from auditor.pack_loop import LANE
        from auditor.spend_ledger import get_ledger

        led = ledger or get_ledger()
        spend = {w: led.spent_by_agent(s.timestamp(), u.timestamp()) for w, (s, u) in wins.items()}
        ever = set(led.spent_by_agent(0.0))
        unattributed = {w: led.unattributed(LANE, s.timestamp(), u.timestamp()) for w, (s, u) in wins.items()}
    except Exception as exc:  # noqa: BLE001 — unreadable spend is shown as unknown, never as $0
        logger.warning("agent usage: spend ledger unreadable: %s", exc)
        spend = ever = unattributed = None
    report = compute(
        actions=action_log.read(out, tail_bytes=ACTION_LOG_TAIL_BYTES),
        packs=load_pack_records(out, earliest),
        loop_runs=load_loop_runs(out),
        merged_prs=trust_metrics.load_prs_cache(out),
        spend=spend, spend_ever=ever, unattributed_spend=unattributed, wins=wins, agents=known_agents(),
        labels=token_labels(), attribution=trust_metrics.load_attribution(out),
        opened=opened_records(out))
    return {"generated_at": (now or datetime.now(UTC)).isoformat(timespec="seconds"), **report}


# ── text ─────────────────────────────────────────────────────────────────────

_SHORT = {"api_calls": "calls", "api_refused": "refused", "claims": "claims", "validate_runs": "validates",
          "validate_passed": "passed", "validate_failed": "failed", "resolved": "resolved",
          "unverified": "unverif.", "wontfix": "wontfix", "prs_opened": "PRs open", "prs_merged": "PRs merged*",
          "prs_merged_verified": "verified",
          "spend_usd": "spend"}


def _cell(col: str, v: Any) -> str:
    if col == "spend_usd":
        return "not recorded" if v is None else f"${v:,.2f}"
    return "-" if v is None else str(v)


def render(report: dict[str, Any]) -> str:
    """Plain-text tables, one per window, for ``ai-audit agents usage``."""
    lines = []
    for w, span in report["windows"].items():
        title = "This budget month" if w == "month" else "Last 7 days"
        lines.append(f"{title} ({span['since'][:16]} to {span['until'][:16]} UTC)")
        head = ["who", *(_SHORT[c] for c in report["columns"])]
        body = []
        for r in report["rows"]:
            body.append([r["label"], *(_cell(c, r["windows"][w][c]) for c in report["columns"])])
            body += [[f"  on {s['label']}", *("-" if c == "spend_usd" else _cell(c, s["windows"][w][c])
                                               for c in report["columns"])] for s in r.get("by_label") or []]
        widths = [max(len(str(x)) for x in col) for col in zip(head, *body, strict=True)]
        for row in (head, *body):
            lines.append("  ".join(str(x).ljust(n) if i == 0 else str(x).rjust(n)
                                   for i, (x, n) in enumerate(zip(row, widths, strict=True))))
        un = (report.get("unattributed_pack_loop_usd") or {}).get(w)
        if un:
            lines.append(f"pack-loop spend with no agent recorded (before #501): ${un:,.2f}")
        lines.append("")
    lines.append("* PRs merged are attributed by the PRs' own Agent: trailers (display only); \"verified\" counts "
                 "those whose diff the agent's own token validated.")
    lines += [f"- {c}" for c in report["caveats"] if "trailer" not in c]
    return "\n".join(lines)
