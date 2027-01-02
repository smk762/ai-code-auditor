"""History replay (#63): rebuild the packs from the stored scans and compare with what happened.

The nightly repo audits store their findings in the audit DB (repo, file, line, type, severity, title,
source; no description or recommendation). This reads those runs in order, rebuilds each run's
findings and sends them through today's emission path (``agent_pack.emit_packs_from_findings``: merge
into an existing pack, link recurrences, write) into a scratch directory, never the real packs. Between
runs it applies the status changes agents and people made to the real packs (claims, resolutions,
wontfix, draft PRs), at the times their ``status_history`` records, so the replay sees the lifecycle
the real system did: a frozen snapshot, then a replay. Real packs no replayed run emitted (merge
refreshes, API audits, runs before ``--since``) are seeded into the scratch dir at their birth, with
their lifecycle reset, so they are merge targets from then on as they were for real.

It reports:

=====================  ==================================================================================
identity               Of the real finding packs the replayed runs last emitted, the share whose id the
                       replay reproduces (and the share with the same id or the same match key: repo,
                       file and a reworded title). The diffs both ways carry a reason where one is
                       known, from comparing where each finding of the pack's last run went.
recurrence             ``recurrence_of`` on the packs both have, replay against real; GC reopens are
                       counted and not replayed.
fixes_stuck            Finding packs resolved inside the replayed window, by evidence kind: whether a
                       later scan of the repo that read code after the fix (and after it landed, when
                       mirror history says when) and reviewed the pack's file reported it again. A
                       scan that didn't review the file (``unreviewed_files``) counts neither way.
                       ``rereported`` lists every one reported again, for triage.
not_replayed           What the replay can't do, and why: classification, class packs and pack GC.
=====================  ==================================================================================

Pack GC and class guards judge each repo's *current* dev, and finding classes come from a paid
three-model council whose cached answers are keyed by a hash of the title and the description, which
the DB doesn't keep; none of those can be replayed for a past date, so they are left out, not guessed.

Deterministic: no model call, no network. The DB is read in a read-only transaction; mirrors are only
read (``git log``, for when a fix landed) and only when asked. ``reports/history_replay.json`` quotes
finding titles, so it is gitignored like every report. Read by the informational ``replay.identity``
gate (``auditor/trust_eval.py``); nothing that resolves, closes or gates packs reads it.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from auditor import person_close, yamlio
from auditor.contracts import Finding
from auditor.fsutil import atomic_write_text
from auditor.repo_paths import rel_path

logger = logging.getLogger(__name__)

REPORT_NAME = "history_replay.json"
PIPELINE = "repo-audit"
EMIT_KIND = "nightly"  # what pipelines/nightly_repo_audit.py emits its packs as
SAMPLE = 25  # diff examples kept per list

# Status changes that the system made, not an agent or a person. The replay doesn't apply them: emission
# reopens (it makes its own), pack GC and the class/extraction/structure syncs (they judge current dev).
_SYSTEM_NOTE = re.compile(
    r"^(gc \(|reported again after |duplicate of pack-|class_guard \(|every child closed|class coverage |guard recorded for"
    r"|extraction approved|every copy is gone|not approved: )")
_GC_REOPEN = "reported again after pack GC"
# Until 2026-12-08 a pack closed as obsolete by a person or a script reopened with this note too, "(gc)" standing
# in for the rule it never had. GC's own closures always name their rule.
_NOT_GC_REOPEN = "reported again after pack GC closed it (gc)"
# Finding kinds a nightly repeat can merge into (agent_pack._NO_TITLE_MATCH_KINDS are never targets)
_NOT_FINDING = frozenset({"world_model", "architecture", "extraction", "invariants", "class_guard",
                          "module_cycle", "private_import", "readiness", "rule_fix", "cortex_dedupe", "verification"})
_RUN_STAMP = re.compile(r"-(\d{20})$")      # repo-audit-20261113051906258825
_DIFF_STAMP = re.compile(r"^diff-.+-(\d{14})(?:-[0-9a-f]{8})?$")  # diff-<repo>-20261201123045-a1b2c3d4
_MERGE_EPOCH = re.compile(r"^merge-.+-(\d{10})(?:-[0-9a-f]{8})?$")  # merge-<repo>-1794935833[-a1b2c3d4]
_EPOCH = re.compile(r"-(\d{10})$")          # legacy <prefix>-1794935833

NOT_REPLAYED = {
    "classification": "not replayed: pack classes come from a paid three-model council whose cached answers are "
                      "keyed by pack id and a hash of the title and description; the audit DB keeps no description, "
                      "so a replayed pack's text hash can't be computed without a model call",
    "class_packs": "not replayed: a class guard closes a child by running its rule on the repo's current dev; the "
                   "dev of a past date isn't kept",
    "pack_gc": "not replayed: GC judges each repo's current dev (file gone, cited lines changed); its recorded "
               "closures are left out, and the reopens they caused are counted from the real packs only",
}


# ── inputs ───────────────────────────────────────────────────────────────────

@dataclass
class ReplayRun:
    """One successful repo-audit run as the DB recorded it."""

    run_id: str
    at: datetime
    scanned_repos: list[str]
    findings: list[dict[str, Any]]  # rows: repo, file_path, line, finding_type, severity, title, source, created_at
    unreviewed: dict[str, frozenset[str]] = field(default_factory=dict)  # repo -> repo-relative paths
    code_at: dict[str, datetime] = field(default_factory=dict)  # repo -> when the code it read was committed

    def covers(self, repo: str, path: str) -> bool:
        """Whether this run reviewed *path* in *repo*: its silence about it means something."""
        return repo in self.scanned_repos and path not in self.unreviewed.get(repo, frozenset())

    def code_time(self, repo: str) -> datetime:
        return self.code_at.get(repo) or self.at


def _ts(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value or "").strip())
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


_QUERY_ONLY = "history_replay.query_only"  # pool record info key: this connection was set query_only


def _query_only_off(dbapi_conn, record) -> None:
    """Pool ``checkin`` hook: switch ``query_only`` back off on a connection :func:`_read_only` set it on, while
    the connection is still being handed back, before the pool can give it to anyone else or close it."""
    if record is not None and record.info.pop(_QUERY_ONLY, False) and dbapi_conn is not None:
        dbapi_conn.execute("PRAGMA query_only = OFF")


def _read_only(session) -> None:
    """Make the session's transaction refuse writes, where the database can.

    SQLite's ``query_only`` is per connection, not per transaction, and the connection goes back to the
    pool: the pool's ``checkin`` event switches it off again on that connection as it is returned, before the
    pool hands it to another session or (NullPool) closes it. Never from ``after_transaction_end``: by then
    the session has already let the connection go."""
    from sqlalchemy import event, text

    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        session.execute(text("SET TRANSACTION READ ONLY"))
    elif dialect == "sqlite":
        fairy = session.connection().connection
        pool = session.get_bind().engine.pool
        if not event.contains(pool, "checkin", _query_only_off):
            event.listen(pool, "checkin", _query_only_off)
        fairy.info[_QUERY_ONLY] = True
        session.execute(text("PRAGMA query_only = ON"))


def load_runs(session, *, since: datetime | None = None) -> list[ReplayRun]:
    """Successful repo-audit runs from *since* on, oldest first, with their findings rows. Read-only."""
    from sqlalchemy import select

    from auditor.bombadil import SOURCE as BOMBADIL
    from auditor.db import AuditRun, FindingRecord, as_utc
    from auditor.run_views import SUCCESS_STATUSES

    _read_only(session)
    q = select(AuditRun).where(AuditRun.pipeline == PIPELINE, AuditRun.status.in_(SUCCESS_STATUSES))
    if since is not None:
        q = q.where(AuditRun.started_at >= since)
    runs = []
    for r in session.execute(q.order_by(AuditRun.started_at, AuditRun.run_id)).scalars().all():
        meta = r.metadata_json or {}
        extra = meta.get("extra") or {}
        # Bombadil findings are attached to the run after it, not found by its scan.
        rows = session.execute(select(FindingRecord).where(FindingRecord.run_id == r.run_id,
                                                           FindingRecord.source != BOMBADIL)
                               .order_by(FindingRecord.id)).scalars().all()
        code_at = {}
        for repo, code in (extra.get("scanned_code") or {}).items():
            if isinstance(code, dict) and (t := _ts(code.get("committed_at"))):
                code_at[str(repo)] = t
        runs.append(ReplayRun(
            run_id=r.run_id, at=as_utc(r.started_at),
            scanned_repos=[str(x) for x in meta.get("scanned_repos") or []],
            findings=[{"repo": f.repo, "file_path": f.file_path, "line": int(f.line or 0),
                       "finding_type": f.finding_type or "", "severity": f.severity or "MEDIUM",
                       "title": f.title or "", "source": f.source or "",
                       "created_at": as_utc(f.created_at)} for f in rows],
            unreviewed={str(k): frozenset(v or ()) for k, v in (extra.get("unreviewed_files") or {}).items()},
            code_at=code_at,
        ))
    session.rollback()
    return runs


def first_run_with_packs(runs: list[ReplayRun], real_ids: set[str]) -> int:
    """Index of the first run whose findings left a pack in the real dir (one id is a finding's own hash).

    Runs before it left none: the real packs were rebuilt after them, so the real system never merged into
    their packs. Replaying them would give the replay merge targets reality didn't have."""
    for n, r in enumerate(runs):
        if any(hash_id(f, r.run_id) in real_ids for f in r.findings):
            return n
    return len(runs)


def finding_from_row(row: dict[str, Any]) -> Finding:
    """The stored row as the Finding the scan emitted. The id is left empty: every scan source's id holds a
    ``:``, which ``stable_pack_id`` refuses, so the pack id is the hash of repo, file, title, source and run,
    exactly as it was. The DB keeps no description, evidence or recommendation."""
    created = row.get("created_at")
    return Finding(id="", type=row["finding_type"], severity=row["severity"], repo=row["repo"],
                   file_path=row["file_path"], line=int(row["line"] or 0), title=row["title"], description="",
                   evidence="", recommendation="", source=row["source"],
                   detected_at=created.isoformat() if isinstance(created, datetime) else str(created or ""))


def hash_id(row: dict[str, Any], run_id: str) -> str:
    """The id a new pack for this finding gets before any merge."""
    from auditor.agent_pack import stable_pack_id

    return stable_pack_id(repo=row["repo"], file_path=row["file_path"], title=row["title"], source=row["source"],
                          run_id=run_id)


def load_real_packs(output_dir: str | Path) -> list[dict[str, Any]]:
    """Every real pack YAML, read only."""
    out = []
    for path in sorted((Path(output_dir) / "agent_packs").glob("*.yaml")):
        try:
            data = yamlio.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.warning("skip unreadable pack %s: %s", path.name, exc)
            continue
        if isinstance(data, dict) and data.get("work_item_id"):
            out.append(data)
    return out


def _run_of(p: dict[str, Any]) -> str:
    return str((p.get("provenance") or {}).get("run_id") or "")


def is_system_change(note: str) -> bool:
    return bool(_SYSTEM_NOTE.match(str(note or "")))


def lifecycle_events(real: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], Counter]:
    """The status changes agents and people made, oldest first; and the system changes left out, by kind."""
    events, skipped = [], Counter()
    for p in real:
        for h in p.get("status_history") or []:
            if not isinstance(h, dict) or h.get("status") is None or (at := _ts(h.get("at"))) is None:
                continue
            note = str(h.get("note") or "")
            if is_system_change(note):
                skipped[note.split(" ", 1)[0].rstrip(":(") or "system"] += 1
                continue
            events.append({"id": str(p["work_item_id"]), "status": str(h["status"]), "note": note, "at": at,
                           "duplicate_of": str((p.get("governance") or {}).get("duplicate_of") or "")})
    events.sort(key=lambda e: (e["at"], e["id"]))
    return events, skipped


def _run_stamp_birth(rid: str) -> datetime | None:
    """Timestamp encoded directly in *rid*, or ``None`` when *rid* carries no parseable date/epoch."""
    if m := _RUN_STAMP.search(rid):
        try:
            return datetime.strptime(m.group(1), "%Y%m%d%H%M%S%f").replace(tzinfo=UTC)
        except ValueError:
            pass
    if m := _DIFF_STAMP.match(rid):
        try:
            return datetime.strptime(m.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            pass
    if m := _MERGE_EPOCH.match(rid):
        return datetime.fromtimestamp(int(m.group(1)), UTC)
    if not rid.startswith("bombadil-") and (m := _EPOCH.search(rid)):
        return datetime.fromtimestamp(int(m.group(1)), UTC)
    return None


def birth(p: dict[str, Any]) -> datetime | None:
    """When a real pack first existed, as near as its record says: its run's stamp, else its earliest date."""
    if ts := _run_stamp_birth(_run_of(p)):
        return ts
    prov = p.get("provenance") or {}
    dates = [t for t in [_ts(prov.get("first_detected_at")),
                         _ts(prov.get("detected_at")),
                         *(_ts(h.get("at")) for h in p.get("status_history") or [] if isinstance(h, dict))] if t]
    return min(dates) if dates else None


# ── replay ───────────────────────────────────────────────────────────────────

def _seed(p: dict[str, Any], *, origin_run_id: str = "", birth_at: datetime | None = None, absorbed: bool = False):
    """A real pack as it was born: its lifecycle, links, class and evidence cleared.

    When *absorbed* is true (a later replayed nightly run merged into this outside-born pack, overwriting its
    ``provenance.run_id`` and ``kind='nightly'``), restore its birth run id, birth timestamp and ``diff_audit`` kind
    so ``merge_into_existing`` can absorb into it and ``identity()`` counts it only when a replayed run genuinely
    merges into it."""
    from auditor.agent_pack import DEFAULT_PACK_STATUS, AgentCodingPack

    pack = AgentCodingPack.from_dict(json.loads(json.dumps(p, default=str)), fallback_id=str(p["work_item_id"]))
    pack.status, pack.status_note, pack.status_updated_at, pack.status_history = DEFAULT_PACK_STATUS, "", "", []
    for key in ("recurrence_of", "duplicate_of", "finding_class", "class_parent", "class_exception", "gc", person_close.KEY):
        pack.governance.pop(key, None)
    for key in ("evidence", "attempts"):
        pack.verification.pop(key, None)
    if absorbed and isinstance(pack.provenance, dict):
        if origin_run_id:
            pack.provenance["run_id"] = origin_run_id
        first_det = str(pack.provenance.get("first_detected_at") or "")
        if first_det:
            pack.provenance["detected_at"] = first_det
        elif birth_at is not None:
            pack.provenance["detected_at"] = birth_at.isoformat()
        pack.provenance.pop("first_run_id", None)
        pack.provenance.pop("first_detected_at", None)
        if pack.kind == EMIT_KIND:
            pack.kind = "diff_audit"
    return pack


def _apply_events(scratch: Path, events: list[dict[str, Any]], stats: Counter) -> None:
    from auditor.agent_pack import (
        PACK_STATUSES,
        AgentCodingPack,
        load_pack,
        pack_lock,
        upsert_index_entries,
        write_pack,
    )

    if not events:
        return
    changed = {}
    with pack_lock(scratch):
        for e in events:
            if e["status"] not in PACK_STATUSES:
                stats["unknown_status"] += 1
                continue
            data = load_pack(scratch, e["id"])
            if data is None:
                stats["pack_not_in_replay"] += 1
                continue
            pack = AgentCodingPack.from_dict(data, fallback_id=e["id"])
            at = e["at"].isoformat()
            pack.status, pack.status_note, pack.status_updated_at = e["status"], e["note"], at
            pack.status_history = [*pack.status_history, {"status": e["status"], "note": e["note"], "at": at}][-20:]
            if e["status"] == "wontfix" and e["duplicate_of"]:
                pack.governance["duplicate_of"] = e["duplicate_of"]
            write_pack(pack, scratch, preserve_status=False)
            changed[pack.work_item_id] = pack
            stats["applied"] += 1
        upsert_index_entries(scratch, list(changed.values()))


def _write_seeds(scratch: Path, seeds: list[tuple[datetime, str, bool, dict[str, Any]]]) -> None:
    from auditor.agent_pack import link_recurrences, pack_lock, upsert_index_entries, write_pack

    if not seeds:
        return
    packs = [_seed(p, origin_run_id=orig, birth_at=b, absorbed=absd) for b, orig, absd, p in seeds]
    with pack_lock(scratch):
        link_recurrences(packs, scratch)
        for pack in packs:
            write_pack(pack, scratch, preserve_status=False)
        upsert_index_entries(scratch, packs)


def _load_merge_audits(output_dir: Path | None) -> dict[str, list[tuple[str, datetime]]]:
    """``{repo: [(run_id, at), ...]}`` from ``merge_audits.jsonl`` when *output_dir* holds one."""
    from auditor.trust_metrics import load_merge_audits

    out: dict[str, list[tuple[str, datetime]]] = defaultdict(list)
    if output_dir is None:
        return out
    for row in load_merge_audits(output_dir):
        if row.get("repo") and row.get("run_id") and (t := _ts(row.get("at"))):
            out[str(row["repo"])].append((str(row["run_id"]), t))
    return out


def _outside_seed_birth(
    p: dict[str, Any],
    *,
    replayed_by_id: dict[str, ReplayRun],
    born_ids: set[str],
    run_ats: set[datetime],
    merge_audits: dict[str, list[tuple[str, datetime]]],
    real_by_id: dict[str, dict[str, Any]],
) -> tuple[datetime, str, bool] | None:
    """``(birth_at, origin_run_id, absorbed)`` of a real pack born outside *replayed_by_id*, or ``None``."""
    from auditor.agent_pack import stable_pack_id

    rid = _run_of(p)
    if rid not in replayed_by_id:
        b = birth(p)
        return (b, rid, False) if b is not None else None
    pid = str(p["work_item_id"])
    if pid in born_ids:
        return None
    prov = p.get("provenance") or {}
    r_at = replayed_by_id[rid].at
    before_last = r_at - timedelta(microseconds=1)
    frid = str(prov.get("first_run_id") or "")
    if frid in replayed_by_id:
        return None
    fallback_origin = frid or f"seed-{pid}"
    if frid and (b := _run_stamp_birth(frid)) is not None:
        return min(b, before_last), frid, True
    repo = str((p.get("repo") or {}).get("name") or "")
    fp = str((p.get("location") or {}).get("file_path") or "")
    rel = rel_path(repo, fp)
    title = _title(p)
    src = str(prov.get("source") or "")
    cand_paths = {fp, rel}
    for mrid, mat in merge_audits.get(repo, ()):
        if mat < r_at and any(
            stable_pack_id(repo=repo, file_path=cfp, title=title, source=src, run_id=mrid) == pid
            for cfp in cand_paths
        ):
            return mat, mrid, True
    fdt = _ts(prov.get("first_detected_at"))
    if fdt is not None and fdt not in run_ats:
        return min(fdt, before_last), fallback_origin, True
    ver = p.get("verification") if isinstance(p.get("verification"), dict) else {}
    recorded = [
        *(t for h in (p.get("status_history") or []) if isinstance(h, dict) and (t := _ts(h.get("at")))),
        *(t for a in (ver.get("attempts") or []) if isinstance(a, dict) and (t := _ts(a.get("at")))),
    ]
    if isinstance(ev := ver.get("evidence"), dict) and (ev_at := _ts(ev.get("at"))):
        recorded.append(ev_at)
    earlier = [t for t in recorded if t < r_at]
    if earlier:
        return min(earlier), fallback_origin, True
    rec_id = str((p.get("governance") or {}).get("recurrence_of") or "")
    if rec_id and (rec := real_by_id.get(rec_id)):
        res_ts = max(
            [
                t
                for h in (rec.get("status_history") or [])
                if isinstance(h, dict) and h.get("status") == "resolved" and (t := _ts(h.get("at"))) and t < r_at
            ],
            default=None,
        )
        if res_ts is not None:
            return min(res_ts + timedelta(microseconds=1), before_last), fallback_origin, True
    return None


def _flush_window(
    scratch: Path,
    seeds: list[tuple[datetime, str, bool, dict[str, Any]]],
    events: list[dict[str, Any]],
    stats: Counter,
) -> None:
    """Apply *seeds* and *events* in chronological order (seeds before events at equal timestamps) so a seed born
    after an earlier pack resolved sees that resolution for ``link_recurrences``, and events on the seed find it."""
    si = ei = 0
    while si < len(seeds) or ei < len(events):
        if si < len(seeds) and (ei >= len(events) or seeds[si][0] <= events[ei]["at"]):
            cut = seeds[si][0]
            batch_s = []
            while si < len(seeds) and (ei >= len(events) or seeds[si][0] <= events[ei]["at"]) and seeds[si][0] == cut:
                batch_s.append(seeds[si])
                si += 1
            _write_seeds(scratch, batch_s)
        else:
            next_seed_at = seeds[si][0] if si < len(seeds) else None
            batch_e = []
            while ei < len(events) and (next_seed_at is None or events[ei]["at"] < next_seed_at):
                batch_e.append(events[ei])
                ei += 1
            _apply_events(scratch, batch_e, stats)


def replay(runs: list[ReplayRun], real: list[dict[str, Any]], scratch: Path,
           *, output_dir: Path | None = None) -> dict[str, Any]:
    """Emit every run's findings into *scratch*, applying the real lifecycle and seeds between runs.

    Returns ``{"final": {(run_id, i): pack id}, "events": stats, "seeds": n}``."""
    from auditor.agent_pack import emit_packs_from_findings

    replayed_by_id = {r.run_id: r for r in runs}
    born_ids = {hash_id(row, r.run_id) for r in runs for row in r.findings}
    run_ats = {r.at for r in runs} | {
        t for r in runs for row in r.findings if isinstance(t := row.get("created_at"), datetime)
    }
    merge_audits = _load_merge_audits(output_dir)
    real_by_id = {str(p["work_item_id"]): p for p in real if p.get("work_item_id")}
    events, skipped = lifecycle_events(real)
    seeds = sorted(
        (
            (got[0], got[1], got[2], p)
            for p in real
            if str(p.get("kind") or "") not in _NOT_FINDING
            and (
                got := _outside_seed_birth(
                    p,
                    replayed_by_id=replayed_by_id,
                    born_ids=born_ids,
                    run_ats=run_ats,
                    merge_audits=merge_audits,
                    real_by_id=real_by_id,
                )
            )
            is not None
        ),
        key=lambda x: (x[0], str(x[3]["work_item_id"])),
    )
    stats: Counter = Counter()
    final: dict[tuple[str, int], str] = {}
    ei = si = 0
    for run in runs:
        due = []
        while ei < len(events) and events[ei]["at"] < run.at:
            due.append(events[ei])
            ei += 1
        born = []
        while si < len(seeds) and seeds[si][0] < run.at:
            born.append(seeds[si])
            si += 1
        _flush_window(scratch, born, due, stats)
        findings = [finding_from_row(f) for f in run.findings]
        packs = emit_packs_from_findings(findings, output_dir=scratch, kind=EMIT_KIND, run_id=run.run_id,
                                         ingest_rag=False)
        for i, pack in enumerate(packs):
            final[(run.run_id, i)] = pack.work_item_id
    _flush_window(scratch, seeds[si:], events[ei:], stats)
    return {"final": final, "events": {**dict(stats), "system_changes_not_applied": dict(skipped)},
            "seeds": len(seeds)}


# ── comparison ───────────────────────────────────────────────────────────────

def _key(p: dict[str, Any]) -> tuple[str, str]:
    repo = str((p.get("repo") or {}).get("name") or "")
    return repo, rel_path(repo, str((p.get("location") or {}).get("file_path") or ""))


def _title(p: dict[str, Any]) -> str:
    return str((p.get("narrative") or {}).get("title") or "")


def _line(p: dict[str, Any]) -> int:
    try:
        return int((p.get("location") or {}).get("line") or 0)
    except (TypeError, ValueError):
        return 0


def _same_key(a: dict[str, Any], b: dict[str, Any]) -> bool:
    from auditor.finding_match import reworded_score

    return _key(a) == _key(b) and (_title(a) == _title(b)
                                   or reworded_score(_title(a), _title(b), _line(a), _line(b)) > 0)


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return row["repo"], row["file_path"], row["title"]


def _pack_row_key(p: dict[str, Any]) -> tuple[str, str, str]:
    return (str((p.get("repo") or {}).get("name") or ""), str((p.get("location") or {}).get("file_path") or ""),
            _title(p))


def _brief(p: dict[str, Any], reason: str, **extra: Any) -> dict[str, Any]:
    repo, path = _key(p)
    return {"id": p["work_item_id"], "repo": repo, "path": path, "title": _title(p)[:120], "run_id": _run_of(p),
            "reason": reason, **extra}


def identity(runs: list[ReplayRun], real: list[dict[str, Any]], replayed: list[dict[str, Any]],
             final: dict[tuple[str, int], str]) -> dict[str, Any]:
    """Real finding packs the replayed runs last emitted, against the replay's."""
    run_ids = {r.run_id for r in runs}
    real_ids = {str(p["work_item_id"]) for p in real}
    real_set = [p for p in real if _run_of(p) in run_ids and str(p.get("kind") or "") == EMIT_KIND]
    rep_set = [p for p in replayed if _run_of(p) in run_ids and str(p.get("kind") or "") == EMIT_KIND]
    rep_by_id = {str(p["work_item_id"]): p for p in rep_set}
    scratch_ids = {str(p["work_item_id"]) for p in replayed}
    rep_by_file: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for p in rep_set:
        rep_by_file[_key(p)].append(p)
    # each finding: its index in its run, its pre-merge id; every id a replayed finding could have been born as
    rows_by_key: dict[tuple[str, tuple[str, str, str]], list[int]] = defaultdict(list)
    born_ids: set[str] = set()
    rows_of = {r.run_id: r.findings for r in runs}
    for r in runs:
        for i, row in enumerate(r.findings):
            rows_by_key[(r.run_id, _row_key(row))].append(i)
            born_ids.add(hash_id(row, r.run_id))
    real_by_last = {(_run_of(p), _pack_row_key(p)): str(p["work_item_id"]) for p in real_set}

    same_id = same_last = same_key = 0
    real_only: list[dict[str, Any]] = []
    for p in real_set:
        x = str(p["work_item_id"])
        if x in rep_by_id:
            same_id += 1
            same_last += _run_of(rep_by_id[x]) == _run_of(p)
            continue
        keyed = any(_same_key(p, q) for q in rep_by_file.get(_key(p), []))
        same_key += keyed
        idx = rows_by_key.get((_run_of(p), _pack_row_key(p)))
        if not idx:
            real_only.append(_brief(p, "finding_not_in_db", same_key=keyed))
            continue
        row = rows_of[_run_of(p)][idx[0]]
        h, y = hash_id(row, _run_of(p)), final.get((_run_of(p), idx[0]), "")
        if x == h:
            reason = "replay_merged_into_earlier_pack"  # real kept it new; the replay found a merge target
        elif x not in born_ids and x not in scratch_ids:
            reason = "target_born_outside_replay"  # real merged it into a pack no replayed finding was born as
        elif y == h:
            reason = "replay_kept_it_new"  # real merged it into a pack the replay has but didn't pick
        else:
            reason = "different_merge_target"
        real_only.append(_brief(p, reason, replay_id=y, same_key=keyed))

    rep_only: list[dict[str, Any]] = []
    for p in rep_set:
        y = str(p["work_item_id"])
        if y in real_ids:
            continue
        x = real_by_last.get((_run_of(p), _pack_row_key(p)))
        if x:
            reason = "real_merged_it_elsewhere"
        elif any(_same_key(p, q) for q in real_set):
            reason = "same_key_other_id"
        else:
            reason = "no_real_pack_ends_on_it"  # the real pack holding it took a later finding, or never existed
        rep_only.append(_brief(p, reason, real_id=x or ""))
    n = len(real_set)
    reasons = Counter(d["reason"] for d in real_only)
    return {
        "real": n, "replay": len(rep_set),
        "same_id": same_id, "same_id_same_last_run": same_last, "same_key_other_id": same_key,
        "rate": round(same_id / n, 4) if n else None,
        "rate_id_or_key": round((same_id + same_key) / n, 4) if n else None,
        "real_only": len(real_only), "real_only_by_reason": dict(reasons.most_common()),
        "replay_only": len(rep_only), "replay_only_by_reason": dict(Counter(d["reason"] for d in rep_only).most_common()),
        "real_only_examples": real_only[:SAMPLE], "replay_only_examples": rep_only[:SAMPLE],
    }


def recurrence(runs: list[ReplayRun], real: list[dict[str, Any]], replayed: list[dict[str, Any]]) -> dict[str, Any]:
    """``recurrence_of`` on the packs the replay and the real system both have, and the reopens GC caused."""
    run_ids = {r.run_id for r in runs}
    rep_by_id = {
        str(p["work_item_id"]): p
        for p in replayed
        if (not p.get("kind") or str(p.get("kind")) == EMIT_KIND)
        and (not _run_of(p) or _run_of(p) in run_ids)
    }
    c: Counter = Counter()
    examples = []
    gc_reopens = 0
    for p in real:
        if _run_of(p) not in run_ids or str(p.get("kind") or "") != EMIT_KIND:
            continue
        gc_reopens += sum((note := str(h.get("note") or "")).startswith(_GC_REOPEN) and note != _NOT_GC_REOPEN
                          for h in p.get("status_history") or [] if isinstance(h, dict))
        q = rep_by_id.get(str(p["work_item_id"]))
        if q is None:
            continue
        a = str((p.get("governance") or {}).get("recurrence_of") or "")
        b = str((q.get("governance") or {}).get("recurrence_of") or "")
        verdict = ("both_unlinked" if not a and not b else "same_link" if a == b else
                   "real_only" if not b else "replay_only" if not a else "different_target")
        c[verdict] += 1
        if verdict not in ("both_unlinked", "same_link") and len(examples) < SAMPLE:
            examples.append({"id": p["work_item_id"], "real": a, "replay": b, "verdict": verdict})
    linked_real = c["same_link"] + c["real_only"] + c["different_target"]
    linked_rep = c["same_link"] + c["replay_only"] + c["different_target"]
    both = sum(c.values())
    return {
        "packs_compared": both, **{k: c[k] for k in ("both_unlinked", "same_link", "real_only", "replay_only",
                                                     "different_target")},
        "linked_real": linked_real, "linked_replay": linked_rep,
        "agreement": round((c["both_unlinked"] + c["same_link"]) / both, 4) if both else None,
        # of the links either side made, the share both made to the same pack
        "link_agreement": round(c["same_link"] / (both - c["both_unlinked"]), 4) if both - c["both_unlinked"] else None,
        "gc_reopens_real": gc_reopens,
        "gc_reopens_note": "GC is not replayed, so the replay makes none of these",
        "examples": examples,
    }


def _evidence_kind(e: dict[str, Any]) -> str:
    if e.get("evidence"):
        return str(e["evidence"])
    if e.get("method") == "override":
        return "override"
    return "pre_bar" if str(e.get("method") or "").startswith("validator:") else "manual"


def fixes_stuck(runs: list[ReplayRun], real: list[dict[str, Any]],
                landed: dict[str, datetime | None] | None = None) -> dict[str, Any]:
    """Finding packs resolved inside the replayed window, by evidence kind: did a later scan that reviewed the
    file report the issue again?

    A resolution is judged by the scans of its repo that read code committed after it (and after its fix
    landed on dev, when *landed* says when; one that never landed is ``unlanded``). A scan that didn't
    review the pack's file is blind to it: it counts neither as the fix sticking nor as it coming back.
    ``pending`` resolutions have no such scan yet; ``blind_only`` ones had later scans, all blind to the file.
    """
    from auditor.trust_metrics import _same_issue, pack_view, resolution_events

    if not runs:
        return {"by_evidence": {}, "total": {}}
    start, end = runs[0].at, runs[-1].at
    views = {v.id: v for v in (pack_view(p) for p in real) if v.is_finding and v.path}
    by_kind: dict[str, Counter] = defaultdict(Counter)
    rereported = []
    for e in resolution_events(views.values()):
        v = views[e["pack_id"]]
        t = _ts(e.get("at"))
        if t is None or not (start <= t <= end):
            continue
        kind = _evidence_kind(e)
        c = by_kind[kind]
        c["resolved"] += 1
        if landed is not None and v.id in landed:
            if landed[v.id] is None:
                c["unlanded"] += 1
                continue
            t = max(t, landed[v.id] - timedelta(seconds=1))  # a scan of the landing commit reads the fix
        later = [r for r in runs if v.repo in r.scanned_repos and r.code_time(v.repo) > t]
        seeing = [r for r in later if r.covers(v.repo, v.path)]
        c["blind_scans_skipped"] += len(later) - len(seeing)
        if not seeing:
            c["blind_only" if later else "pending"] += 1
            continue
        c["observed"] += 1
        back = next((r for r in seeing for f in r.findings
                     if f["repo"] == v.repo and rel_path(v.repo, f["file_path"]) == v.path
                     and _same_issue(v.title, v.line, f["title"], int(f["line"] or 0))), None)
        if back is None:
            c["stuck"] += 1
        else:
            c["rereported"] += 1
            rereported.append({"pack_id": v.id, "repo": v.repo, "path": v.path, "title": v.title[:120],
                               "evidence": kind, "resolved_at": e.get("at"), "rereported_by": back.run_id})
    total: Counter = sum(by_kind.values(), Counter())

    def shaped(c: Counter) -> dict[str, Any]:
        out = {k: c[k] for k in ("resolved", "observed", "stuck", "rereported", "pending", "blind_only", "unlanded",
                                  "blind_scans_skipped")}
        out["stuck_rate"] = round(c["stuck"] / c["observed"], 4) if c["observed"] else None
        return out

    return {"window": [start.isoformat(), end.isoformat()], "landings_checked": landed is not None,
            "by_evidence": {k: shaped(c) for k, c in sorted(by_kind.items(), key=lambda kv: -kv[1]["resolved"])},
            "total": shaped(total),
            "rereported": sorted(rereported, key=lambda x: (x["evidence"], x["repo"], x["path"], x["pack_id"]))}


# ── run ──────────────────────────────────────────────────────────────────────

def mirror_landings(real: list[dict[str, Any]], output_dir: Path, since: datetime) -> dict[str, datetime | None] | None:
    """When each patch-resolved pack's fix reached dev, from the mirrors' first-parent history (``git log``,
    read only) and the cached agent PR list. None when that can't be read."""
    from auditor.repo_paths import mirror_paths
    from auditor.trust_metrics import (
        MirrorCommits,
        fix_landings,
        load_prs_cache,
        pack_view,
    )

    try:
        paths = mirror_paths()
        changes = {r: MirrorCommits(p).path_changes(since.isoformat()) for r, p in paths.items()
                   if (p / ".git").exists()}
        return fix_landings([pack_view(p) for p in real], changes, load_prs_cache(output_dir), since=since)
    except Exception as exc:  # without landings, fixes are dated by their resolution
        logger.warning("fix landing lookup failed: %s", exc, exc_info=True)
        return None


def run(output_dir: str | Path, *, session=None, since: datetime | None = None, landings: bool = True,
        write: bool = True) -> dict[str, Any]:
    """Replay the stored runs against the real packs in *output_dir* and write ``history_replay.json`` there.

    The replay writes only to a fresh temporary directory (removed after), never *output_dir*'s packs."""
    out = Path(output_dir)
    t0 = time.monotonic()
    if session is None:
        from auditor.db import SessionLocal

        with SessionLocal() as s:
            runs = load_runs(s, since=since)
    else:
        runs = load_runs(session, since=since)
    real = load_real_packs(out)
    first = first_run_with_packs(runs, {str(p["work_item_id"]) for p in real})
    skipped, runs = [r.run_id for r in runs[:first]], runs[first:]
    scratch = Path(tempfile.mkdtemp(prefix="history-replay-"))
    try:
        result = replay(runs, real, scratch, output_dir=out)
        replayed = load_real_packs(scratch)
        landed = mirror_landings(real, out, runs[0].at) if landings and runs else None
        report = {
            "generated_at": datetime.now(UTC).isoformat(),
            "runs": len(runs), "findings": sum(len(r.findings) for r in runs),
            "window": [runs[0].at.isoformat(), runs[-1].at.isoformat()] if runs else None,
            "since": since.isoformat() if since else None,
            # runs before the first one whose packs the real dir still holds: nothing to compare them with
            "runs_without_packs": skipped,
            "seeded_packs": result["seeds"], "lifecycle_events": result["events"],
            "identity": identity(runs, real, replayed, result["final"]),
            "recurrence": recurrence(runs, real, replayed),
            "fixes_stuck": fixes_stuck(runs, real, landed),
            "not_replayed": NOT_REPLAYED,
        }
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    report["seconds"] = round(time.monotonic() - t0, 1)
    if write:
        atomic_write_text(out / REPORT_NAME, json.dumps(report, indent=1, default=str))
    return report


def load_report(output_dir: str | Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(output_dir) / REPORT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
