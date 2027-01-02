"""Trust metrics: can agent fixes be trusted, and is the scan steady enough to tell? (#52)

Every other part of the trust-upgrade epic (#64) is judged against these numbers.

=====================  ==============================================================
Metric                 Definition
=====================  ==============================================================
false_resolve          Share of validator resolutions where no tests ran
                       (``tool=lint_only``): the pack closed on a lint pass alone.
reopen                 Share of packs ever resolved that later went back to open,
                       claimed or in_progress.
recurrence             Share of resolved finding packs whose issue comes back. That is
                       either a later pack linked by ``governance.recurrence_of``, or a
                       later scan of the repo reporting the same file with a reworded
                       title (``finding_match``). A pack counts only once a later scan
                       of its repo has run ("observed"); until then it is pending.
scan_persistence       For consecutive scans of one repo, the share of the earlier
                       scan's findings the later scan reports again, leaving out those
                       whose pack was resolved in between. It measures the detector,
                       not the agents. When it is low, a missing finding doesn't prove
                       a fix, so read recurrence against it.
agent_prs              Merged PRs that fix audit packs (they reference a pack id or say
                       "ai-code-auditor" findings/packs), and the share reverted at any
                       time since the merge (whole life, #546). A revert is a commit on
                       the mirror's dev that reverts one of the PR's commits, names the
                       PR, or is titled ``Revert "<PR title>"``. Fix-forwards are found
                       the same way, as a later commit that names the PR and starts with
                       "fix": reported, never counted against the PR. A PR is mature
                       :func:`mature_days` after its merge (the autonomy policy's
                       ``mature_days``).
by_unit                Each merged agent PR's facts per trust unit, (agent, risk tier),
                       oldest first: what autonomy's ranks are computed from (#546).
                       Repo and finding class are reported beside the unit
                       (``by_repo``, ``by_class``), never gated on. ``by_scope`` keeps
                       the older (repo, class, agent) breakdown for display. The agent
                       is the server's record, never a trailer: see "Who made a PR".
introduced             Per audited merge refresh in the last ``INTRODUCED_DAYS`` days
                       (``merge_audits.jsonl``, #617): findings on lines the merge added,
                       by severity, against those on older code beside the change. The
                       measure of "bad code can't enter dev"; the open pack count isn't.
                       ``by_agent`` splits it by the PR that wrote each flagged line
                       (``auditor/merge_credit.py``, #675), joined to the agent PR rows'
                       credited agent: introduced findings per merged PR, a quality axis
                       beside reverts (correctness). PRs no agent row names count as
                       ``not_agent``.
flow                   Per ISO week and finding type: findings new to a repo's scan and
                       findings gone since its previous scan (rewordings paired). Class
                       ids from #53 will replace the type.
=====================  ==============================================================

Who made a PR (#546). Each merged agent PR is credited, for ``by_scope`` and so for autonomy, to the agent whose
own token ran ``validate_patch`` on the PR's exact diff (``reports/validated_changes.jsonl``, ``merge_trust``), the
record ``/audit/autonomy/decide`` spends trust on. The merged diff comes from the mirror: the merge commit's second
parent against its merge base with the first (the diff GitHub showed for the PR), or a squash commit against its
parent. It must match a run recorded no later than the merge by ``merge_trust.run_matches`` (the plain fingerprint;
for a PR with a binary file, the binary fingerprint and every binary file's blob, read from the mirror), and the
agent rule is ``merge_trust.derive``'s (:func:`credited_agent`). Each PR row says which ``attribution`` it got:

- ``verified``: one agent's token validated the diff. Only these name an agent in ``by_scope``, and their scopes
  are the packs those runs resolved (``verified_packs``), not the packs the PR's body or ``Pack:`` trailers name.
- ``unverified``: merged after the record began, but no run matches, only shared-token runs do, or runs by two
  agents cancel. Credited to ``unknown``: measured, never promoted.
- ``before_record``: merged before the record began. Only trailers could say who made it, so it is ``unknown``.
- ``pending``: the mirror doesn't have the merge commit yet. ``unknown`` until a later night reads it.

``claimed_agents`` is what the PR's ``Agent:`` trailers or known ``Co-Authored-By:`` lines say: display only
("claimed by X, not verified"), never a scope. Each scope counts its window's PRs by attribution. The merged diff's
fingerprint is cached per PR in ``trust_pr_attribution.json`` (with the last night's attribution, which
``agent_usage`` reads), so a night computes it only for PRs merged since.

Everything is computed from local state: pack YAMLs, the findings DB and the git mirrors. The
GitHub API is only needed to list agent PRs. That list is cached in ``trust_prs.json`` and
refreshed with ``refresh_prs=True``. ``refresh()`` writes ``trust.json`` and appends the
headline to ``trust_history.jsonl``, which is never overwritten. It refuses, writing neither, when the build
lost inputs the last report had (``lost_inputs``), or read no scans on an install that has scanned
(``scanned_before``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
import subprocess
import sys
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise, takewhile
from pathlib import Path
from typing import Any

import yaml

from auditor import person_close, yamlio
from auditor.evidence import tests_from
from auditor.finding_match import came_back_score, is_rule_id, reworded_score
from auditor.fsutil import atomic_write_text
from auditor.repo_paths import anchored, configured_mirrors, mirror_paths, rel_path, suite_repos
from auditor.trailers import PACK_ID_RE

logger = logging.getLogger(__name__)

REPORT_NAME = "trust.json"
HISTORY_NAME = "trust_history.jsonl"
ERROR_CHARS = 1000  # of a failed refresh's reason: a refusal ends with the way out of it (scan_drop_way_out)
BUILD_LOCK_NAME = ".trust_build.lock"
PRS_CACHE_NAME = "trust_prs.json"
LANDED_COMMITS_NAME = "landed_commits.jsonl"
ATTRIBUTION_NAME = "trust_pr_attribution.json"
UNKNOWN_AGENT = "unknown"  # trailers.UNKNOWN_AGENT
VERIFIED, UNVERIFIED, BEFORE_RECORD, PENDING = "verified", "unverified", "before_record", "pending"
ATTRIBUTIONS = (VERIFIED, UNVERIFIED, BEFORE_RECORD, PENDING)
BY_SCOPE_ATTRIBUTION = ("server-verified: a PR names an agent only when that agent's own token ran validate_patch on "
                        "its exact diff before it merged; every other PR (unverified, before_record, pending) is "
                        "'unknown'. Agent: trailers are display only (claimed_agents)")
# The pack-level revert metric (pack_commit_metric) still looks this many days past a fix commit.
PACK_REVERT_WINDOW_DAYS = 14
# The evidence-bar gates judge resolutions from this many days back, so they measure how fixes are
# proven now. Two weeks matches the exit criteria's two green weeks; older resolutions stay in the
# all-time and since-bar numbers.
GATE_WINDOW_DAYS = 14
# From here on a "resolved" outside validate_patch needs a person's override reason (#268). Before it, any
# caller with the token could resolve a pack with a note, and the evidence gates never saw those.
DIRECT_RESOLVE_REFUSED_AT = datetime(2026, 12, 1, tzinfo=UTC)
OVERRIDE_PREFIX = "manual override: "  # agent_pack.OVERRIDE_PREFIX; not imported, to keep this module's imports light

# Pack kinds that describe one finding. The others describe topology or proposals, not a bug.
NON_FINDING_KINDS = frozenset({"world_model", "architecture", "extraction", "invariants", "class_guard",
    "module_cycle", "private_import", "readiness", "rule_fix", "cortex_dedupe", "verification"})
REOPEN_STATUSES = frozenset({"open", "claimed", "in_progress"})
_TOOL_RE = re.compile(r"\btool=([a-z_+]+)")
_EVIDENCE_RE = re.compile(r"\bevidence=([a-z_]+)")
_AGENT_PR_RE = re.compile(r"ai-code-auditor\b.*\b(findings?|packs?|nightly)\b", re.IGNORECASE | re.DOTALL)


def _parse_ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value or "").strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


# ── packs ────────────────────────────────────────────────────────────────────

@dataclass
class PackView:
    id: str
    kind: str
    repo: str
    path: str
    line: int
    title: str
    status: str
    detected_at: datetime | None
    run_id: str
    history: list[dict[str, Any]] = field(default_factory=list)
    recurrence_of: str = ""
    duplicate_of: str = ""
    snippet: str = ""  # location.code_snippet: numbered lines ("  17| code") around the finding
    finding_class: str = ""  # governance.finding_class.id (#53); "" when unclassified
    path_anchored: bool = True  # False: ``path`` may still start with part of the checkout (#171)
    evidence: dict[str, Any] = field(default_factory=dict)  # verification.evidence: the last validate_patch decision
    description: str = ""  # narrative.description: what a repro-fidelity labeller reads (#251)
    severity: str = ""  # priority.severity: the pack's risk tier (auditor/risk.py) for trust ranks (#546)
    source: str = ""  # provenance.source: the detector ("semgrep", "llm", ...)
    finding_id: str = ""  # provenance.finding_id: a scanner's own id, e.g. semgrep:<rule id>:<path>:<line>
    closed_by_person: bool = False  # a person's close stands on it (auditor/person_close.py): only they end it
    kept_at: datetime | None = None  # when they last said to keep it closed; pack GC fills it in

    @property
    def is_finding(self) -> bool:
        return self.kind not in NON_FINDING_KINDS

    def last_resolved_at(self) -> datetime | None:
        for h in reversed(self.history):
            if h.get("status") == "resolved":
                return _parse_ts(h.get("at"))
        return None


    def resolved_marks(self) -> list[dict[str, Any]]:
        """The history's ``resolved`` entries since the pack was last anything else, newest first."""
        return list(takewhile(lambda h: h.get("status") == "resolved", reversed(self.history)))

    def resolved_since(self) -> datetime | None:
        """When the pack was first resolved since it was last anything else. Marking it resolved again doesn't move
        it, so a return in between still counts; a reopened pack is dated by the fix that came after."""
        marks = [at for h in self.resolved_marks() if (at := _parse_ts(h.get("at")))]
        return marks[-1] if marks else self.last_resolved_at()


def _line(value: Any) -> int:
    """A finding's line as an int; a value that isn't one (an LLM's "42-45", "N/A") reads as no line, 0."""
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def pack_view(data: dict[str, Any]) -> PackView:
    repo = str((data.get("repo") or {}).get("name") or "")
    loc = data.get("location") or {}
    prov = data.get("provenance") or {}
    gov = data.get("governance") or {}
    hist = data.get("status_history")
    return PackView(
        id=str(data.get("work_item_id") or ""),
        kind=str(data.get("kind") or "finding"),
        repo=repo,
        path=rel_path(repo, str(loc.get("file_path") or "")),
        path_anchored=anchored(repo, str(loc.get("file_path") or "")),
        line=_line(loc.get("line")),
        title=str((data.get("narrative") or {}).get("title") or ""),
        description=str((data.get("narrative") or {}).get("description") or ""),
        severity=str((data.get("priority") or {}).get("severity") or "") if isinstance(data.get("priority"), dict) else "",
        source=str(prov.get("source") or ""),
        finding_id=str(prov.get("finding_id") or ""),
        status=str(data.get("status") or "open"),
        detected_at=_parse_ts(prov.get("detected_at")),
        run_id=str(prov.get("run_id") or ""),
        history=[h for h in hist if isinstance(h, dict)] if isinstance(hist, list) else [],
        recurrence_of=str(gov.get("recurrence_of") or ""),
        duplicate_of=str(gov.get("duplicate_of") or ""),
        snippet=str(loc.get("code_snippet") or ""),
        closed_by_person=person_close.record(data) is not None,
        finding_class=str((gov.get("finding_class") or {}).get("id") or "")
        if isinstance(gov.get("finding_class"), dict) else "",
        evidence=ev if isinstance(ev := (data.get("verification") or {}).get("evidence")
                                  if isinstance(data.get("verification"), dict) else None, dict) else {},
    )


def load_packs(output_dir: str | Path, paths: Iterable[Path] | None = None) -> list[PackView]:
    """Every pack under *output_dir* in file-name order, or only the pack files in *paths*, in their order."""
    out: list[PackView] = []
    for path in sorted((Path(output_dir) / "agent_packs").glob("*.yaml")) if paths is None else paths:
        try:
            data = yamlio.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.warning("skip unreadable pack %s: %s", path.name, exc)
            continue
        if isinstance(data, dict) and data.get("work_item_id"):
            out.append(pack_view(data))
    return out


# ── scans ────────────────────────────────────────────────────────────────────

@dataclass
class Scan:
    """One repo as scanned by one run."""

    run_id: str
    repo: str
    at: datetime
    findings: list[dict[str, Any]]  # {path, line, title, type}
    # When the code this scan read was committed: the run's record, else the mirror's reflog.
    # None means unknown, and the scan start stands in for it.
    code_at: datetime | None = None
    # Files with code the model didn't review in this scan (cache-only miss, budget, backend
    # down). Their absence from ``findings`` proves nothing.
    unreviewed: frozenset[str] = frozenset()
    # A static scanner failed in this scan (``static_failures``: not installed, timed out, a bad exit), so
    # its findings are missing from ``findings`` for every file, and silence proves nothing anywhere.
    incomplete: bool = False

    def covers(self, path: str) -> bool:
        """Whether this scan's silence about *path* means something."""
        return not self.incomplete and path not in self.unreviewed

    @property
    def code_time(self) -> datetime:
        return self.code_at or self.at


def lookback_days() -> int:
    try:
        return max(1, int(os.getenv("AI_AUDIT_TRUST_LOOKBACK_DAYS", "120")))
    except ValueError:
        return 120


def load_scans(session, *, since: datetime | None = None) -> list[Scan]:
    """Every (run, repo) scan with its findings, oldest first.

    A repo a run scanned with no findings is a scan with an empty list (from the run's
    ``scanned_repos``), but only for pipelines that store findings at all. Failed runs don't
    count: their silence proves nothing."""
    from sqlalchemy import func, select

    from auditor.bombadil import SOURCE as BOMBADIL
    from auditor.db import AuditRun, FindingRecord, as_utc
    from auditor.run_views import SUCCESS_STATUSES

    since = since or datetime.now(UTC) - timedelta(days=lookback_days())
    # Bombadil findings ride on the newest repo-audit run for /ui/findings; that run never scanned for them.
    scanned = (FindingRecord.created_at >= since) & (FindingRecord.source != BOMBADIL)
    runs = {r.run_id: r for r in session.execute(select(AuditRun).where(AuditRun.started_at >= since)).scalars().all()}
    first_seen = dict(session.execute(
        select(FindingRecord.run_id, func.min(FindingRecord.created_at))
        .where(scanned).group_by(FindingRecord.run_id)
    ).all())
    by_scan: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in session.execute(select(FindingRecord).where(scanned)).scalars().all():
        by_scan[(r.run_id, r.repo)].append({
            "path": rel_path(r.repo, r.file_path), "line": int(r.line or 0),
            "title": r.title or "", "type": r.finding_type or "",
        })
    # A run that started before the window but wrote findings inside it: its scan is cut by the
    # window (and may have failed), so it is left out rather than counted as a partial success.
    early = {rid for rid, _repo in by_scan} - runs.keys()
    if early:
        cut = set(session.execute(select(AuditRun.run_id).where(AuditRun.run_id.in_(early))).scalars().all())
        by_scan = defaultdict(list, {k: v for k, v in by_scan.items() if k[0] not in cut})
    # Ecosystem runs list scanned_repos but store no findings rows; only pipelines that do store
    # findings can report "scanned, nothing found".
    storing = {runs[rid].pipeline for rid, _repo in by_scan if rid in runs}
    for run_id, run in runs.items():
        if run.status not in SUCCESS_STATUSES or run.pipeline not in storing:
            continue
        for repo in (run.metadata_json or {}).get("scanned_repos") or []:
            by_scan.setdefault((run_id, str(repo)), [])
    scans: list[Scan] = []
    for (run_id, repo), findings in by_scan.items():
        run = runs.get(run_id)
        if run is not None and run.status not in SUCCESS_STATUSES:
            continue
        at = as_utc(run.started_at) if run is not None and run.started_at else as_utc(first_seen.get(run_id))
        if at is None:
            continue
        extra = ((run.metadata_json or {}).get("extra") or {}) if run else {}
        code = (extra.get("scanned_code") or {}).get(repo)
        code_at = _parse_ts((code or {}).get("committed_at"))
        unreviewed = frozenset((extra.get("unreviewed_files") or {}).get(repo) or ())
        incomplete = bool((extra.get("static_failures") or {}).get(repo))
        scans.append(Scan(run_id=run_id, repo=repo, at=at, findings=findings, code_at=code_at,
                          unreviewed=unreviewed, incomplete=incomplete))
    scans.sort(key=lambda s: (s.at, s.run_id, s.repo))
    return scans


def attach_code_times(scans: list[Scan], mirror_paths: dict[str, Path]) -> None:
    """Fill ``code_at`` for scans that didn't record their commit, from the mirror's reflog: the
    commit HEAD pointed at when the scan started. Left None when the reflog doesn't reach back."""
    cache: dict[tuple[str, datetime], datetime | None] = {}
    for s in scans:
        path = mirror_paths.get(s.repo)
        if s.code_at is not None or path is None or not (path / ".git").exists():
            continue
        key = (s.repo, s.at)
        if key not in cache:
            cache[key] = _reflog_commit_time(path, s.at)
        s.code_at = cache[key]


def _reflog_commit_time(path: Path, at: datetime) -> datetime | None:
    stamp = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    # The warning below is translated: force the C locale so the check matches in any LANG.
    env = {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}
    try:
        # Not -q: it also hides "log for 'HEAD' only goes back to ...", where git answers with
        # the oldest entry, which postdates the scan and so proves nothing.
        r = subprocess.run(["git", "rev-parse", "--verify", f"HEAD@{{{stamp}}}"], cwd=path,
                           capture_output=True, text=True, timeout=30, check=False, env=env)
        if r.returncode != 0 or "only goes back" in r.stderr:
            return None
        t = subprocess.run(["git", "show", "-s", "--format=%cI", r.stdout.strip()], cwd=path,
                           capture_output=True, text=True, timeout=30, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return _parse_ts(t.stdout.strip()) if t.returncode == 0 else None


def _same_issue(a_title: str, a_line: int, b_title: str, b_line: int) -> bool:
    """One issue reported twice in a file, as the recurrence metric matches it (``came_back_score``): a model's
    sentence title wherever it moved to, a scanner's rule id only near the same line. The same rule elsewhere in
    the file is another finding, however alike the titles."""
    return came_back_score(a_title, b_title, a_line, b_line) > 0


# ── metrics ──────────────────────────────────────────────────────────────────

def resolution_events(packs: Iterable[PackView]) -> list[dict[str, Any]]:
    """Each transition into ``resolved``, with how it was justified.

    ``method`` is ``validator:<tool>`` when validate_patch closed it (tool from its note), ``override`` when a
    person resolved it with a reason (#268), otherwise ``manual``. Repeated ``resolved`` entries without a status in between are one
    resolution, dated by the first. A later validator entry in that run (``ai-audit revalidate``
    recording stronger evidence for a waived fix) replaces how it was justified. ``tests_from``
    (``evidence.tests_from``) is read from the pack, which keeps only its last decision: an earlier resolution of
    a pack resolved again reads as not recorded."""
    events = []
    for p in packs:
        prev, first = None, len(events)
        for h in p.history:
            st = h.get("status")
            if st == "resolved":
                note = str(h.get("note") or "")
                m = _TOOL_RE.search(note) if note.startswith("validate_patch passed") else None
                ev = _EVIDENCE_RE.search(note) if m else None
                how = {"method": f"validator:{m.group(1)}" if m else
                       "override" if note.startswith(OVERRIDE_PREFIX) else "manual",
                       # evidence kind under the #58 bar; "" for resolutions from before it
                       "evidence": ev.group(1) if ev else ""}
                if prev != "resolved":
                    events.append({"pack_id": p.id, "repo": p.repo, "kind": p.kind, "at": h.get("at"), **how})
                elif m and ev:
                    events[-1].update(how)
            if st is not None:  # a note-only entry is not a status change
                prev = st
        for e in events[first:]:
            last = e is events[-1] and p.evidence.get("kind") == e["evidence"]
            e["tests_from"] = tests_from(p.evidence if last else {"kind": e["evidence"]})
    return events


def bar_since(events: list[dict[str, Any]], since: datetime, until: datetime | None = None) -> dict[str, Any]:
    """Resolutions under the evidence bar from *since* (inclusive) to *until*: what the evidence gates count.
    The harness change log (#223) counts them from a change onward."""
    recent = [e for e in events if e["evidence"] and (t := _parse_ts(e["at"])) and t >= since
              and (until is None or t < until)]
    lint = sum(_no_tests(e) for e in recent)
    waived = sum(e["evidence"] == "waiver" for e in recent)
    return {"since": since.isoformat(), "resolutions": len(recent), "lint_only": lint, "waived": waived,
            "rate": _rate(lint, len(recent)), "waiver_rate": _rate(waived, len(recent))}


def _bar_window(bar: list[dict[str, Any]], now: datetime, days: int) -> dict[str, Any]:
    """Resolutions under the evidence bar in the last *days*: what the evidence gates judge."""
    return {"days": days, **bar_since(bar, now - timedelta(days=days))}


def direct_resolve_window(events: list[dict[str, Any]], now: datetime, days: int) -> dict[str, Any]:
    """Resolutions in the last *days*, from the day direct resolves were refused (#268): how many were a person's
    override instead of validate_patch. What ``evidence.direct_resolve`` judges. ``manual`` counts the rest that
    didn't come through validate_patch (closures written by a sync, or from before the refusal shipped)."""
    since = max(now - timedelta(days=days), DIRECT_RESOLVE_REFUSED_AT)
    recent = [e for e in events if (at := _parse_ts(e.get("at"))) is not None and since <= at <= now]
    return {"days": days, "since": since.isoformat(), "resolutions": len(recent),
            "overrides": sum(e["method"] == "override" for e in recent),
            "manual": sum(e["method"] == "manual" for e in recent),
            "override_ids": [e["pack_id"] for e in recent if e["method"] == "override"][:50]}


def _no_tests(e: dict[str, Any]) -> bool:
    """A resolution no test backed. ``tool=lint_only`` names validate_patch's project run; the
    evidence bar runs the patch's own tests separately, so a ``repro`` (a test that fails on dev
    and passes patched) is tested even when that project run couldn't run."""
    return e["method"] == "validator:lint_only" and e["evidence"] != "repro"


def false_resolve_metric(events: list[dict[str, Any]], *, now: datetime | None = None,
                         window_days: int = GATE_WINDOW_DAYS) -> dict[str, Any]:
    validator = [e for e in events if e["method"].startswith("validator:")]
    lint = [e for e in validator if _no_tests(e)]
    bar = [e for e in events if e["evidence"]]
    bar_lint = sum(_no_tests(e) for e in bar)
    by_repo: dict[str, dict[str, int]] = defaultdict(lambda: {"validator": 0, "lint_only": 0})
    for e in validator:
        by_repo[e["repo"]]["validator"] += 1
        by_repo[e["repo"]]["lint_only"] += _no_tests(e)
    return {
        "resolutions": len(events),
        "validator": len(validator),
        "lint_only": len(lint),
        "manual": len(events) - len(validator),
        "methods": dict(Counter(e["method"] for e in events)),
        # resolutions under the evidence bar (#58), by evidence kind; a rising waiver share is a smell
        "by_evidence": dict(Counter(e["evidence"] for e in events if e["evidence"])),
        # of those resting on tests, whether the caller named the pack's tests or the validator picked them (#1649)
        "tests_from": {k: dict(Counter(e["tests_from"] for e in events if e["evidence"] == k))
                       for k in sorted({e["evidence"] for e in events if e.get("tests_from")})},
        "since_bar": len(bar),
        "lint_only_since_bar": bar_lint,
        # the share the evidence.lint_only gate judges; ``rate`` keeps every resolution, so
        # pre-bar ones (before 2026-11-16, mostly lint-only) weigh on it for good
        "rate_since_bar": _rate(bar_lint, len(bar)),
        "window": _bar_window(bar, now or datetime.now(UTC), window_days),
        "direct": direct_resolve_window(events, now or datetime.now(UTC), window_days),
        "waiver_rate": _rate(sum(e["evidence"] == "waiver" for e in events),
                             sum(1 for e in events if e["evidence"])),
        "rate": _rate(len(lint), len(validator)),
        "by_repo": {r: {**c, "rate": _rate(c["lint_only"], c["validator"])} for r, c in sorted(by_repo.items())},
    }


def reopen_metric(packs: Iterable[PackView]) -> dict[str, Any]:
    ever, reopened = [], []
    for p in packs:
        seen_resolved = False
        for h in p.history:
            st = h.get("status")
            if st == "resolved":
                seen_resolved = True
            elif seen_resolved and st in REOPEN_STATUSES:
                reopened.append(p.id)
                break
        if seen_resolved:
            ever.append(p.id)
    return {"ever_resolved": len(ever), "reopened": len(reopened), "rate": _rate(len(reopened), len(ever)),
            "ids": reopened}


_DISPUTE_RE = re.compile(r"\b(already (fixed|handled|done)|not a bug|false positive|by design|no change needed|"
                         r"handled by|works as intended)\b", re.IGNORECASE)


def _match_score(a_title: str, a_line: int, b_title: str, b_line: int) -> float:
    return came_back_score(a_title, b_title, a_line, b_line)


def _link_holds(p: PackView, q: PackView) -> bool:
    """Whether *q*'s ``recurrence_of`` link to *p* is evidence. Links between scanner rule ids were written by
    word overlap until emission learned better (``agent_pack.link_recurrences``), so those are re-checked."""
    return not (is_rule_id(p.title) or is_rule_id(q.title)) or _match_score(p.title, p.line, q.title, q.line) > 0


def gc_metric(packs: Iterable[PackView]) -> dict[str, Any]:
    """Pack GC precision (#67): packs it closed as obsolete that a scan then reported again.
    That's the false-close rate: the GC said "gone", and it wasn't.

    Only GC's own closures count (their note starts ``gc (<rule>)``). A pack a person or a script set to
    ``obsolete`` reopens on the next report too, but that says nothing about GC's rules: those are counted
    apart under ``not_gc``, outside ``closed``, ``rate`` and the gate."""
    closed, back = [], []
    by_rule: Counter = Counter()
    back_by_rule: Counter = Counter()
    other_closed = other_back = 0
    for p in packs:
        rule = ""          # the rule of this pack's first GC closure, once it has one
        other = ""         # "closed" after its first closure that wasn't GC's, "back" once that one reopened
        for h in p.history:
            st = h.get("status")
            if st == "obsolete":
                if rule:
                    continue
                m = re.match(r"gc \((\w+)\)", str(h.get("note") or ""))
                if m:
                    rule = m.group(1)
                    closed.append(p.id)
                    by_rule[rule] += 1
                elif not other:
                    other = "closed"
                    other_closed += 1
            elif st in REOPEN_STATUSES:
                if rule:
                    back.append(p.id)
                    back_by_rule[rule] += 1
                    break
                if other == "closed":
                    other = "back"
                    other_back += 1
    return {"closed": len(closed), "reopened": len(back), "rate": _rate(len(back), len(closed)),
            "by_rule": {r: {"closed": n, "reopened": back_by_rule[r], "rate": _rate(back_by_rule[r], n)}
                        for r, n in sorted(by_rule.items())},
            "not_gc": {"closed": other_closed, "reopened": other_back},
            "reopened_ids": back[:50]}


def _patched(p: PackView) -> bool:
    """Resolved with a validated patch, so the fix ships only when that patch reaches dev. A later mark by hand doesn't
    change that."""
    marks = p.resolved_marks() or [h for h in p.history if h.get("status") == "resolved"][-1:]
    return any(str(h.get("note") or "").startswith("validate_patch passed") for h in marks)


Changes = list[tuple[datetime, set[str]]]


def fix_landings(packs: Iterable[PackView], changes_by_repo: dict[str, Changes],
                 prs: list[dict[str, Any]] | None = None, *,
                 since: datetime | None = None) -> dict[str, datetime | None]:
    """When each patch-resolved finding pack's fix reached dev: the merge of a PR that names the
    pack, else the first commit on dev's first-parent line to change the pack's file after the
    resolution. None means it hasn't landed. Packs resolved before ``since`` (where the history
    read starts) or in repos with no history are left out, and recurrence then dates them by the
    resolution as before.

    The file rule can be early (an unrelated change to the same file lands first), never late."""
    named: dict[str, datetime] = {}
    for pr in prs or []:
        merged = _parse_ts(pr.get("merged_at"))
        for i in pr.get("pack_ids") or []:
            if merged and (i not in named or merged < named[i]):
                named[i] = merged
    out: dict[str, datetime | None] = {}
    for p in packs:
        if not p.is_finding or p.status != "resolved" or not p.path or not _patched(p):
            continue
        t = p.resolved_since()
        changes = changes_by_repo.get(p.repo)
        if t is None or changes is None or (since is not None and t < since):
            continue
        if p.id in named:
            out[p.id] = named[p.id]
            continue
        out[p.id] = min((when for when, paths in changes if when > t and p.path in paths), default=None)
    return out


# "This reverts commit <sha>" (git's own) or "Reverts <sha>, <sha> and <sha>" (a hand-written release revert).
_REVERT_RE = re.compile(r"(?:This reverts commit|\bReverts?)\s+([0-9a-f]{7,40}(?:(?:\s*,\s*|\s+and\s+)[0-9a-f]{7,40})*)")


@dataclass
class DevHistory:
    """One mirror's dev as the recurrence metric needs it: when the first-parent line first held each commit
    (``arrival``), which first-parent commit brought it in (``arrived_via``), the commits that name each pack,
    and each revert with the commits it took back out."""

    arrival: dict[str, datetime] = field(default_factory=dict)
    arrived_via: dict[str, str] = field(default_factory=dict)  # first-parent commit that brought each commit onto dev
    named: dict[str, list[str]] = field(default_factory=dict)
    reverts: list[tuple[datetime, set[str]]] = field(default_factory=list)
    named_off_dev: set[str] = field(default_factory=set)  # packs a commit on another branch, never on dev, names


def _commits_brought_in(merge: str, parents: dict[str, list[str]],
                        reachable: dict[str, set[str]]) -> set[str]:
    """Commits *merge* introduced: reachable from its other parents, and not from its first parent.

    Arrival time is not an identity. Several commits share a committer second, and a nested merge's arrival is
    the outer merge's date, so matching on the timestamp pulls in commits that merge never brought in."""
    pars = parents.get(merge, [])
    if len(pars) < 2:
        return set()
    first = pars[0]
    if first not in reachable:
        seen: set[str] = set()
        stack = [first]
        while stack:
            c = stack.pop()
            if c in seen:
                continue
            seen.add(c)
            stack.extend(parents.get(c, []))
        reachable[first] = seen
    stop = reachable[first]
    brought: set[str] = set()
    stack = list(pars[1:])
    while stack:
        c = stack.pop()
        if c in stop or c in brought:
            continue
        brought.add(c)
        stack.extend(parents.get(c, []))
    return brought


def dev_history(path: Path) -> DevHistory | None:
    """Read *path*'s dev (``origin/dev``, else HEAD), and the commits on other branches that never reached it, in
    three git calls. None when the mirror can't be read."""
    m = MirrorCommits(path)
    if not m.ref:
        return None
    fp = m._git("rev-list", "--first-parent", "--reverse", m.ref)
    log = m._git("log", m.ref, "--format=%H%x1f%P%x1f%cI%x1f%B%x1e")
    if fp.returncode != 0 or log.returncode != 0:
        return None
    parents: dict[str, list[str]] = {}
    date: dict[str, datetime] = {}
    message: dict[str, str] = {}
    for rec in log.stdout.split("\x1e"):
        parts = rec.strip("\n").split("\x1f", 3)
        if len(parts) == 4 and (when := _parse_ts(parts[2])):
            parents[parts[0]], date[parts[0]], message[parts[0]] = parts[1].split(), when, parts[3]
    h = DevHistory()
    for f in fp.stdout.split():
        if f not in date:
            continue
        h.arrival[f] = date[f]
        h.arrived_via[f] = f
        stack = list(parents.get(f, [])[1:])  # what a merge brought in; older first-parent commits arrived earlier
        while stack:
            c = stack.pop()
            if c in h.arrival or c not in date:
                continue
            h.arrival[c] = date[f]
            h.arrived_via[c] = f
            stack.extend(parents.get(c, []))
    from auditor.trailers import pack_ids

    full = sorted(h.arrival)
    reachable: dict[str, set[str]] = {}
    for sha in h.arrival:
        msg = message.get(sha, "")
        if msg.lstrip().lower().startswith("revert"):
            pass
        else:
            for i in dict.fromkeys([*pack_ids(msg), *PACK_ID_RE.findall(msg)]):
                h.named.setdefault(i, []).append(sha)
        for group in _REVERT_RE.findall(msg):
            targets = set()
            for short in re.findall(r"[0-9a-f]{7,40}", group):
                hit = [x for x in full if x.startswith(short)]
                if len(hit) == 1:
                    t = hit[0]
                    # a merge's revert takes out what that merge brought in, not every commit stamped the same second
                    brought = _commits_brought_in(t, parents, reachable) if len(parents.get(t, [])) > 1 else set()
                    targets |= {t} | {c for c in brought if c in h.arrival}
            if targets:
                h.reverts.append((h.arrival[sha], targets))
    off = m._git("log", "--all", "--not", m.ref, "--format=%B%x1e")
    for msg in off.stdout.split("\x1e") if off.returncode == 0 else []:
        if not msg.lstrip().lower().startswith("revert"):
            h.named_off_dev.update(pack_ids(msg), PACK_ID_RE.findall(msg))
    return h


@dataclass
class Landings:
    """When each patched fix reached dev, as :func:`dev_landings` reads it."""

    landed: dict[str, datetime | None] = field(default_factory=dict)  # None: named, but never reached dev
    # no commit or PR names the pack: when it shipped is unknown. Dated by the old file rule (``fix_landings``) when
    # the caller gives the changes, and counted apart as ``estimated``; else left out of the metric.
    untraced: set[str] = field(default_factory=set)
    reverted: dict[str, datetime] = field(default_factory=dict)  # a revert took the fix back out, at this time


def dev_landings(packs: Iterable[PackView], history: dict[str, DevHistory], prs: list[dict[str, Any]] | None = None,
                 *, since: datetime | None = None, changes: dict[str, Changes] | None = None) -> Landings:
    """When each patch-resolved finding pack's fix reached dev, by commit ancestry, not by dates or files.

    A fix is the commits that name the pack (its ``Pack:`` trailer or its id in the message) and the merge and
    commits of a merged PR that names it. It landed when dev's first-parent line first held one of them. A PR
    merged into another branch, or a branch never merged, leaves the pack unlanded (None) however its dates fall;
    nothing naming it at all makes it ``untraced``. A later revert of the fix, or of the merge that brought it in,
    is in ``reverted``. Packs resolved before *since*, or in repos with no history, are left out: recurrence then
    dates them by the resolution as before. With *changes*, an untraced pack is dated by the first change to its
    file after the resolution (``fix_landings``' estimate, early at worst) and stays in ``untraced``."""
    by_pack: dict[str, set[str]] = defaultdict(set)
    for pr in prs or []:
        shas = {str(x) for x in [pr.get("merge_sha"), *(pr.get("commit_shas") or [])] if x}
        for i in pr.get("pack_ids") or []:
            by_pack[i] |= shas
    out = Landings()
    packs_ = list(packs)
    for p in packs_:
        if not p.is_finding or p.status != "resolved" or not p.path or not _patched(p):
            continue
        t = p.resolved_since()
        h = history.get(p.repo)
        if t is None or h is None or (since is not None and t < since):
            continue
        shas = set(h.named.get(p.id, [])) | by_pack.get(p.id, set())
        if not shas and p.id in h.named_off_dev:  # its fix is on a branch that never reached dev
            out.landed[p.id] = None
            continue
        if not shas:
            out.untraced.add(p.id)
            continue
        on_dev = [s for s in shas if s in h.arrival]
        if not on_dev:
            out.landed[p.id] = None
            continue
        out.landed[p.id] = min(h.arrival[s] for s in on_dev)
        if rv := [at for at, targets in h.reverts if targets & set(on_dev)]:
            out.reverted[p.id] = min(rv)
    if changes is not None and out.untraced:
        out.landed.update(fix_landings([p for p in packs_ if p.id in out.untraced], changes, None, since=since))
    return out


# What the trust.regressed gate counts (owner's decision, 2026-12-30): fixes that reached dev between SETTLE_DAYS and
# GATE_DAYS ago, each failed when it came back within SETTLE_DAYS. Every fix gets the same time to fail, so a new one
# doesn't look good only for being new. TREND_DAYS is the slower reading shown beside it.
SETTLE_DAYS = 7
GATE_DAYS = 14
TREND_DAYS = 30


def fix_in_window(fixed: datetime, now: datetime, days: int) -> bool:
    """Whether a fix from *fixed* has had SETTLE_DAYS to fail and is at most *days* old."""
    return timedelta(days=SETTLE_DAYS) <= now - fixed <= timedelta(days=days)


def soon_back(fixed: datetime, seen: datetime) -> bool:
    """Whether a return the code of *seen* shows came within SETTLE_DAYS of the fix."""
    return seen - fixed <= timedelta(days=SETTLE_DAYS)


def _recent(fixes: list[tuple[datetime, datetime | None]], now: datetime, days: int) -> dict[str, Any]:
    """The regressed rate over *fixes* ``(when fixed, when a regression showed or None)`` in the window."""
    got = [seen is not None and soon_back(fixed, seen) for fixed, seen in fixes if fix_in_window(fixed, now, days)]
    return {"days": days, "settle_days": SETTLE_DAYS, "observed": len(got), "regressed": sum(got),
            "rate": _rate(sum(got), len(got))}


def review_read_times(packs: Iterable[PackView], history: dict[str, DevHistory],
                      audits: Iterable[dict[str, Any]]) -> dict[str, datetime | None]:
    """Per pack a merge review emitted, when the code that review read reached dev; None when it can't be told.

    A merge review reads an export of the merge commit, which ``merge_audits.jsonl`` names by run id. A run from
    before that log is dated by dev's tip when it started (the time in its run id). Checked on 2026-12-30 against the
    661 runs whose commit is recorded: the same commit for 627, and at most 2.3 hours late for the rest.

    Only a repo in *history* is answered for: with its mirror unreadable nothing was looked up, and calling its packs
    undatable would drop every return they show. A run whose recorded commit the mirror doesn't have yet is left out
    too, so its packs are dated by when they were detected until the mirror syncs."""
    after = {(str(r.get("run_id")), str(r.get("repo"))): str(r.get("after") or "") for r in audits}
    tips: dict[str, list[datetime]] = {}
    out: dict[str, datetime | None] = {}
    for p in packs:
        if p.kind != "diff_audit" or (h := history.get(p.repo)) is None:
            continue
        sha = after.get((p.run_id, p.repo), "")
        at = h.arrival.get(sha)
        if at is None and sha:
            continue  # newer than the mirror's last sync: dev's tip here is older than the code it read
        started = re.fullmatch(rf"merge-{re.escape(p.repo)}-(\d{{10}})(?:-[0-9a-f]+)?", p.run_id)
        if at is None and started:
            if p.repo not in tips:
                tips[p.repo] = sorted(t for sha, t in h.arrival.items() if h.arrived_via.get(sha) == sha)
            i = bisect_right(tips[p.repo], datetime.fromtimestamp(int(started[1]), UTC))
            at = tips[p.repo][i - 1] if i else None
        out[p.id] = at
    return out


def recurrence_metric(packs: list[PackView], scans: list[Scan],
                      landed: dict[str, datetime | None] | None = None, *,
                      outcomes: dict[str, str] | None = None,
                      came_back: dict[str, dict[str, Any]] | None = None,
                      untraced: set[str] | None = None,
                      reverted: dict[str, datetime] | None = None,
                      read_at: dict[str, datetime | None] | None = None,
                      now: datetime | None = None) -> dict[str, Any]:
    """Resolved finding packs whose issue came back after the resolution.

    Evidence is a later pack linked by ``recurrence_of`` (definitive), a later pack in the same
    file with the same or a reworded title, or a later scan reporting it. Each piece of
    evidence explains at most one resolution, best match first, so one new finding can't
    count as the return of several resolved packs. A resolution counts once a scan of its
    repo read code committed after it ("observed"); before that it is pending. Scans and the
    packs they emit are dated by the code they read, not by when they ran: the mirrors lag
    dev until the nightly sync, and a scan of older code can't show that a fix didn't hold.

    A recurrence is ``disputed`` when the agent and the scanner disagree: the pack was closed without a
    patch as already handled or not a bug, or the re-report that is the evidence was itself closed
    ``wontfix`` (already fixed, a duplicate, a false positive, outside the merge's scope). Else it is
    ``regressed`` (a fix that didn't hold). ``rate`` counts regressions only; ``disputed_rereports``
    counts the second kind, since closing the re-report is what moves a pack out of ``rate``.

    A patch-resolved pack is judged from when its fix reached dev (``landed``, see
    ``fix_landings``), not from when ``validate_patch`` passed: until the patch merges and the
    mirror syncs, every scan still reads the unfixed code. Those are ``unlanded``, counted apart
    from pending: a pack that stays unlanded is a resolution whose fix never shipped. A pack in *untraced* (no
    commit or PR names it, so when it shipped is unknown) is counted apart too. A return seen at or after a
    *reverted* time is ``reverted``, not ``regressed``: the fix was taken back out, it didn't fail to hold.

    *read_at* dates the packs of runs with no scan here (:func:`review_read_times`). A pack it holds as None can't be
    dated, so it is no evidence: ``undated`` counts the resolutions only such a pack says came back. A pack it doesn't
    hold is dated by when it was detected, later than its code, and ``run_dated`` counts what rests on that.

    A pack marked resolved more than once is judged from the first time since it was last open
    (:meth:`PackView.resolved_since`). ``rate`` is over every fix; ``recent`` (what the gate reads) and ``recent_30``
    are over the fixes of a window ending *now* (:data:`GATE_DAYS`, :data:`TREND_DAYS`).

    *outcomes*, when given, is filled with each observed pack's ``held``, ``regressed`` or
    ``disputed`` (for ``scope_metric``). *came_back*, when given, gets each pack that came back: its ``kind``
    (``regressed`` or ``disputed``), the evidence's ``source`` (``link``: a later pack's ``recurrence_of``;
    ``pack``: a later pack in the same file with a matching title; ``scan``: a later scan's finding), ``at``,
    when the code that showed it was committed (for the trust ranks, ``unit_metric``), ``first_at`` and
    ``first_later``, the same two for the earliest evidence (``at`` and ``later`` are the best match's), ``fixed_at``, when the fix is judged from, and ``later``, the later pack's id (empty for a scan finding), so a person can check the match."""
    linked: dict[str, list[PackView]] = defaultdict(list)
    by_file: dict[tuple[str, str], list[PackView]] = defaultdict(list)
    for p in packs:
        if p.recurrence_of:
            linked[p.recurrence_of].append(p)
        if p.is_finding and not p.duplicate_of:
            by_file[(p.repo, p.path)].append(p)
    scans_by_repo: dict[str, list[Scan]] = defaultdict(list)
    found_in: dict[tuple[str, str], list[tuple[Scan, dict[str, Any]]]] = defaultdict(list)
    code_time = {(s.run_id, s.repo): s.code_time for s in scans}

    now = now or datetime.now(UTC)
    read_at = read_at or {}
    undated_for: set[int] = set()  # resolutions a pack that can't be dated says came back
    run_dated: set[str] = set()  # packs dated by when their run was, for want of the code it read

    def pack_seen(q: PackView) -> datetime | None:
        """When the code *q* read was committed (*read_at* for a run with no scan here), None when it can't be told."""
        if at := code_time.get((q.run_id, q.repo)):
            return at
        if q.id in read_at:
            return read_at[q.id]
        if q.detected_at:
            run_dated.add(q.id)
        return q.detected_at

    for s in scans:
        scans_by_repo[s.repo].append(s)
        for f in s.findings:
            found_in[(s.repo, f["path"])].append((s, f))

    resolved: list[tuple[PackView, datetime]] = []
    pending = untraced_n = 0
    untraced = untraced or set()
    reverted = reverted or {}
    unlanded: list[tuple[PackView, datetime]] = []
    # A later pack and the scan finding it was emitted from are one piece of evidence: a pack
    # candidate carries its source finding's scan key too, so using either uses both.
    cands: list[tuple[float, int, tuple[tuple, ...], str, str, datetime, str]] = []

    def pack_keys(q: PackView) -> tuple[tuple, ...]:
        return ("pack", q.id), ("scan", q.repo, q.path, q.title)

    # A wontfix pack dismisses its own id whenever it is the evidence. Its scan key dismisses a later
    # re-report only when this pack was seen after the resolution: an earlier duplicate shares the title
    # and must not turn a real regression into a dispute. One whose code can't be dated goes by when it was detected.
    wontfix_ids = {q.id for q in packs if q.status == "wontfix" and q.is_finding}
    wontfix_scans = [(("scan", q.repo, q.path, q.title), seen)
                     for q in packs if q.status == "wontfix" and q.is_finding
                     and (seen := pack_seen(q) or q.detected_at)]

    for p in packs:
        if not p.is_finding or p.status != "resolved" or not p.path:
            continue
        t = p.resolved_since()
        if t is None:
            continue
        if p.id in untraced and (landed is None or p.id not in landed):
            untraced_n += 1
            continue
        if landed is not None and p.id in landed:
            if (lt := landed[p.id]) is None:
                unlanded.append((p, t))
                continue
            # a scan of the landing commit itself already reads the fix
            t = max(t, lt - timedelta(seconds=1))
        i = len(resolved)
        resolved.append((p, t))
        for q in linked.get(p.id, []):
            if (seen := pack_seen(q)) is None:
                if q.detected_at and q.detected_at > t and _link_holds(p, q):
                    undated_for.add(i)
            elif seen > t and _link_holds(p, q):
                cands.append((2.0, i, pack_keys(q), f"pack {q.id} (recurrence_of)", "link", seen, q.id))
        for q in by_file.get((p.repo, p.path), []):
            when = (seen := pack_seen(q)) or q.detected_at
            if (q.id != p.id and when and when > t and q.run_id != p.run_id
                    and (sc := _match_score(p.title, p.line, q.title, q.line)) > 0):
                if seen is None:
                    undated_for.add(i)
                    continue
                cands.append((sc, i, pack_keys(q), f"pack {q.id}: {q.title[:80]}", "pack", seen, q.id))
        for s, f in found_in.get((p.repo, p.path), []):
            if s.code_time > t and (sc := _match_score(p.title, p.line, f["title"], f["line"])) > 0:
                # the same finding in several later scans is one piece of evidence
                cands.append((sc, i, (("scan", p.repo, f["path"], f["title"]),),
                              f"scan {s.run_id}: {f['title'][:80]}", "scan", s.code_time, ""))
    assigned: dict[int, str] = {}
    source: dict[int, tuple[str, datetime, str]] = {}
    rereport_dismissed: set[int] = set()
    used: dict[tuple, int] = {}  # which resolution each piece of evidence explains

    def dismissed(i: int, keys: tuple[tuple, ...]) -> bool:
        return (any(k[0] == "pack" and k[1] in wontfix_ids for k in keys)
                or any(seen > resolved[i][1] and key in keys for key, seen in wontfix_scans))

    for _sc, i, keys, text, src, seen_at, later in sorted(cands, key=lambda c: -c[0]):
        if i in assigned or any(k in used for k in keys):
            continue
        assigned[i] = text
        source[i] = (src, seen_at, later)
        used.update(dict.fromkeys(keys, i))
        if dismissed(i, keys):
            rereport_dismissed.add(i)
    # The best match says which later pack is the return; the earliest one says when it came back. Evidence that explains
    # another resolution, or was dismissed, says nothing here.
    first_seen = {i: (at, later) for i, (_src, at, later) in source.items()}
    for _sc, i, keys, _text, _src, seen_at, later in cands:
        # of two from the same code, the pack: a person can read it, a scan finding has none to show
        if (i in source and (seen_at, not later) < (first_seen[i][0], not first_seen[i][1])
                and all(used.get(k, i) == i for k in keys) and not dismissed(i, keys)):
            first_seen[i] = seen_at, later

    observed = regressed = disputed = disputed_rereports = reverted_n = 0
    estimated = estimated_regressed = 0  # dated by the file rule: no commit or PR names the pack
    run_dated_n = run_dated_regressed = 0  # the evidence is a pack dated by its run, not by the code it read
    outcomes = outcomes if outcomes is not None else {}
    examples: list[dict[str, Any]] = []
    by_repo: dict[str, dict[str, int]] = defaultdict(lambda: {"observed": 0, "regressed": 0, "disputed": 0,
                                                              "reverted": 0})
    fixes: list[tuple[datetime, datetime | None]] = []  # each observed fix, and when a regression showed
    for i, (p, t) in enumerate(resolved):
        evidence = assigned.get(i, "")
        if not evidence and not any(s.code_time > t for s in scans_by_repo.get(p.repo, [])):
            pending += 1
            continue
        observed += 1
        by_repo[p.repo]["observed"] += 1
        guessed = p.id in untraced
        estimated += guessed
        outcomes[p.id] = "held"
        if not evidence:
            fixes.append((t, None))
            continue
        note = next((str(h.get("note") or "") for h in reversed(p.history) if h.get("status") == "resolved"), "")
        own = bool(_DISPUTE_RE.search(note)) and not note.startswith("validate_patch passed")
        kind = "disputed" if own or i in rereport_dismissed else "regressed"
        if kind == "regressed" and p.id in reverted and source[i][1] >= reverted[p.id]:
            kind = "reverted"
        soft = source[i][2] in run_dated
        run_dated_n += soft
        run_dated_regressed += soft and kind == "regressed"
        disputed_rereports += kind == "disputed" and not own
        outcomes[p.id] = kind
        fixes.append((t, first_seen[i][0] if kind == "regressed" else None))
        if came_back is not None:
            came_back[p.id] = {"kind": kind, "source": source[i][0], "at": source[i][1].isoformat(),
                               "first_at": first_seen[i][0].isoformat(), "first_later": first_seen[i][1],
                               "fixed_at": t.isoformat(), "later": source[i][2]}
        if kind == "disputed":
            disputed += 1
        elif kind == "reverted":
            reverted_n += 1
        else:
            regressed += 1
            estimated_regressed += guessed
        by_repo[p.repo][kind] += 1
        if len(examples) < 50:
            examples.append({"pack_id": p.id, "repo": p.repo, "path": p.path, "title": p.title, "kind": kind,
                             "resolved_at": t.isoformat(), "resolve_note": note[:160], "evidence": evidence})
    return {
        "observed": observed, "regressed": regressed, "disputed": disputed, "pending": pending,
        "reverted": reverted_n, "untraced": untraced_n, "estimated": estimated,
        # on fixes proven to have reached dev only (a commit or PR names them), as #724's follow-up measured
        "rate_traced": _rate(regressed - estimated_regressed, observed - estimated),
        "disputed_rereports": disputed_rereports,
        # came back only on a pack whose code can't be dated: no evidence, so in no rate
        "undated": len(undated_for.difference(assigned)),
        # how much of what came back rests on a later pack dated by its run (pack_seen)
        "run_dated": run_dated_n, "regressed_run_dated": run_dated_regressed,
        "unlanded": len(unlanded),
        "unlanded_by_repo": dict(sorted(Counter(p.repo for p, _ in unlanded).items())),
        "unlanded_oldest": [{"pack_id": p.id, "repo": p.repo, "path": p.path, "resolved_at": t.isoformat()}
                            for p, t in sorted(unlanded, key=lambda x: x[1])[:20]],
        "rate": _rate(regressed, observed),
        "recent": _recent(fixes, now, GATE_DAYS), "recent_30": _recent(fixes, now, TREND_DAYS),
        "dispute_rate": _rate(disputed, observed),
        "by_repo": {r: {**c, "rate": _rate(c["regressed"], c["observed"])} for r, c in sorted(by_repo.items())},
        "examples": examples,
    }


def _resolved_between(packs: list[PackView]) -> dict[tuple[str, str], list[tuple[datetime, PackView]]]:
    out: dict[tuple[str, str], list[tuple[datetime, PackView]]] = defaultdict(list)
    for p in packs:
        for h in p.history:
            if h.get("status") == "resolved" and (t := _parse_ts(h.get("at"))):
                out[(p.repo, p.path)].append((t, p))
    return out


def scan_persistence_metric(scans: list[Scan], packs: list[PackView]) -> dict[str, Any]:
    """How often consecutive scans of a repo report the same finding again."""
    resolved = _resolved_between(packs)
    by_repo: dict[str, list[Scan]] = defaultdict(list)
    for s in scans:
        by_repo[s.repo].append(s)
    total = refound = 0
    pairs = []
    per_repo: dict[str, dict[str, int]] = {}
    for repo, seq in sorted(by_repo.items()):
        r_total = r_refound = 0
        for prev, cur in pairwise(sorted(seq, key=lambda x: x.at)):
            if not prev.findings:
                continue
            p_total = p_refound = 0
            for f in prev.findings:
                fixed = any(prev.at < t <= cur.at and _same_issue(f["title"], f["line"], pk.title, pk.line)
                            for t, pk in resolved.get((repo, f["path"]), []))
                if fixed or not cur.covers(f["path"]):
                    continue
                p_total += 1
                p_refound += any(g["path"] == f["path"] and _same_issue(f["title"], f["line"], g["title"], g["line"])
                                 for g in cur.findings)
            r_total += p_total
            r_refound += p_refound
            pairs.append({"repo": repo, "from": prev.run_id, "to": cur.run_id, "at": cur.at.isoformat(),
                          "findings": p_total, "refound": p_refound, "rate": _rate(p_refound, p_total)})
        if r_total:
            per_repo[repo] = {"findings": r_total, "refound": r_refound, "rate": _rate(r_refound, r_total)}
        total += r_total
        refound += r_refound
    return {"findings": total, "refound": refound, "rate": _rate(refound, total), "by_repo": per_repo,
            # The 60 most recent pairs across repos, not the tail of the alphabetically last repos.
            "pairs": sorted(pairs, key=lambda x: (x["at"], x["repo"]))[-60:]}


def flow_metric(scans: list[Scan]) -> dict[str, Any]:
    """Findings new to / gone from each repo's scan, by ISO week and finding type."""
    weeks: dict[str, dict[str, Counter]] = defaultdict(lambda: {"new": Counter(), "gone": Counter()})
    by_repo: dict[str, list[Scan]] = defaultdict(list)
    for s in scans:
        by_repo[s.repo].append(s)
    for seq in by_repo.values():
        for prev, cur in pairwise(sorted(seq, key=lambda x: x.at)):
            y, w, _ = cur.at.isocalendar()
            wk = f"{y}-W{w:02d}"
            # A file one side didn't review can't show a finding as new or gone.
            new, gone = _pair_delta([f for f in prev.findings if cur.covers(f["path"])],
                                    [f for f in cur.findings if prev.covers(f["path"])])
            for f in new:
                weeks[wk]["new"][f["type"] or "unknown"] += 1
            for f in gone:
                weeks[wk]["gone"][f["type"] or "unknown"] += 1
    return {wk: {"new": dict(c["new"]), "gone": dict(c["gone"])} for wk, c in sorted(weeks.items())}


def _pair_delta(prev: list[dict[str, Any]], cur: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    """(new in cur, gone from prev), exact keys first then rewordings in the same file, greedily."""
    key = lambda f: (f["path"], f["type"], f["title"])
    pk, ck = Counter(map(key, prev)), Counter(map(key, cur))
    new, gone = [], []
    seen: Counter = Counter()
    for f in cur:
        seen[key(f)] += 1
        if seen[key(f)] > pk.get(key(f), 0):
            new.append(f)
    seen = Counter()
    for f in prev:
        seen[key(f)] += 1
        if seen[key(f)] > ck.get(key(f), 0):
            gone.append(f)
    cands = sorted(((reworded_score(n["title"], g["title"], n["line"] + 1, g["line"] + 1), i, j)
                    for i, n in enumerate(new) for j, g in enumerate(gone)
                    if (n["path"], n["type"]) == (g["path"], g["type"])), reverse=True)
    used_n, used_g = set(), set()
    for score, i, j in cands:
        if score > 0 and i not in used_n and j not in used_g:
            used_n.add(i)
            used_g.add(j)
    return ([f for i, f in enumerate(new) if i not in used_n], [f for j, f in enumerate(gone) if j not in used_g])


# ── agent PRs ────────────────────────────────────────────────────────────────

def is_agent_pr(title: str, body: str) -> bool:
    """A merged PR that fixes audit packs: its body names a pack id, or its title is a fix of
    ai-code-auditor findings/packs ("fix: resolve 21 ai-code-auditor findings"). Docs PRs
    about the pack flow and release syncs that merely mention it are not fixes."""
    t = title.strip()
    if re.match(r"(release|docs|chore)\b", t, re.IGNORECASE):
        return False
    if PACK_ID_RE.search(body or ""):
        return True
    return bool(re.match(r"(fix|resolve)", t, re.IGNORECASE) and _AGENT_PR_RE.search(t))


GitLog = Callable[[str, str], list[tuple[str, str, str]]]  # (repo, since_iso) -> [(sha, iso_date, message)]


def mirror_git_log(mirror_paths: dict[str, Path], dev_tips: dict[str, tuple[Path, str]] | None = None) -> GitLog:
    """Commits on the mirror's ``origin/dev`` (else HEAD) since a date: (sha, date, full message). A repo in
    *dev_tips* is read at the dev tip fetched just now instead (a git dir and a commit, ``trust_recompute``): the
    mirror's own ``origin/dev`` is as old as the nightly sync and misses a revert since."""
    def log(repo: str, since: str) -> list[tuple[str, str, str]]:
        fmt = [f"--since={since}", "--format=%H%x1f%cI%x1f%B%x1e"]
        if dev_tips and repo in dev_tips:
            git_dir, sha = dev_tips[repo]
            r = subprocess.run(["git", f"--git-dir={git_dir}", "log", sha, *fmt], capture_output=True,
                               encoding="utf-8", errors="replace", timeout=30, check=False)
            if r.returncode != 0:  # never the mirror's older dev instead: the caller asked for this tip
                raise RuntimeError(r.stderr.strip()[:200])
        else:
            path = mirror_paths.get(repo)
            if not path or not (path / ".git").exists():
                raise FileNotFoundError(f"no mirror for {repo}")
            for ref in ("origin/dev", "HEAD"):
                r = subprocess.run(["git", "log", ref, *fmt],
                                   cwd=path, capture_output=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
                if r.returncode == 0:
                    break
            else:
                raise RuntimeError(r.stderr.strip()[:200])
        out = []
        for rec in r.stdout.split("\x1e"):
            parts = rec.strip("\n").split("\x1f", 2)  # the message may itself hold 0x1f
            if len(parts) == 3:
                out.append((parts[0], parts[1], parts[2]))
        return out
    return log


_REVERT_PREFIX_RE = re.compile(r'revert\w*\s*"?', re.IGNORECASE)


def _revert_depth(subject: str) -> int:
    """How many ``Revert "`` prefixes lead the subject: odd undoes a change, even re-lands it."""
    n = 0
    while m := _REVERT_PREFIX_RE.match(subject):
        n += 1
        subject = subject[m.end():]
    return n


def mature_days() -> int:
    """Days after its merge an agent PR is mature (counts toward a trust rank): the autonomy policy's
    ``mature_days``, else its default when the policy can't be read (autonomy refuses to run on it anyway). A policy
    file the loader refuses (``autonomy.ConfigRefused``) is raised, never read as the default."""
    from auditor import autonomy

    try:
        return autonomy.load_config().mature_days
    except autonomy.ConfigRefused:
        raise
    except ValueError:
        return autonomy.Config().mature_days


def load_landed_commits(output_dir: str | Path) -> list[dict[str, Any]]:
    """PR-free commits landed by Stage 2 of the landing queue (``reports/landed_commits.jsonl``, #2660).

    Decoded strictly: a damaged record refuses the trust refresh rather than drop a commit whose revert would demote
    its agent. Attribution and packs are still derived from the mirror's commit diff and ``validated_changes.jsonl``."""
    path = Path(output_dir) / LANDED_COMMITS_NAME
    try:
        # strict-decode: a damaged landed-commit record must never hide a reverted commit or harm event
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    out: list[dict[str, Any]] = []
    for idx, line in enumerate(raw_text.split("\n"), 1):
        if not line.strip():
            continue
        rec = json.loads(line)
        if not isinstance(rec, dict):
            raise ValueError(f"{path}:{idx}: landed commit row is not a JSON object")
        sha = str(rec.get("commit_sha") or rec.get("merge_sha") or "").strip()
        repo = str(rec.get("repo") or "").strip()
        landed_at = str(rec.get("landed_at") or rec.get("merged_at") or "").strip()
        slug = str(rec.get("slug") or "").strip()
        url = str(rec.get("url") or (f"https://github.com/{slug}/commit/{sha}" if slug and sha else "")).strip()
        if not (sha and repo and landed_at and url):
            raise ValueError(f"{path}:{idx}: landed commit row missing repo, commit_sha, landed_at, or url")
        out.append({
            "kind": "commit",
            "submission_id": str(rec.get("id") or rec.get("submission_id") or ""),
            "commit_sha": sha,
            "merge_sha": sha,
            "commit_shas": [sha],
            "merged_at": landed_at,
            "url": url,
            "repo": repo,
            "slug": slug,
            "number": 0,
            "title": str(rec.get("title") or ""),
            "pack_ids": [str(x) for x in rec.get("pack_ids") or []],
            "claimed_agents": [str(x) for x in rec.get("claimed_agents") or []],
            "trailers": True,
        })
    return out


def classify_followups(pr: dict[str, Any], commits: list[tuple[str, str, str]], *,
                       window_days: int | None = None) -> dict[str, list[str]]:
    """Reverts and fix-forwards of *pr* (a merged PR or a PR-free landed commit) among *commits* after it landed.
    A revert counts whenever it lands (#546): a change reverted a month on still failed. *window_days*, when given,
    bounds only fix-forwards."""
    merged = _parse_ts(pr.get("merged_at"))
    if merged is None:
        return {"reverts": [], "fixes": []}
    end = merged + timedelta(days=window_days) if window_days is not None else datetime.max.replace(tzinfo=UTC)
    pr_shas = {s for s in [pr.get("merge_sha"), pr.get("commit_sha"), *(pr.get("commit_shas") or [])] if s}
    num = int(pr.get("number") or 0)
    slug = str(pr.get("slug") or "")
    ref_re = re.compile(rf"(?<![\w/])(?:{re.escape(slug)})?#{num}\b") if num else None
    sub_id = str(pr.get("submission_id") or "")
    sub_re = re.compile(rf"\b{re.escape(sub_id)}\b") if sub_id else None
    commit_sha = str(pr.get("commit_sha") or "").lower()
    title = str(pr.get("title") or "")
    reverts, fixes = [], []
    for sha, date, msg in commits:
        when = _parse_ts(date)
        if sha in pr_shas or when is None or not (merged < when):
            continue
        first = msg.strip().splitlines()[0] if msg.strip() else ""
        named = bool(ref_re and ref_re.search(msg))
        commit_named = bool(
            (sub_re and sub_re.search(msg))
            or (
                commit_sha
                and any(
                    commit_sha.startswith(tok)
                    for tok in re.findall(r"\b[0-9a-f]{7,40}\b", msg.lower())
                    if not sha.lower().startswith(tok)
                )
            )
        )
        reverted_shas = set(re.findall(r"This reverts commit ([0-9a-f]{7,40})", msg))
        if (any(any(p.startswith(r) for p in pr_shas) for r in reverted_shas)
                or (title and first == f'Revert "{title}"')
                or ((named or commit_named) and _revert_depth(first) % 2 == 1)):  # 'Revert "Revert ..."' re-lands it
            reverts.append(sha)
        elif when <= end and (named or commit_named) and re.match(r"(fix|hotfix|bugfix)\b", first, re.IGNORECASE):
            fixes.append(sha)
    return {"reverts": reverts, "fixes": fixes}


def agent_pr_metric(prs: list[dict[str, Any]], git_log: GitLog | None, *, now: datetime,
                    window_days: int | None = None, rows: list[dict[str, Any]] | None = None,
                    attribution: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Merged agent PRs and their reverts at any time since the merge. A PR is mature *window_days* after its
    merge (:func:`mature_days` by default). *rows*, when given, gets every PR row (the report keeps 100).
    *attribution* is :func:`attribute`'s, by PR url: a PR it doesn't cover is credited to no agent."""
    window_days = mature_days() if window_days is None else window_days
    rows = rows if rows is not None else []
    attribution = attribution or {}
    for pr in prs:
        row = {k: pr.get(k) for k in ("repo", "number", "title", "url", "merged_at")}
        if pr.get("kind") == "commit":
            row["kind"] = "commit"
            row["commit_sha"] = str(pr.get("commit_sha") or pr.get("merge_sha") or "")
            row["submission_id"] = str(pr.get("submission_id") or "")
        row["pack_ids"] = list(pr.get("pack_ids") or [])
        got = attribution.get(str(pr.get("url") or "")) or {}
        row["agent"] = str(got.get("agent") or UNKNOWN_AGENT)
        row["attribution"] = str(got.get("attribution") or UNVERIFIED)
        row["verified"] = row["attribution"] == VERIFIED
        row["attribution_problem"] = str(got.get("problem") or ("" if got else "not attributed"))
        row["claimed_agents"] = claimed_agents(pr)  # display only
        if row["attribution"] == VERIFIED:
            row["verified_packs"] = [str(x) for x in got.get("packs") or []]
        merged = _parse_ts(pr.get("merged_at"))
        row["mature"] = bool(merged and now - merged >= timedelta(days=window_days))
        try:
            commits = git_log(pr["repo"], (merged - timedelta(days=1)).isoformat()) if git_log and merged else None
        except FileNotFoundError as exc:  # no mirror for the repo: expected, the PR is unobserved
            logger.info("no follow-up data for %s#%s: %s", pr.get("repo"), pr.get("number"), exc)
            commits = None
        except Exception as exc:  # anything else leaves the PR unobserved too, with its traceback
            logger.info("no follow-up data for %s#%s: %s", pr.get("repo"), pr.get("number"), exc, exc_info=True)
            commits = None
        if commits is None:
            row["observed"] = False
        else:
            row["observed"] = True
            row.update(classify_followups(pr, commits))
            # each fix-forward with its date and subject: a candidate for harm until a person labels it
            # (auditor/harm_labels.py)
            info = {sha: (date, (msg.strip().splitlines() or [""])[0][:200]) for sha, date, msg in commits}
            row["fix_commits"] = [{"sha": sha, "at": info.get(sha, ("", ""))[0], "subject": info.get(sha, ("", ""))[1]}
                                  for sha in row.get("fixes") or []]
        rows.append(row)
    obs = [r for r in rows if r["observed"]]
    mature = [r for r in obs if r["mature"]]
    rev = [r for r in obs if r.get("reverts")]
    fix = [r for r in obs if r.get("fixes") and not r.get("reverts")]
    by_attr = Counter(str(r.get("attribution")) for r in rows)
    return {
        "merged": len(rows), "observed": len(obs), "mature": len(mature),
        # which attribution each PR got: only ``verified`` ones name an agent in by_scope (module docstring)
        "attribution": {a: by_attr.get(a, 0) for a in ATTRIBUTIONS},
        "verified_mature": sum(1 for r in mature if r.get("attribution") == VERIFIED),
        "reverted": len(rev), "fixed_forward": len(fix),
        "rate": _rate(len(rev), len(obs)),
        "mature_rate": _rate(sum(1 for r in mature if r.get("reverts")), len(mature)),
        "fix_forward_rate": _rate(len(fix), len(obs)),
        "mature_days": window_days,
        "prs": sorted(rows, key=lambda r: str(r.get("merged_at") or ""), reverse=True)[:100],
    }


class MirrorCommits:
    """Commits on a mirror's ``origin/dev`` (else HEAD), with parents, for pack-level attribution."""

    def __init__(self, path: Path):
        self.path = path
        self.ref = ""
        for ref in ("origin/dev", "HEAD"):
            code = self._git("rev-parse", "--verify", "-q", ref).returncode
            if code == 0:
                self.ref = ref
            if code != 1:  # 1: no such ref. Any other failure says nothing about dev, so HEAD can't stand in for it
                break

    def _git(self, *args: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(["git", *args], cwd=self.path, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=60, check=False)
        except subprocess.TimeoutExpired:  # a slow mirror degrades like a missing ref, not a crash
            logger.warning("git %s timed out in %s", args[0] if args else "", self.path)
            return subprocess.CompletedProcess(["git", *args], 124, "", "timeout")

    def commits(self, since: str) -> list[dict[str, Any]] | None:
        """The ref's commits since *since*, or None when they couldn't be read (no ref, git failed or timed out)."""
        if not self.ref:
            return None
        r = self._git("log", self.ref, f"--since={since}", "--format=%H%x1f%P%x1f%cI%x1f%B%x1e")
        if r.returncode != 0:
            return None
        out = []
        for rec in r.stdout.split("\x1e"):
            parts = rec.strip("\n").split("\x1f", 3)  # the message may itself hold 0x1f
            if len(parts) == 4:
                out.append({"sha": parts[0], "parents": parts[1].split(), "date": parts[2], "message": parts[3]})
        return out

    def path_changes(self, since: str) -> Changes:
        """Commits on the ref's first-parent line since ``since``, oldest first, with the files each
        changed against its first parent: when each change reached dev."""
        if not self.ref:
            return []
        # -z: names come NUL-separated and unquoted (no C-quoting of non-ASCII, quotes or newlines)
        r = self._git("log", self.ref, "--first-parent", "--diff-merges=first-parent", f"--since={since}",
                      "-z", "--name-only", "--format=%x1e%cI")
        out: Changes = []
        for rec in r.stdout.split("\x1e") if r.returncode == 0 else []:
            stamp, _, names = rec.partition("\0")
            if when := _parse_ts(stamp.strip()):
                out.append((when, {n for n in names.lstrip("\n").split("\0") if n}))
        return out[::-1]  # git lists the first-parent line newest first

    def merged_by(self, merge: dict[str, Any]) -> list[str]:
        """The commits a merge brought in: reachable from any non-first parent (octopus merges
        too), not from the first."""
        if len(merge["parents"]) < 2:
            return []
        r = self._git("rev-list", *merge["parents"][1:], f"^{merge['parents'][0]}")
        return r.stdout.split() if r.returncode == 0 else []


def pack_commit_metric(commits_by_repo: dict[str, list[dict[str, Any]]], merged_by: Callable[[str, dict], list[str]],
                       *, now: datetime, window_days: int = PACK_REVERT_WINDOW_DAYS) -> dict[str, Any]:
    """Reverts per pack, from ``Pack:`` trailers (#73). A revert of a trailer-bearing commit, or of
    a merge that brought one in, counts against exactly the packs that commit named."""
    from auditor.trailers import pack_ids

    fixes: dict[str, dict[str, Any]] = {}       # pack id -> first fix {repo, sha, at}
    reverted: dict[str, dict[str, Any]] = {}
    commits_seen = 0
    for repo, commits in commits_by_repo.items():
        by_sha = {c["sha"]: c for c in commits}
        for c in commits:
            ids = pack_ids(c["message"])
            if ids and not c["message"].lstrip().lower().startswith("revert"):
                commits_seen += 1
                for i in ids:
                    cand = {"repo": repo, "sha": c["sha"], "at": c["date"]}
                    prev = fixes.get(i)
                    if prev is None:
                        fixes[i] = cand
                    else:
                        cand_ts, prev_ts = _parse_ts(cand["at"]), _parse_ts(prev["at"])
                        if cand_ts is not None and (prev_ts is None or cand_ts < prev_ts):
                            fixes[i] = cand
        reverted_reverts: set[str] = set()
        for c in commits:
            for target in re.findall(r"This reverts commit ([0-9a-f]{7,40})", c["message"]):
                t = next((x for s, x in by_sha.items() if s.startswith(target)), None)
                if t is None:
                    continue
                when, base = _parse_ts(c["date"]), _parse_ts(t["date"])
                if not (when and base and timedelta(0) <= when - base <= timedelta(days=window_days)):
                    continue
                if t["message"].lstrip().lower().startswith("revert"):
                    reverted_reverts.add(t["sha"])
        for c in commits:
            for target in re.findall(r"This reverts commit ([0-9a-f]{7,40})", c["message"]):
                t = next((x for s, x in by_sha.items() if s.startswith(target)), None)
                if t is None:
                    continue
                when, base = _parse_ts(c["date"]), _parse_ts(t["date"])
                if not (when and base and timedelta(0) <= when - base <= timedelta(days=window_days)):
                    continue
                if c["sha"] in reverted_reverts:
                    continue
                members = [t] + [by_sha[s] for s in merged_by(repo, t) if s in by_sha]
                for m in members:
                    if m["message"].lstrip().lower().startswith("revert"):
                        continue  # taking a revert back out restores its fix, whose trailer it may repeat
                    for i in pack_ids(m["message"]):
                        reverted.setdefault(i, {"repo": repo, "revert": c["sha"], "of": t["sha"]})
    mature = [i for i, f in fixes.items() if (at := _parse_ts(f["at"])) and now - at >= timedelta(days=window_days)]
    return {
        "commits": commits_seen,
        "commits_by_mirror": {
            repo: sum(1 for c in commits if pack_ids(c["message"]) and not c["message"].lstrip().lower().startswith("revert"))
            for repo, commits in commits_by_repo.items()
        },
        "packs": len(fixes), "reverted": len(reverted),
        "rate": _rate(len(reverted), len(fixes)),
        "mature": len(mature), "mature_rate": _rate(sum(1 for i in mature if i in reverted), len(mature)),
        "window_days": window_days,
        "reverted_packs": [{"pack": i, **v} for i, v in sorted(reverted.items())][:100],
    }


def mirror_pack_commits(mirror_paths: dict[str, Path], *, since: str) -> tuple[dict[str, list[dict]], Callable]:
    """Each mirror's commits since *since*, and what a merge brought in. A mirror that couldn't be read has no key, which
    :func:`lost_inputs` tells from one read with no commit."""
    mirrors = {r: MirrorCommits(p) for r, p in mirror_paths.items() if (p / ".git").exists()}
    commits = {r: got for r, m in mirrors.items() if (got := m.commits(since)) is not None}
    return commits, lambda repo, c: mirrors[repo].merged_by(c) if repo in mirrors else []


_PR_QUERY = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 50, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {
      number title body url mergedAt baseRefName
      repository { name nameWithOwner }
      mergeCommit { oid }
      commits(first: 100) { nodes { commit { oid message } } }
    } }
  }
}"""


# GitHub search returns at most 1000 results a query and drops the rest without an error. A query starts as one repo
# and month; one that matches more is split by date (``_pr_nodes``).
SEARCH_CAP = 1000
PR_FETCH_START = "2026-10"  # the first month with agent PRs


def _months(start: str, now: datetime) -> list[str]:
    """``merged:`` ranges, one per calendar month from *start* (YYYY-MM) through *now*'s month."""
    y, m = (int(x) for x in start.split("-"))
    out = []
    while (y, m) <= (now.year, now.month):
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        out.append(f"{y:04d}-{m:02d}-01..{(datetime(ny, nm, 1) - timedelta(days=1)).date().isoformat()}")
        y, m = ny, nm
    return out


def _search_page(graphql: Callable[[str, dict[str, Any]], dict[str, Any]], q: str, cursor: str | None, *,
                 tries: int = 3, sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
    """One page of a PR search. A dropped connection is retried twice (2s, then 4s): with a query per repo and
    month, one transient failure must not lose the whole refresh."""
    import time

    for n in range(tries):
        try:
            return graphql(_PR_QUERY, {"q": q, "cursor": cursor}).get("search") or {}
        except OSError:  # urllib's URLError and http.client's disconnects are OSErrors
            if n == tries - 1:
                raise
            (sleep or time.sleep)(2.0 * 2 ** n)
    return {}


class IncompleteSearch(RuntimeError):
    """GitHub has more merged PRs for a search than it would list: a short list must not pass for the whole one."""


def _halves(merged: str) -> tuple[str, str] | None:
    """A ``merged:`` range of days as two ranges, or None for a single day."""
    first, last = (datetime.fromisoformat(d).date() for d in merged.split(".."))
    if first >= last:
        return None
    mid = first + (last - first) // 2
    return f"{first}..{mid}", f"{mid + timedelta(days=1)}..{last}"


def _pr_nodes(graphql: Callable[[str, dict[str, Any]], dict[str, Any]], scope: str, merged: str, terms: str, *,
              max_pages: int) -> Iterator[dict[str, Any]]:
    """Every PR one search matches. A range over :data:`SEARCH_CAP` is split until each part fits. Raises
    :class:`IncompleteSearch` when a single day is over it, when *max_pages* ends before the results do, or when
    GitHub lists fewer PRs than it counted."""
    q, cursor = f"{scope} is:pr is:merged merged:{merged} {terms}", None
    listed, counted = 0, SEARCH_CAP  # the lowest count of any page: a PR merged while we read only raises it
    for _ in range(max_pages):
        data = _search_page(graphql, q, cursor)
        if not data:
            raise IncompleteSearch(f"GitHub search gave no answer: {q}")
        if (count := int(data.get("issueCount") or 0)) > SEARCH_CAP:
            parts = _halves(merged)
            if parts is None:
                raise IncompleteSearch(f"GitHub search matches {count} PRs in one day and lists {SEARCH_CAP}: {q}")
            for part in parts:
                yield from _pr_nodes(graphql, scope, part, terms, max_pages=max_pages)
            return
        nodes = [n for n in data.get("nodes") or [] if n]
        listed, counted = listed + len(nodes), min(counted, count)
        yield from nodes
        info = data.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            if listed < counted:
                raise IncompleteSearch(f"GitHub search matches {counted} PRs and listed {listed}: {q}")
            return
        cursor = info.get("endCursor")
    raise IncompleteSearch(f"more than {max_pages} pages of PRs, the rest not read: {q}")


def fetch_agent_prs(graphql: Callable[[str, dict[str, Any]], dict[str, Any]], owner: str, *,
                    repos: set[str], max_pages: int = 20, start: str = PR_FETCH_START,
                    now: datetime | None = None) -> list[dict[str, Any]]:
    """Merged PRs under *owner* that fix audit packs (see :func:`is_agent_pr`), searched per repo and month, and
    by shorter ranges where a month passes GitHub's 1000-result cap (:func:`_pr_nodes`): a PR left out here is taken
    off its agent's record, harm and all. ``base`` is the branch each merged into: a PR into anything but dev
    didn't ship its fix (``dev_landings`` reads that from ancestry, not from this). *repos* is required, and only
    those repos are searched: an empty set searches none, never every repo under *owner* (#921)."""
    found: dict[str, dict[str, Any]] = {}
    scopes = [f"repo:{owner}/{r}" for r in sorted(repos)]
    if not scopes:
        return []
    searches = [(scope, month, terms)
                for scope in scopes for month in _months(start, now or datetime.now(UTC))
                for terms in ('"ai-code-auditor" in:title,body', '"pack-" in:body')]
    for scope, month, terms in searches:
        for n in _pr_nodes(graphql, scope, month, terms, max_pages=max_pages):
            if not n.get("mergedAt"):
                continue
            repo = (n.get("repository") or {}).get("name") or ""
            if repos is not None and repo not in repos:
                continue
            from auditor.trailers import agents as trailer_agents
            from auditor.trailers import pack_ids as trailer_ids

            msgs = [c["commit"].get("message") or "" for c in ((n.get("commits") or {}).get("nodes") or [])
                    if c and c.get("commit")]
            trailed = sorted({i for m in msgs for i in trailer_ids(m)})
            # Trailers first (#73): a commit that names its packs is an agent fix, whatever the title.
            if not trailed and not is_agent_pr(n.get("title") or "", n.get("body") or ""):
                continue
            found[n["url"]] = {
                "repo": repo, "slug": (n.get("repository") or {}).get("nameWithOwner") or "",
                "number": n.get("number"), "title": n.get("title") or "", "url": n["url"],
                "merged_at": n["mergedAt"], "merge_sha": (n.get("mergeCommit") or {}).get("oid") or "",
                "base": n.get("baseRefName") or "",
                "commit_shas": [c["commit"]["oid"] for c in ((n.get("commits") or {}).get("nodes") or [])
                                if c and c.get("commit")],
                "pack_ids": sorted(set(PACK_ID_RE.findall(n.get("body") or "")) | set(trailed)),
                "trailers": bool(trailed),
                # who says they made it: Agent trailers, else known agents' Co-Authored-By lines. Display
                # only: by_scope credits the server's record (attribute), never this
                "claimed_agents": sorted({a for m in msgs for a in trailer_agents(m)}),
            }
    return sorted(found.values(), key=lambda p: p["merged_at"])


# ── who made a merged PR: the server's record, never a trailer (#546) ────────

# PR row -> its merged diff's fingerprints (merged_fingerprints), None: the mirror can't tell yet
PrFingerprint = Callable[[dict[str, Any]], "dict[str, Any] | None"]


def _git_out(path: Path, *args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=path, capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        logger.warning("git %s timed out in %s", args[0] if args else "", path)
        return None
    # decoded here, not by subprocess: its text mode turns a lone \r inside a line into a line break
    return r.stdout.decode("utf-8", "surrogateescape") if r.returncode == 0 else None


# What `git diff` prints must not depend on the mirror's or the user's config: a/ b/ prefixes, no external or
# textconv driver, renames detected (as GitHub's PR diff and a default `git diff` do).
_DIFF = ("-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "diff", "--no-color", "--no-ext-diff",
         "--no-textconv", "-M", "-U3", "--inter-hunk-context=0")


def merged_diff(path: Path, merge_sha: str, *, binary: bool = False) -> str | None:
    """The diff a merged PR brought into dev, from the mirror at *path*. A merge commit: its second parent (the PR's
    head) against the merge base with its first, which is the diff GitHub showed for the PR. A squash (one parent):
    the commit against its parent. None when the mirror doesn't have the commit yet or it is neither (a root or an
    octopus merge). *binary* writes binary files as ``git diff --binary`` does (a patch git can apply), not as
    GitHub's "Binary files ... differ" line."""
    if not re.fullmatch(r"[0-9a-f]{7,64}", merge_sha or ""):
        return None
    line = _git_out(path, "rev-list", "--parents", "-n", "1", merge_sha, "--")
    parents = line.split()[1:] if line else []
    flags = (*_DIFF, "--binary") if binary else _DIFF
    if len(parents) == 2:
        base = (_git_out(path, "merge-base", parents[0], parents[1]) or "").strip()
        return _git_out(path, *flags, base, parents[1], "--") if base else None
    if len(parents) == 1:
        return _git_out(path, *flags, parents[0], merge_sha, "--")
    return None


def merged_fingerprints(path: Path, merge_sha: str) -> dict[str, Any] | None:
    """What ``merge_trust.run_matches`` compares, for the merged diff: ``fingerprint`` (as GitHub and a plain ``git
    diff`` write it), ``context_fingerprint`` and, when the PR changes a binary file, ``binary_fingerprint`` and ``binary_blobs`` (each binary
    file's blob at the PR's head, from the mirror's own ``git diff --binary`` index lines). A diff whose files can't
    be named gets "" (it matches no run); None as :func:`merged_diff`."""
    from auditor.merge_trust import DiffError, binary_blobs, binary_fingerprint, context_fingerprint, fingerprint

    diff = merged_diff(path, merge_sha)
    if diff is None:
        return None
    try:
        out: dict[str, Any] = {"fingerprint": fingerprint(diff), "context_fingerprint": context_fingerprint(diff)}
    except DiffError:
        return {"fingerprint": ""}
    if "Binary files " in diff:
        full = merged_diff(path, merge_sha, binary=True)
        if full is None:
            return None
        try:
            out["binary_fingerprint"], out["binary_blobs"] = binary_fingerprint(full), binary_blobs(full)
        except DiffError:
            out["binary_fingerprint"] = ""
    return out


def load_attribution(output_dir: str | Path) -> dict[str, dict[str, Any]]:
    """The last refresh's attribution by PR url (``trust_pr_attribution.json``); {} when there is none."""
    try:
        data = json.loads((Path(output_dir) / ATTRIBUTION_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    prs = data.get("prs") if isinstance(data, dict) else None
    return {str(k): v for k, v in prs.items() if isinstance(v, dict)} if isinstance(prs, dict) else {}


def write_attribution(output_dir: str | Path, attribution: dict[str, dict[str, Any]], *, at: str) -> None:
    atomic_write_text(Path(output_dir) / ATTRIBUTION_NAME,
                      json.dumps({"generated_at": at, "note": BY_SCOPE_ATTRIBUTION, "prs": attribution},
                                 indent=1, sort_keys=True))


def mirror_fingerprints(mirrors: dict[str, Path], cache: dict[str, dict[str, Any]] | None = None) -> PrFingerprint:
    """A PR's merged-diff fingerprints from its repo's mirror (:func:`merged_fingerprints`), taken from *cache* when
    it holds them for the same merge commit: a merge commit's diff never changes, so each is read once."""
    cache = cache or {}

    def fp(pr: dict[str, Any]) -> dict[str, Any] | None:
        sha = str(pr.get("merge_sha") or "")
        hit = cache.get(str(pr.get("url") or "")) or {}
        # "merged" held the fingerprints before the key was named for what it holds (``attribute``): a cache written
        # then is still read, one merge commit's diff never changing
        got = hit.get("fingerprint", hit.get("merged"))
        kept: dict[str, Any] | None = None
        if sha and hit.get("merge_sha") == sha and isinstance(got, dict) and isinstance(got.get("fingerprint"), str):
            kept = dict(got)
            if "context_fingerprint" in got or not got["fingerprint"]:
                return kept
            # kept before context_fingerprint was: read it again, or use it as it is when the mirror can't say
        path = mirrors.get(str(pr.get("repo") or ""))
        if not sha or path is None or not (path / ".git").exists():
            return kept
        return merged_fingerprints(path, sha) or kept
    return fp


def load_validated(output_dir: str | Path) -> tuple[dict[tuple[str, str], list[dict[str, Any]]], datetime | None]:
    """validate_patch's record (``merge_trust.RECORD_NAME``) by ``(repo, fingerprint)`` and, for a run with a binary
    file, by ``(repo, binary_fingerprint)`` too, and when it began. Read once, not once per PR; which runs match is
    still ``merge_trust.run_matches``'s call."""
    from auditor.merge_trust import RECORD_NAME

    out: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    began: datetime | None = None
    try:
        # strict-decode: judged as merge_trust.matching judges it, so a damaged record verifies nothing
        lines = (Path(output_dir) / RECORD_NAME).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):  # no record: nothing is verified, everything is before it
        return {}, None
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("repo") or not rec.get("fingerprint"):
            continue
        out[(str(rec["repo"]), str(rec["fingerprint"]))].append(rec)
        if rec.get("binary_fingerprint") and str(rec["binary_fingerprint"]) != str(rec["fingerprint"]):
            out[(str(rec["repo"]), str(rec["binary_fingerprint"]))].append(rec)
        if (at := _parse_ts(rec.get("at"))) and (began is None or at < began):
            began = at
    return dict(out), began


def run_matches(rec: dict[str, Any], fp: str, cfp: str, bfp: str = "", blobs: dict[str, str] | None = None) -> bool:
    """``merge_trust.run_matches``: one matching rule for decide and the scope metrics, except that a run recorded
    before ``context_fingerprint`` was kept still counts here: it credits work already merged, and decide refuses it."""
    from auditor.merge_trust import run_matches as rule

    if "context_fingerprint" not in rec:
        rec, cfp = {**rec, "context_fingerprint": "not kept"}, "not kept"
    return rule(rec, fp, cfp, bfp, blobs)


def credited_agent(runs: list[dict[str, Any]]) -> tuple[str, str]:
    """``(agent, problem)`` for the validate_patch runs on one diff: ``merge_trust.credited_agent``, the rule
    ``/audit/autonomy/decide`` applies, so trust is earned and spent on one record."""
    from auditor.merge_trust import credited_agent as rule

    return rule(runs)


def attribute(prs: list[dict[str, Any]], records: dict[tuple[str, str], list[dict[str, Any]]],
              began: datetime | None, fingerprint_of: PrFingerprint) -> dict[str, dict[str, Any]]:
    """``{url: {agent, attribution, problem, claimed_agents, merge_sha, merged, fingerprint}}`` for each merged PR
    (see the module docstring). ``merged`` is when the PR merged (None when its ``merged_at`` can't be read) and
    ``fingerprint`` is the merged diff's fingerprints (:func:`merged_fingerprints`, None while the mirror doesn't have
    the merge commit): the two are separate keys, on every row whatever its attribution. Only runs recorded no later
    than the merge count: a run on a merged diff can't have made it. ``agent`` is "unknown" unless ``attribution`` is
    ``verified``."""
    out: dict[str, dict[str, Any]] = {}
    for pr in prs:
        url, merged = str(pr.get("url") or ""), _parse_ts(pr.get("merged_at"))
        if not url:
            continue
        got: dict[str, Any] = {"agent": UNKNOWN_AGENT, "claimed_agents": claimed_agents(pr),
                               "merge_sha": str(pr.get("merge_sha") or ""), "fingerprint": None,
                               "merged": merged.isoformat(timespec="seconds") if merged else None}
        out[url] = got
        if merged is None:  # a merged PR with no readable merge time can't be dated against the record
            got["attribution"] = UNVERIFIED
            got["problem"] = "the PR has no readable merged_at, so its merge can't be dated against validate_patch"
            continue
        if began is None or merged < began:
            got["attribution"] = BEFORE_RECORD
            got["problem"] = "merged before validate_patch recorded who validated a diff: only its trailers say"
            continue
        fps = fingerprint_of(pr)
        if fps is None:
            got["attribution"], got["problem"] = PENDING, "the mirror doesn't have the merge commit yet"
            continue
        got["fingerprint"] = fps
        repo = str(pr.get("repo") or "")
        fp, bfp = str(fps.get("fingerprint") or ""), str(fps.get("binary_fingerprint") or "")
        blobs = fps.get("binary_blobs")
        if "binary_fingerprint" in fps and not (bfp and blobs):  # a binary file nothing can show the bytes of
            got["attribution"] = UNVERIFIED
            got["problem"] = "the PR changes a binary file whose content the mirror's diff can't pin to a blob"
            continue
        runs = [r for r in records.get((repo, bfp or fp), []) if (bfp or fp)
                and run_matches(r, fp, str(fps.get("context_fingerprint") or ""), bfp, blobs if isinstance(blobs, dict) else None)
                and (at := _parse_ts(r.get("at"))) is not None and at <= merged]
        # as decide reads them: a run kept without its context counts only where no run with one matches
        runs = [r for r in runs if "context_fingerprint" in r] or runs
        if not runs:
            got["attribution"] = UNVERIFIED
            got["problem"] = "no validate_patch run that resolved a pack matches the merged diff's fingerprint"
            continue
        agent, problem = credited_agent(runs)
        got["attribution"] = VERIFIED if agent else UNVERIFIED
        got["agent"], got["problem"] = agent or UNKNOWN_AGENT, problem
        # the packs the runs resolved, as derive takes them: a verified PR's scopes are these, not its Pack: trailers
        got["packs"] = list(dict.fromkeys(str(p["id"]) for r in runs for p in r.get("packs") or []
                                          if isinstance(p, dict) and p.get("id")))
    return out


def attribute_prs(output_dir: str | Path, prs: list[dict[str, Any]] | None,
                  mirrors: dict[str, Path]) -> dict[str, dict[str, Any]]:
    """:func:`attribute` for the cached PR list against the live record, reusing the last refresh's fingerprints."""
    if not prs:
        return {}
    records, began = load_validated(output_dir)
    return attribute(prs, records, began, mirror_fingerprints(mirrors, load_attribution(output_dir)))


# ── report ───────────────────────────────────────────────────────────────────

SCOPE_WINDOW_PRS = 20  # the trust-gated autonomy window (#61)


def scope_key(repo: str, finding_class: str, agent: str = "") -> str:
    """``repo/class/agent``: trust is measured per agent (#61), so one agent's record never
    promotes or demotes another's.

    An empty *finding_class* (``finding_class.UNCLASSIFIED``, "" — no class) keeps its segment empty
    (``repo//agent``): "" is not a class name, so an unclassified pack never shares a scope with a class
    that is literally called ``unclassified``."""
    from auditor.trailers import UNKNOWN_AGENT

    return f"{repo}/{finding_class}/{agent or UNKNOWN_AGENT}"


def claimed_agents(pr: dict[str, Any]) -> list[str]:
    """The agents a PR's trailers name, as canonical ids (``trailers.parse_agent``): display only. A cache row
    written before the key was renamed keeps them under ``agents``."""
    from auditor.trailers import parse_agent

    raw = pr.get("claimed_agents") if "claimed_agents" in pr else pr.get("agents")
    return list(dict.fromkeys(a for v in raw or [] if (a := parse_agent(str(v)))))


def scoped_packs(row: dict[str, Any]) -> list[str]:
    """The packs a PR row counts for in ``by_scope``: for a verified PR, those the validate_patch runs on its diff
    resolved (``merge_trust.derive``'s packs); otherwise the ids its body and ``Pack:`` trailers name, which only
    ever reach an ``unknown`` scope."""
    if credited(row) != UNKNOWN_AGENT:
        return list(row.get("verified_packs") or [])
    return list(row.get("pack_ids") or [])


def credited(row: dict[str, Any]) -> str:
    """The agent a PR row counts for in ``by_scope``: its server-verified agent, else ``unknown``. Never a
    trailer, whatever else the row holds."""
    from auditor.trailers import parse_agent

    if row.get("attribution") != VERIFIED:
        return UNKNOWN_AGENT
    return parse_agent(str(row.get("agent") or "")) or UNKNOWN_AGENT


def _latest_events(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Each pack's latest resolution by ``at``, not its last row in *events*. Callers do not pre-sort:
    ``resolution_events`` follows history order, and a store may group by pack or insert newest first.
    Untimed rows sort first so a timed one wins; equal stamps keep input order (stable sort)."""
    untimed = datetime.min.replace(tzinfo=UTC)
    return {e["pack_id"]: e for e in sorted(events, key=lambda e: _parse_ts(e.get("at")) or untimed)}


def scope_metric(packs: list[PackView], events: list[dict[str, Any]], outcomes: dict[str, str],
                 pr_rows: list[dict[str, Any]], *, window: int = SCOPE_WINDOW_PRS) -> dict[str, Any]:
    """The trust metrics per (repo, finding class, agent): what trust-gated autonomy (#61) promotes on.

    A scope's window is its last *window* mature, observed PRs by that agent (a PR fixing packs
    of several classes counts in each). The agent is :func:`credited`: the server's record, or ``unknown``; the
    window's PRs are counted by ``attribution``. Over the window's packs: ``reverted`` PRs, ``regressed``
    resolutions (of those a later scan observed), ``no_tests`` resolutions (lint only), and
    ``unproven`` packs: resolved without validate_patch evidence, or on a waiver."""
    by_id = {p.id: p for p in packs}
    last_event = _latest_events(events)
    scoped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pr_rows:
        if not (r.get("mature") and r.get("observed")):
            continue
        agent = credited(r)
        keys = {scope_key(p.repo, p.finding_class, agent) for pid in scoped_packs(r) if (p := by_id.get(pid))}
        for k in keys:
            scoped[k].append(r)
    out: dict[str, Any] = {}
    for key, rows in sorted(scoped.items()):
        rows = sorted(rows, key=lambda r: str(r.get("merged_at") or ""), reverse=True)[:window]
        repo_class = key.rsplit("/", 1)[0]
        pids = sorted({pid for r in rows for pid in scoped_packs(r)
                       if (p := by_id.get(pid)) and scope_key(p.repo, p.finding_class).rsplit("/", 1)[0] == repo_class})
        evs = [last_event[pid] for pid in pids if pid in last_event]
        observed = [pid for pid in pids if pid in outcomes]
        reverted = sum(1 for r in rows if r.get("reverts"))
        regressed = sum(1 for pid in observed if outcomes[pid] == "regressed")
        no_tests = sum(1 for e in evs if _no_tests(e))
        unproven = sum(1 for pid in pids if pid not in last_event or last_event[pid]["evidence"] in ("", "waiver"))
        attr = Counter(str(r.get("attribution") or UNVERIFIED) for r in rows)
        out[key] = {
            "attribution": {a: attr[a] for a in ATTRIBUTIONS if attr[a]},
            "prs": len(rows), "packs": len(pids), "oldest_merged_at": rows[-1].get("merged_at"),
            "reverted": reverted, "revert_rate": _rate(reverted, len(rows)),
            "observed": len(observed), "regressed": regressed, "recurrence_rate": _rate(regressed, len(observed)),
            "no_tests": no_tests, "false_resolve_rate": _rate(no_tests, len(evs)),
            "unproven": unproven,
        }
    return out


def unit_key(agent: str, tier: str) -> str:
    """``agent/tier``: the trust unit autonomy ranks (#546, ``autonomy.unit_key``)."""
    from auditor.autonomy import unit_key as key

    return key(agent, tier)


def _unproven(pid: str, last_event: dict[str, dict[str, Any]]) -> bool:
    """Resolved without validate_patch evidence: no resolution under the evidence bar, a waiver, or lint only."""
    e = last_event.get(pid)
    return e is None or e["evidence"] in ("", "waiver") or _no_tests(e)


def _new_prior() -> dict[str, Any]:
    return {"prs": 0, "reverted": 0, "fixed_forward": 0, "packs": 0, "by": "trailer", "attributions": Counter(),
            "came_back": {"any": 0, "linked": 0, "linked_undisputed": 0}}


def unit_metric(packs: list[PackView], events: list[dict[str, Any]], came_back: dict[str, dict[str, Any]],
                pr_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Every merged agent PR's facts per trust unit, (agent, risk tier), oldest first: what ``autonomy`` computes
    ranks from (#546). The agent is :func:`credited` (the server's record, else ``unknown``); the packs are
    :func:`scoped_packs`; the tier is the highest of those packs' (``risk.highest``, an unknown pack or severity
    counting as HIGH). Per PR: ``reverts`` and ``fixes`` over its whole life, the packs that ``came_back`` (with
    the evidence's kind, source and time) and the ``unproven`` ones. ``by_repo`` and ``by_class`` count the
    unit's PRs and packs for display: they gate nothing.

    Per PR also: each pack's own tier (``pack_tiers``, for the per-tier effectiveness rate and for "every tier
    present") and each fix-forward (``fix_commits``, a harm candidate). A PR the server didn't verify goes to the
    ``unknown`` unit and also, by its single trailer-named agent, to that agent's unit's ``prior``: shown, labelled,
    never added in."""
    from auditor import risk

    by_id = {p.id: p for p in packs}
    last_event = _latest_events(events)
    units: dict[str, dict[str, Any]] = {}

    def tier_of(pid: str) -> str:
        return risk.tier_of(by_id[pid].severity) if pid in by_id else risk.UNKNOWN_SEVERITY_TIER

    for r in sorted(pr_rows, key=lambda r: str(r.get("merged_at") or "")):
        agent, pids = credited(r), scoped_packs(r)
        tier = risk.highest(tier_of(pid) for pid in pids) or risk.UNKNOWN_SEVERITY_TIER
        classes = sorted({by_id[pid].finding_class or "unclassified" for pid in pids if pid in by_id})
        u = units.setdefault(unit_key(agent, tier), {"agent": agent, "tier": tier, "prs": [],
                                                    "by_repo": Counter(), "by_class": Counter()})
        u["by_repo"][str(r.get("repo") or "")] += 1
        for c in classes:
            u["by_class"][c] += 1
        u["prs"].append({
            "url": r.get("url"), "repo": r.get("repo"), "number": r.get("number"), "merged_at": r.get("merged_at"),
            **({"kind": "commit", "commit_sha": r.get("commit_sha") or "", "submission_id": r.get("submission_id") or ""}
               if r.get("kind") == "commit" else {}),
            "attribution": r.get("attribution"), "observed": bool(r.get("observed")), "packs": pids,
            "classes": classes, "reverts": list(r.get("reverts") or []), "fixes": list(r.get("fixes") or []),
            "came_back": [{**came_back[pid], "pack": pid} for pid in pids if pid in came_back],
            "unproven": [pid for pid in pids if _unproven(pid, last_event)],
            "pack_tiers": {pid: tier_of(pid) for pid in pids},
            "fix_commits": list(r.get("fix_commits") or []),
        })
        claimed = list(r.get("claimed_agents") or [])
        if agent == UNKNOWN_AGENT and len(claimed) == 1:  # the before-records prior, by trailer: never added in
            pv = units.setdefault(unit_key(claimed[0], tier), {"agent": claimed[0], "tier": tier, "prs": [],
                                                               "by_repo": Counter(), "by_class": Counter()})
            pr_ = pv.setdefault("prior", _new_prior())
            pr_["prs"] += 1
            pr_["reverted"] += bool(r.get("reverts"))
            pr_["fixed_forward"] += bool(r.get("fixes"))
            pr_["attributions"][str(r.get("attribution"))] += 1
            back = {pid for pid in pids if pid in came_back}
            for pid in pids:  # the per-pack rate in each pack's own tier, as effectiveness counts it
                if _unproven(pid, last_event):
                    continue
                pt = units.setdefault(unit_key(claimed[0], tier_of(pid)), {
                    "agent": claimed[0], "tier": tier_of(pid), "prs": [], "by_repo": Counter(), "by_class": Counter()})
                pp = pt.setdefault("prior", _new_prior())
                pp["packs"] += 1
                if pid in back:
                    c = came_back[pid]
                    pp["came_back"]["any"] += c.get("kind") == "regressed"
                    pp["came_back"]["linked"] += c.get("source") == "link"
                    pp["came_back"]["linked_undisputed"] += c.get("source") == "link" and c.get("kind") == "regressed"
    return {k: {**u, "by_repo": dict(u["by_repo"]), "by_class": dict(u["by_class"]),
                **({"prior": {**u["prior"], "attributions": dict(u["prior"]["attributions"])}} if "prior" in u else {})}
            for k, u in sorted(units.items())}


INTRODUCED_DAYS = 7
_MEDIUM_PLUS = ("CRITICAL", "HIGH", "MEDIUM")


def load_merge_audits(output_dir: str | Path) -> list[dict[str, Any]]:
    """The merge hook's ``merge_audits.jsonl`` rows; a missing file is none, a bad line is skipped."""
    from auditor.textio import read_text_lenient

    rows: list[dict[str, Any]] = []
    for ln in read_text_lenient(Path(output_dir) / "merge_audits.jsonl", default="").splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def introduced_metric(rows: list[dict[str, Any]], *, now: datetime,
                      days: int = INTRODUCED_DAYS) -> dict[str, Any]:
    """Findings each audited merge brought in (#617): ``introduced`` on added lines vs ``pre_existing``.

    ``medium_plus_per_merge`` is the number that should fall. A refresh can cover several merges the debounce
    coalesced, so per refresh is an upper bound on per merge."""
    since = now - timedelta(days=days)
    window = [r for r in rows if (t := _parse_ts(r.get("at"))) is not None and t >= since]
    by_sev: Counter[str] = Counter()
    origin: Counter[str] = Counter()
    by_repo: Counter[str] = Counter()
    report_rows = 0  # pre-existing findings kept as report rows, not packs (merge_hook.becomes_pack)
    for r in window:
        report_rows += int(r.get("pre_existing_report_rows") or 0)
        for k, v in (r.get("findings_by_origin") or {}).items():
            origin[str(k)] += int(v or 0)
        for k, v in (r.get("introduced_by_severity") or {}).items():
            by_sev[str(k).upper()] += int(v or 0)
            if str(k).upper() in _MEDIUM_PLUS:
                by_repo[str(r.get("repo") or "")] += int(v or 0)
    medium_plus = sum(by_sev[s] for s in _MEDIUM_PLUS)
    merges = len(window)
    return {
        "days": days,
        "merges": merges,
        "introduced": origin.get("introduced", 0),
        "pre_existing": origin.get("pre_existing", 0),
        "pre_existing_report_rows": report_rows,
        "introduced_by_severity": dict(by_sev),
        "introduced_medium_plus": medium_plus,
        "medium_plus_per_merge": round(medium_plus / merges, 3) if merges else None,
        "medium_plus_by_repo": dict(by_repo.most_common()),
    }


NOT_AGENT = "not_agent"
MIN_PRS_PER_AGENT = 10  # below it a side's per-PR rate is noise: counts only, no rate


def introduced_by_agent(rows: list[dict[str, Any]], pr_rows: list[dict[str, Any]], *, now: datetime,
                        days: int = INTRODUCED_DAYS) -> dict[str, Any]:
    """Introduced findings per merged PR, by credited agent (#675), from refreshes that recorded ``prs``.

    A PR counts once even when two refreshes covered it. The agent is the PR row's (``verified`` names one,
    anything else is ``unknown``); a PR with no agent row is :data:`NOT_AGENT`. Findings whose line no PR in the
    range wrote are ``unattributed``, never spread over the PRs. Below :data:`MIN_PRS_PER_AGENT` PRs an
    agent's ``medium_plus_per_pr`` is None."""
    since = now - timedelta(days=days)
    window = [r for r in rows if (t := _parse_ts(r.get("at"))) is not None and t >= since]
    split = [r for r in window if isinstance(r.get("prs"), list)]

    def credited_name(r: dict[str, Any]) -> str:
        # ``verified`` is the flag; rows built before it existed store the same fact as attribution.
        if "verified" in r:
            ok = bool(r.get("verified"))
        else:
            ok = r.get("attribution") == VERIFIED
        return str(r.get("agent") or UNKNOWN_AGENT) if ok else UNKNOWN_AGENT

    agent_of = {(str(r.get("repo") or ""), int(r["number"])): credited_name(r)
                for r in pr_rows if str(r.get("number") or "").isdigit()}
    seen: set[tuple[str, int]] = set()
    per: dict[str, dict[str, Any]] = defaultdict(lambda: {"prs": 0, "by_severity": Counter()})
    unattributed = 0
    for r in split:
        repo = str(r.get("repo") or "")
        unattributed += int(r.get("introduced_unattributed") or 0)
        found = r.get("introduced_by_pr") or {}
        for n in r["prs"]:
            if not str(n).isdigit() or (repo, int(n)) in seen:
                continue
            seen.add((repo, int(n)))
            side = per[agent_of.get((repo, int(n)), NOT_AGENT)]
            side["prs"] += 1
            for sev, c in (found.get(str(n)) or {}).items():
                side["by_severity"][str(sev).upper()] += int(c or 0)
    agents = {}
    for name, side in sorted(per.items()):
        mp = sum(side["by_severity"][s] for s in _MEDIUM_PLUS)
        agents[name] = {"prs": side["prs"], "introduced_by_severity": dict(side["by_severity"]),
                        "introduced_medium_plus": mp,
                        "medium_plus_per_pr": round(mp / side["prs"], 3) if side["prs"] >= MIN_PRS_PER_AGENT else None}
    return {"refreshes_split": len(split), "refreshes_unsplit": len(window) - len(split),
            "unattributed": unattributed, "min_prs": MIN_PRS_PER_AGENT, "agents": agents}


def compute(packs: list[PackView], scans: list[Scan], prs: list[dict[str, Any]] | None,
            git_log: GitLog | None, *, now: datetime | None = None,
            pack_commits: dict[str, Any] | None = None,
            landed: dict[str, datetime | None] | Landings | None = None,
            outcome_labels: dict[str, str] | None = None,
            outcome_items: list[dict[str, Any]] | None = None,
            fidelity_labels: dict[str, str] | None = None,
            attribution: dict[str, dict[str, Any]] | None = None,
            merge_audits: list[dict[str, Any]] | None = None,
            came_back_out: dict[str, dict[str, Any]] | None = None,
            pr_fixes: dict[str, Any] | None = None,
            read_at: dict[str, datetime | None] | None = None,
            landed_commits: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The report. *attribution* is :func:`attribute`'s by PR/commit url; without it every change is ``unknown``.
    *merge_audits* is :func:`load_merge_audits`'s rows; without them ``introduced`` counts no merges.
    *came_back_out* gets :func:`recurrence_metric`'s *came_back*. *pr_fixes* is :func:`auditor.pr_fixes.trust`'s block.
    *read_at* is :func:`review_read_times`'s. *landed_commits* are Stage 2 PR-free commits (#2660)."""
    from auditor import outcome_causes, repro_fidelity, runtime_unchecked

    now = now or datetime.now(UTC)
    events = resolution_events(packs)
    outcomes: dict[str, str] = {}
    came_back: dict[str, dict[str, Any]] = came_back_out if came_back_out is not None else {}
    lands = landed if isinstance(landed, Landings) else Landings(landed=dict(landed or {}))  # {} is no landing data
    recurrence = recurrence_metric(packs, scans, lands.landed, outcomes=outcomes, came_back=came_back,
                                   untraced=lands.untraced, reverted=lands.reverted, read_at=read_at, now=now)
    pr_rows: list[dict[str, Any]] = []
    prs_metric = (agent_pr_metric([p for p in prs if p.get("trailers")
                                   or is_agent_pr(p.get("title") or "", " ".join(p.get("pack_ids") or []))],
                                  git_log, now=now, rows=pr_rows, attribution=attribution)
                  if prs is not None else None)
    commit_rows: list[dict[str, Any]] = []
    commits_metric = None
    if landed_commits is not None:
        raw_cm = agent_pr_metric(landed_commits, git_log, now=now, rows=commit_rows, attribution=attribution)
        commits_metric = {
            "landed": raw_cm["merged"],
            "observed": raw_cm["observed"],
            "mature": raw_cm["mature"],
            "attribution": raw_cm["attribution"],
            "verified_mature": raw_cm["verified_mature"],
            "reverted": raw_cm["reverted"],
            "fixed_forward": raw_cm["fixed_forward"],
            "rate": raw_cm["rate"],
            "mature_rate": raw_cm["mature_rate"],
            "fix_forward_rate": raw_cm["fix_forward_rate"],
            "mature_days": raw_cm["mature_days"],
            "commits": raw_cm["prs"],
        }
    change_rows = [*pr_rows, *commit_rows]
    report = {
        "generated_at": now.isoformat(),
        "false_resolve": false_resolve_metric(events, now=now),
        "reopen": reopen_metric(packs),
        "recurrence": recurrence,
        "scan_persistence": scan_persistence_metric(scans, packs),
        "gc": gc_metric(packs),
        "pack_commits": pack_commits,
        "agent_prs": prs_metric,
        "landed_commits": commits_metric,
        "by_scope": scope_metric(packs, events, outcomes, change_rows),
        "by_scope_attribution": BY_SCOPE_ATTRIBUTION,
        "by_unit": unit_metric(packs, events, came_back, change_rows),
        "flow": flow_metric(scans),
        "introduced": {**introduced_metric(merge_audits or [], now=now),
                       "by_agent": introduced_by_agent(merge_audits or [], pr_rows, now=now)},
        # why packs end unverified or waived (#165): a report, outside the headline and every gate
        "outcome_causes": outcome_causes.report(packs, labels=outcome_labels, items_out=outcome_items),
        # whether repro tests exercise the bug their pack describes (#251): hand labels, outside every gate
        "repro_fidelity": repro_fidelity.report(packs, labels=fidelity_labels),
        # waived because the behaviour needs the running system (#252): a report, outside the headline and every gate
        "runtime_unchecked": runtime_unchecked.report(packs),
        # whether sessions on blocked agent PRs unblocked them, per agent: a report, outside every rank and gate
        "pr_fixes": pr_fixes,
        "inputs": {
            "packs": len(packs), "finding_packs": sum(p.is_finding for p in packs),
            "status_counts": dict(Counter(p.status for p in packs)),
            "open_finding_packs": sum(1 for p in packs if p.is_finding and p.status == "open" and not p.duplicate_of),
            "scans": len(scans), "runs": len({s.run_id for s in scans}),
            "first_scan": scans[0].at.isoformat() if scans else None,
            "prs_cached": prs is not None,
        },
    }
    report["headline"] = headline(report)
    return report


def headline(report: dict[str, Any]) -> dict[str, Any]:
    prs = report.get("agent_prs") or {}
    return {
        "at": report["generated_at"],
        "false_resolve_rate": report["false_resolve"]["rate"],
        "false_resolve_rate_since_bar": report["false_resolve"].get("rate_since_bar"),
        "false_resolve_rate_window": (report["false_resolve"].get("window") or {}).get("rate"),
        "reopen_rate": report["reopen"]["rate"],
        "recurrence_rate": report["recurrence"]["rate"],
        "recurrence_observed": report["recurrence"]["observed"],
        "unlanded_fixes": report["recurrence"].get("unlanded"),
        "dispute_rate": report["recurrence"]["dispute_rate"],
        "waiver_rate": report["false_resolve"]["waiver_rate"],
        "gc_closed": report["gc"]["closed"],
        "gc_reopen_rate": report["gc"]["rate"],
        "unverified_packs": report["inputs"]["status_counts"].get("unverified", 0),
        "scan_persistence": report["scan_persistence"]["rate"],
        "revert_rate": prs.get("rate"),
        "agent_prs": prs.get("merged"),
        # #546: the share of mature agent PRs whose agent the server verified (what by_scope can credit)
        "verified_agent_prs": (prs.get("attribution") or {}).get(VERIFIED),
        "verified_mature_share": _rate(prs["verified_mature"], prs["mature"]) if "verified_mature" in prs else None,
        "pack_revert_rate": (report.get("pack_commits") or {}).get("rate"),
        "trailer_packs": (report.get("pack_commits") or {}).get("packs"),
        "open_finding_packs": report["inputs"].get("open_finding_packs"),
        "introduced_medium_plus_per_merge": (report.get("introduced") or {}).get("medium_plus_per_merge"),
        "pr_fix_cleared_rate": (report.get("pr_fixes") or {}).get("cleared_rate"),
        "pr_fixes_judged": (report.get("pr_fixes") or {}).get("judged"),
    }


def prs_cache_fetched_at(output_dir: str | Path) -> str | None:
    """When the cached agent PR list was fetched from GitHub (``fetched_at``), or None when it doesn't say."""
    try:
        data = json.loads((Path(output_dir) / PRS_CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    at = data.get("fetched_at") if isinstance(data, dict) else None
    return str(at) if at else None


def load_prs_cache(output_dir: str | Path) -> list[dict[str, Any]] | None:
    try:
        data = json.loads((Path(output_dir) / PRS_CACHE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data.get("prs") if isinstance(data, dict) else None


def refresh_prs(output_dir: str | Path, *, owner: str = "smk762", token: str = "",
                mirrors_path: str | Path | None = None) -> list[dict[str, Any]]:
    from auditor.merge_poll import github_token
    from auditor.pr_intel import github_graphql

    tok = token or github_token()
    if not tok:
        raise RuntimeError("GITHUB_TOKEN (or GH_TOKEN) is required to list agent PRs")
    repos = suite_repos(mirrors_path)  # raises: an unreadable config must not widen the fetch to every repo (#921)
    prs = fetch_agent_prs(github_graphql(tok), owner, repos=repos)
    path = Path(output_dir) / PRS_CACHE_NAME
    atomic_write_text(path, json.dumps({"fetched_at": datetime.now(UTC).isoformat(), "prs": prs}, indent=1))
    return prs


def build(output_dir: str | Path, *, session=None, refresh_github: bool = False,
          mirrors_path: str | Path | None = None, now: datetime | None = None,
          outcome_items: list[dict[str, Any]] | None = None,
          fidelity_items: list[dict[str, Any]] | None = None,
          packs_out: list[PackView] | None = None,
          packs_hook: Callable[[list[PackView]], list[PackView]] | None = None,
          attribution_out: dict[str, dict[str, Any]] | None = None,
          came_back_out: dict[str, dict[str, Any]] | None = None,
          dev_tips: dict[str, tuple[Path, str]] | None = None) -> dict[str, Any]:
    """The trust report. *dev_tips* are dev tips fetched just now, read for reverts in place of the mirror's
    (:func:`mirror_git_log`). *packs_hook* rewrites the loaded packs first: a what-if (``recurrence_labels.what_if``,
    #334) builds the report as if some links existed, and never writes it. *attribution_out* gets each PR's
    attribution (:func:`attribute_prs`), for the caller to keep; *came_back_out*, each pack that came back (:func:`compute`)."""
    out = Path(output_dir)
    packs = load_packs(out)
    if packs_hook is not None:
        packs = packs_hook(packs)
    if packs_out is not None:  # the work page's trend reads the same load (auditor/work.py)
        packs_out.extend(packs)
    if session is None:
        from auditor import ui

        with ui._db_session() as s:
            scans = load_scans(s)
    else:
        scans = load_scans(session)
    prs = load_prs_cache(out)
    if refresh_github:
        try:
            prs = refresh_prs(out, mirrors_path=mirrors_path)
        except Exception as exc:  # keep the cached list, say why
            logger.warning("agent PR refresh failed, using cache: %s", exc, exc_info=True)
    landed_commits = load_landed_commits(out)
    all_attributed = [*(prs or []), *landed_commits]
    paths = mirror_paths(mirrors_path)
    try:
        attribution = attribute_prs(out, all_attributed, paths)
    except Exception as exc:  # noqa: BLE001 — without it every PR is unknown: nothing is credited, nothing promoted
        logger.warning("PR attribution failed, every PR is unknown: %s", exc)
        attribution = {}
    if attribution_out is not None:
        attribution_out.update(attribution)
    attach_code_times(scans, paths)
    git_log = mirror_git_log(paths, dev_tips)
    now_ = now or datetime.now(UTC)
    try:
        commits, merged_by = mirror_pack_commits(paths, since=(now_ - timedelta(days=lookback_days())).isoformat())
        pc = pack_commit_metric(commits, merged_by, now=now_)
    except Exception as exc:  # a mirror problem leaves this metric empty, not the report
        logger.warning("pack commit metric failed: %s", exc, exc_info=True)
        commits, pc = {}, None
    if fidelity_items is not None:
        from auditor import repro_fidelity

        try:
            fidelity_items += repro_fidelity.queue_items(packs, mirrors=paths,
                                                         commits=repro_fidelity.fix_commits(commits))
        except Exception as exc:  # the labelling queue is a side output: never the report
            logger.warning("repro fidelity queue failed: %s", exc, exc_info=True)
    audits = load_merge_audits(out)
    read_at: dict[str, datetime | None] = {}
    try:
        since = now_ - timedelta(days=lookback_days())
        history = {r: h for r, p in paths.items() if (p / ".git").exists() and (h := dev_history(p)) is not None}
        changes = {r: MirrorCommits(p).path_changes(since.isoformat()) for r, p in paths.items()
                   if (p / ".git").exists()}
        read_at = review_read_times(packs, history, audits)
        landings_source = ([*(prs or []), *landed_commits] if (prs is not None or landed_commits) else None)
        landed = dev_landings(packs, history, landings_source, since=since, changes=changes)
    except Exception as exc:  # without history, recurrence dates fixes by resolution
        logger.warning("fix landing lookup failed: %s", exc, exc_info=True)
        landed = None
    from auditor import repro_fidelity
    from auditor.outcome_causes import load_labels

    from auditor import pr_fixes as fixes

    try:
        fixed = fixes.trust(out, now=now_)
    except Exception as exc:  # one block of the report, never the report
        logger.warning("PR fix metric failed: %s", exc, exc_info=True)
        fixed = None
    report = compute(packs, scans, prs, git_log, pr_fixes=fixed, now=now, pack_commits=pc, landed=landed,
                     outcome_labels=load_labels(), outcome_items=outcome_items,
                     fidelity_labels=repro_fidelity.load_labels(), attribution=attribution,
                     merge_audits=audits, came_back_out=came_back_out, read_at=read_at,
                     landed_commits=landed_commits)
    # when the PR list was fetched, apart from generated_at: a failed GitHub listing above keeps the cached list, and
    # the tag route judges harm by the older of the two (server_tag._fresh, #641)
    report["prs_fetched_at"] = prs_cache_fetched_at(out) if prs is not None else None
    return report


class LostInputs(RuntimeError):
    """A build whose scans fell under half the last report's, that read none on an install that has scanned, or that
    read no mirror history the last one had."""


def lost_inputs(last: dict[str, Any] | None, report: dict[str, Any], *,
                configured: set[str] | None = None) -> list[str]:
    """What *report* was built without that the *last* one had: the findings DB's scans (a DB that is
    unreachable, empty, truncated or the wrong one) or the mirrors' history (a mount that is missing). Such a
    build is not a measurement: with no scans, or under half the last count, every resolved pack whose scans
    went missing reads as the whole record (95% "regressed" on 2026-12-05, mid-way through moving the DB), and
    gates and autonomy would be judged on it.

    *configured* are the mirrors in the config now (:func:`auditor.repo_paths.configured_mirrors`): one the last report
    had and the config no longer names was removed or renamed, not lost. None (the config doesn't say) excuses none."""
    if not last:
        return []
    out = []
    had, has = (last.get("inputs") or {}).get("scans") or 0, (report.get("inputs") or {}).get("scans") or 0
    # Zero is an unreachable DB. Under half is the same false measurement: a truncated read, or the wrong DB
    # still holding a few rows, mid-migration.
    try:
        short = int(has) * 2 < int(had)
    except (TypeError, ValueError):
        short = bool(had)
    if had and short:
        if not has:
            out.append(f"the findings DB returned no scans (the last report read {had})")
        else:
            noun = "scan" if has == 1 else "scans"
            out.append(f"the findings DB returned {has} {noun}, down from {had} (under half the last report)")
    old_commits = last.get("pack_commits") or {}
    new_commits = report.get("pack_commits") or {}
    old_by_mirror = {m: n for m, n in (old_commits.get("commits_by_mirror") or {}).items()
                     if configured is None or m in configured}
    # a report from before the counts by mirror has only the total
    had = sum(old_by_mirror.values()) if old_commits.get("commits_by_mirror") else old_commits.get("commits") or 0
    if had and not new_commits.get("commits"):
        out.append(f"no mirror showed a pack commit (the last report read {had})")
    new_by_mirror = new_commits.get("commits_by_mirror") or {}
    for mirror in sorted(old_by_mirror):
        # A present mirror can legitimately have no matching commit in the rolling
        # lookback.  Only a missing key means the mirror was not read at all.
        if old_by_mirror[mirror] and mirror not in new_by_mirror:
            out.append(f"mirror {mirror} no longer showed a pack commit (the last report read {old_by_mirror[mirror]})")
    return out


def _scan_count(report: dict[str, Any] | None) -> int:
    try:
        return int(((report or {}).get("inputs") or {}).get("scans") or 0)
    except (TypeError, ValueError):
        return 0


def scanned_before(output_dir: str | Path, packs: Iterable[PackView]) -> str:
    """What shows that this install has scanned, or "" for a new one. With no last report to compare with, it is what
    tells a findings DB that can't be read from one that is still empty. A nightly run stores its findings before it
    makes packs of them, so a nightly pack came from a stored scan; a history row has a scan persistence only when its
    build read scans. A first scan that found nothing leaves neither."""
    if n := sum(p.kind == "nightly" and bool(p.run_id) for p in packs):
        return f"{n} pack{'' if n == 1 else 's'} came from a nightly scan"
    if any(r.get("scan_persistence") is not None for r in load_history(output_dir, limit=sys.maxsize)):
        return f"{HISTORY_NAME} has a row measured on scans"
    return ""


def scan_drop_way_out(last: dict[str, Any] | None, report: dict[str, Any], *,
                      configured: set[str] | None = None) -> str:
    """How a refresh refused for its scan count alone works again. The person's step is named only when the build
    read some scans and passed every other check: with no scans, or no mirror history, there is nothing to accept,
    and a refresh with no last report compares the new one with nothing."""
    had, has = _scan_count(last), _scan_count(report)
    if not has * 2 < had:
        return ""
    way = f". It works again by itself once a refresh reads at least {(had + 1) // 2} scans"
    if not has or len(lost_inputs(last, report, configured=configured)) > 1:
        return way
    from auditor import profile

    prof = profile.active()  # without the flag the command recomputes the suite's reports
    flag = f" --profile {shlex.quote(str(prof.dir))}" if prof else ""
    return (f"{way}. Only if a person has confirmed the drop is real: move {REPORT_NAME} out of the reports folder, "
            f"keep it, and run `ai-audit{flag} trust recompute`. Until that succeeds there is no trust report, so tags "
            "are refused and the trust pages are empty; ranks and the history stay as they are. If its trust_metrics "
            "step fails, move the file back. If only another step fails, don't: the new report is written, so run the "
            "command again")


def measured_without_scans(row: dict[str, Any]) -> bool:
    """A history row from a build that had no scans: it counts recurrences but has no scan persistence at all.
    Rows are never rewritten, so the three written on 2026-12-05 are left out where history is read instead."""
    return "scan_persistence" in row and row["scan_persistence"] is None and bool(row.get("recurrence_observed"))


@contextmanager
def build_lock(output_dir: str | Path | None = None) -> Iterator[None]:
    """One trust build at a time over an output dir (``.trust_build.lock`` in it), waiting for the other: the
    batch review's tail and ``ai-audit trust recompute`` each rewrite the trust report and move ranks on it, and
    two at once log one rank change twice. Not re-entrant: taken by those two callers, never inside a step."""
    import fcntl

    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    out.mkdir(parents=True, exist_ok=True)
    with (out / BUILD_LOCK_NAME).open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield  # closing the file releases the lock, also when the process dies


def _last_history_at(path: Path) -> str | None:
    """``at`` of the last non-empty JSON object row in *path*, or None."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            return None
        return str(entry["at"]) if isinstance(entry, dict) and entry.get("at") is not None else None
    return None


def _rollback_history(path: Path, existed: bool, prev_size: int) -> None:
    """Undo a history row whose append, or whose ``trust.json`` replace, failed."""
    try:
        if existed:
            with path.open("r+b") as fh:
                fh.truncate(prev_size)
                fh.flush()
                os.fsync(fh.fileno())
        else:
            path.unlink(missing_ok=True)
    except OSError:
        logger.warning("rolling back %s after trust.json write failure failed", path, exc_info=True)


def refresh(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Compute, write ``trust.json`` and append the headline to ``trust_history.jsonl``. Raises
    :class:`LostInputs`, writing nothing, when the build lost the scans or the mirrors the last report had, or read no
    scans on an install that has scanned (:func:`scanned_before`), whether or not there is a last report."""
    out = Path(output_dir or os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    items: list[dict[str, Any]] = []
    fidelity: list[dict[str, Any]] = []
    packs: list[PackView] = []
    attribution: dict[str, dict[str, Any]] = {}
    report = build(out, outcome_items=items, fidelity_items=fidelity, packs_out=packs, attribution_out=attribution,
                   **kw)
    last = load_report(out)
    configured = configured_mirrors(kw.get("mirrors_path"))
    if lost := lost_inputs(last, report, configured=configured):
        raise LostInputs(f"trust refresh refused, the last report is kept: {'; '.join(lost)}"
                         f"{scan_drop_way_out(last, report, configured=configured)}")
    if not _scan_count(report) and (seen := scanned_before(out, packs)):
        raise LostInputs(f"trust refresh refused, nothing is written: the findings DB returned no scans, and {seen}, so "
                         "this is not a new install. It works again by itself once a refresh reads a scan")
    from auditor import repro_fidelity
    from auditor.outcome_causes import write_queue

    at = report["generated_at"]
    report_text = json.dumps(report, indent=1, default=str)
    headline_obj = report["headline"]
    headline_at = str(headline_obj["at"]) if isinstance(headline_obj, dict) and headline_obj.get("at") is not None else ""
    headline_line = json.dumps(headline_obj, default=str) + "\n"
    if attribution:
        write_attribution(out, attribution, at=at)
    write_queue(out, items, at=at)
    repro_fidelity.write_queue(out, fidelity, at=at)
    history_path = out / HISTORY_NAME
    history_existed = history_path.is_file()
    prev_size = history_path.stat().st_size if history_existed else 0
    append = not (headline_at and history_existed and _last_history_at(history_path) == headline_at)
    # replace trust.json last so a failure in the queues or history leaves the previous report live; if the append or
    # the replace fails, roll back the history row, half-written or whole, so history stays in step with trust.json
    try:
        if append:
            with history_path.open("a", encoding="utf-8") as fh:
                fh.write(headline_line)
                fh.flush()
                os.fsync(fh.fileno())  # durable before the rename below, or a power loss keeps the report and drops its row
        atomic_write_text(out / REPORT_NAME, report_text)
    except BaseException:
        if append:
            _rollback_history(history_path, history_existed, prev_size)
        raise
    from auditor import work

    work.refresh_quietly(out, packs, now=kw.get("now"))  # the work page's trend: a chart, never the trust report
    return report


def trust_metrics_enabled() -> bool:
    return os.getenv("AI_AUDIT_TRUST_METRICS", "1").strip().lower() not in {"0", "false", "no", "off"}


def refresh_quietly(output_dir: str | Path | None = None, **kw: Any) -> dict[str, Any]:
    """Pipeline tail: never fail the caller over the metric. Refreshes agent PRs when a GitHub
    token is set (otherwise the cached list is used)."""
    if not trust_metrics_enabled():
        return {"skipped": "AI_AUDIT_TRUST_METRICS=0"}
    try:
        from auditor.merge_poll import github_token

        kw.setdefault("refresh_github", bool(github_token()))
        return refresh(output_dir, **kw)["headline"]
    except Exception as exc:  # pipeline tail: never fail the caller over the metric
        logger.warning("trust metrics refresh failed: %s", exc, exc_info=True)
        return {"error": str(exc)[:ERROR_CHARS]}


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_history(output_dir: str | Path, *, limit: int = 365) -> list[dict[str, Any]]:
    if limit <= 0:
        return []
    try:
        # A corrupt byte spoils its own line (skipped below), not the whole history.
        lines = (Path(output_dir) / HISTORY_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and not measured_without_scans(entry):
            out.append(entry)
    return out
