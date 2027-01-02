"""Module cycles → a person's decision → one pack per approved cycle (#154).

The structure scan (``auditor.structure``) proposes; its suggested cuts are often the wrong place to
fix a cycle, so a cycle becomes a pack only when someone approves it on ``/ui/architecture`` and says
what to move (``NOTE_MIN`` characters or more). An agent can propose that note (``propose``); the decision
records whether it was approved as written or edited. Dismissing one keeps it out of the list while it doesn't grow.

Decisions live in ``rules/structure_decisions.json`` (``AI_AUDIT_STRUCTURE_DECISIONS_PATH``), outside
git: a private repo's paths are in them. An id is a hash of the repo and the sorted members. A cycle that changed is
matched by members: one that shares two or more with an approved cycle is that cycle, and one inside
a dismissed cycle stays dismissed. A dismissed cycle that gained a member is a new proposal. So is a
cycle an approval no longer covers (``_spent``): its pack is resolved, and either a scan of ``dev`` has
since seen the cycle gone (``gone_at``) or the cycle has members the approval doesn't. Its old note
describes work already done, so it needs a fresh approval.

``sync_packs`` (nightly, after a scan that finished) writes a missing approved pack, reopens an
``obsolete`` one whose cycle is back, closes an ``open`` one whose cycle the scan no longer finds (``obsolete``:
no longer reported, not a fix), and closes ``open`` cycle packs nobody approved. A repo the
scan couldn't read whole changes nothing. Only ``validate_patch`` resolves one (``structure.judge``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Collection
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from argus_cortex.fs import PathRefused, safe_join

from auditor import person_close
from auditor.contracts import utc_now_iso
from auditor.decisions import close_idle, load_decisions, locked, save_decisions
from auditor.structure import REPORT_NAME, load_report
from auditor.structure_proposals import agents, check, edges_key, proposals_path, view
from auditor.textio import read_text_lenient

logger = logging.getLogger(__name__)

KIND = "module_cycle"
PRIVATE_IMPORT_KIND = "private_import"
NOTE_MIN = 20
DECISION_STATUSES = ("approved", "dismissed")


def decisions_path() -> str:
    return os.getenv("AI_AUDIT_STRUCTURE_DECISIONS_PATH", "").strip() or "rules/structure_decisions.json"


def cycle_id(repo: str, members: list[str]) -> str:
    return "cyc-" + hashlib.sha256("\n".join([repo, *sorted(members)]).encode()).hexdigest()[:10]


def pack_id(cid: str) -> str:
    return f"pack-{cid}"


def _same(decision: dict[str, Any], repo: str, members: list[str]) -> bool:
    if decision.get("repo") != repo:
        return False
    was, now = set(decision.get("members") or ()), set(members)
    return now <= was if decision.get("status") == "dismissed" else len(now & was) > 1


def _resolved(output_dir: str | Path, decisions: dict[str, dict[str, Any]]) -> set[str]:
    """Approved cycles whose pack is resolved."""
    from auditor.agent_pack import load_pack

    return {c for c, d in decisions.items() if d.get("status") == "approved"
            and (load_pack(output_dir, pack_id(c)) or {}).get("status") == "resolved"}


def _spent(d: dict[str, Any], members: list[str]) -> bool:
    """A resolved approval that doesn't cover a cycle of *members*."""
    return bool(d.get("gone_at")) or not set(members) <= set(d.get("members") or ())


def rows(report: dict[str, Any] | None, decisions: dict[str, dict[str, Any]],
         resolved: set[str]) -> list[dict[str, Any]]:
    """Each reported cycle and each decision, one row per decision. *resolved*: ids whose pack is.
    A row's ``was`` is the spent approval the cycle used to fall under. ``reported`` is None when the
    repo couldn't be read whole, so nothing is known about a cycle the scan doesn't list."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    repos = (report or {}).get("repos") or {}
    for repo, r in sorted(repos.items()):
        for c in r.get("cycles") or []:
            own = cycle_id(repo, c["members"])
            live = {k: d for k, d in decisions.items() if not (k in resolved and _spent(d, c["members"]))}
            was = next((k for k in sorted(decisions, key=lambda k: (k != own, k)) if k not in live
                        and _same(decisions[k], repo, c["members"])), None)
            # its own decision first, then an approved one it is part of, then a dismissed one it is inside
            order = sorted(live, key=lambda k: (k != own, live[k].get("status") != "approved", k))
            cid = next((k for k in order if k == own or _same(live[k], repo, c["members"])), own)
            if cid in seen:  # an approved cycle that came apart into several is one row
                continue
            seen.add(cid)
            out.append({"id": cid, "repo": repo, "members": c["members"], "lazy_edges": c.get("lazy_edges"),
                        "edges": c.get("edges") or [], "cuts": c.get("cuts") or [], "reported": True,
                        "cuts_smallest": c.get("cuts_smallest"), "decision": live.get(cid), "was": was if cid not in live else None})
    for cid, d in sorted(decisions.items()):
        if cid not in seen:
            r = repos.get(str(d.get("repo"))) or {}
            known = bool(r) and not r.get("error") and bool(r.get("complete"))
            out.append({"id": cid, "repo": d.get("repo"), "members": d.get("members") or [], "lazy_edges": None,
                        "edges": [], "cuts": [], "cuts_smallest": None, "reported": False if known else None,
                        "decision": d, "was": None})
    return out


def _proposals() -> dict[str, dict[str, Any]]:
    """Stored proposals; none when the file is unreadable, which must not stop a decision."""
    try:
        return load_decisions(proposals_path(), "proposals")
    except (OSError, ValueError) as exc:
        logger.warning("cycle proposals unreadable: %s", exc)
        return {}


def propose(output_dir: str | Path, cid: str, proposal: dict[str, Any],
            path: str | Path | None = None) -> dict[str, Any] | None:
    """Store an agent's proposal for a reported cycle. None when it isn't reported; ValueError when it
    is badly formed, written for other imports, or leaves a circle. It changes no decision and no pack."""
    p = Path(proposals_path())
    with locked(p):
        decisions = load_decisions(path or decisions_path())
        row = next((r for r in rows(load_report(output_dir), decisions, _resolved(output_dir, decisions))
                    if r["id"] == cid and r["reported"]), None)
        if row is None:
            return None
        entry = {**check(proposal, row["edges"], NOTE_MIN), "repo": row["repo"], "at": utc_now_iso()}
        stored = load_decisions(p, "proposals")
        stored[cid] = entry
        save_decisions(p, stored, "proposals")
    return {"id": cid, **(view(entry, row["edges"]) or {})}


def build_pack(cid: str, d: dict[str, Any], *, public_base_url: str = "", run_id: str = ""):
    from auditor.agent_pack import AgentCodingPack

    members, cuts, pid = list(d["members"]), d.get("cuts") or [], pack_id(cid)
    first = cuts[0]["from"] if cuts else members[0]
    edges = [f"- {e['from']} → {e['to']} ({', '.join(e['names'][:6])}){' lazy' if e['lazy'] else ''}: "
             f"{', '.join(e['sites'][:2])}" for e in d.get("edges") or []]
    base = public_base_url.rstrip("/")
    return AgentCodingPack(
        work_item_id=pid, kind=KIND, priority={"severity": "MEDIUM", "score": 0.5},
        repo={"name": d["repo"], "path": "", "base_branch": "dev"},
        location={"file_path": first, "line": 0, "symbol": "", "code_snippet": "", "evidence": "\n".join(edges)[:4000]},
        narrative={
            "title": f"Break the {len(members)}-module cycle: {', '.join(Path(m).stem for m in members[:4])}"
                     + (" …" if len(members) > 4 else ""),
            "description": "\n".join([
                f"Approved {str(d.get('decided_at', ''))[:10]}. What to move, from the approver: {d['note']}", "",
                "Members:", *(f"- {m}" for m in members), "", "Imports between them:", *edges, "",
                "Fewest edges that clear it (a hint: it counts edges, and the note above wins):",
                *(f"- {c['from']} → {c['to']} ({', '.join(c['names'][:6])})" for c in cuts)]),
            "recommendation": d["note"],
            "acceptance_criteria": ["None of the members is in a module cycle", "No cycle added or moved",
                                    "The project's tests pass"],
            "missing_evidence": "",
        },
        impact={"impacted_repos": [d["repo"]], "call_path": [], "directly_changed": members},
        governance={"architecture_rules_hit": [], "related_findings": [], "structure": {"members": members},
                    "cycle_decision": {"id": cid, "note": d["note"], "decided_at": d.get("decided_at", "")}},
        verification={"suggested_test_commands": ["pytest -q --tb=short"], "tool": "pytest", "max_iterations": 3,
                      "validate_endpoint": "POST /audit/validate_patch"},
        repair={"pack_url": f"{base}/audit/packs/{pid}" if base else "", "slug": f"repair/{cid}"},
        provenance={"source": "structure_decision", "run_id": run_id, "detected_at": utc_now_iso(),
                    "handoff_path": decisions_path()},
    )


def _write(output_dir: str | Path, cid: str, d: dict[str, Any], reopen: tuple[str, ...], why: str, *,
           person: str = "", **kw: Any) -> str:
    """Write an approved cycle's pack and reopen it from a status in *reopen*, or one a person closed when *person*
    approves it again. The caller holds ``pack_lock``."""
    from auditor.agent_pack import load_pack, write_pack

    prev = load_pack(output_dir, pack_id(cid)) or {}
    pack = build_pack(cid, d, **kw)
    write_pack(pack, output_dir)  # carries the status over
    if person if pack.person_closed() else str(prev.get("status") or "open") in reopen:
        pack.apply_status("open", why, person=person)
        write_pack(pack, output_dir, preserve_status=False, person=person)
    return pack.status or "open"


def decide(output_dir: str | Path, cid: str, status: str, *, note: str = "", public_base_url: str = "",
           path: str | Path | None = None, person: str = "") -> dict[str, Any] | None:
    """Approve or dismiss a cycle, as *person* when a person's own credential asks. None when it is neither reported nor decided; ValueError on a bad
    request; ``DecisionConflict`` when an agent holds its pack."""
    from auditor.agent_pack import load_pack, pack_lock, reindex_pack

    note = (note or "").strip()[:2000]
    if status not in DECISION_STATUSES:
        raise ValueError(f"status must be one of {DECISION_STATUSES}")
    if status == "approved" and len(note) < NOTE_MIN:
        raise ValueError(f"say what to move ({NOTE_MIN} characters or more): the suggested cuts are often the wrong place")
    p = Path(path or decisions_path())
    with locked(p), pack_lock(output_dir):
        decisions = load_decisions(p)
        row = next((r for r in rows(load_report(output_dir), decisions, _resolved(output_dir, decisions))
                    if r["id"] == cid), None)
        if row is None:
            return None
        if status == "approved" and not row["reported"]:
            raise ValueError("the latest scan doesn't report this cycle, so there is nothing to approve")
        prev = decisions.get(cid) or {}
        keep = row["decision"] is not None  # a decided cycle keeps what it was decided on, even an empty list
        kept = {k: prev.get(k) if keep else None for k in ("members", "edges", "cuts")}
        d = {"status": status, "repo": row["repo"], "note": note, "decided_at": utc_now_iso(),
             **{k: row[k] if v is None else v for k, v in kept.items()}}  # an older record may lack a field
        offer = view(_proposals().get(cid), row["edges"])
        if status == "approved" and offer and offer["offered"]:
            d["proposal"] = {"used": "as_written" if note == offer["note"] else "edited",
                             **{k: offer.get(k) for k in ("author", "at", "note")}}
        if status == "approved":
            held = (load_pack(output_dir, pack_id(cid)) or {}).get("status") or "open"
            if held in ("claimed", "in_progress", "unverified"):
                close_idle(output_dir, pack_id(cid), "obsolete", "")  # raises DecisionConflict
            out = {"pack_id": pack_id(cid), "status": _write(
                output_dir, cid, d, ("obsolete", "wontfix", "resolved"), "cycle approved", person=person,
                public_base_url=public_base_url)}
        else:
            had = close_idle(output_dir, pack_id(cid), "wontfix", f"cycle dismissed{': ' + note if note else ''}",
                             person=person, ended=decisions.get(cid))
            out = {"pack_id": pack_id(cid) if had else None, "status": "wontfix" if had else None}
        decisions[cid] = d
        save_decisions(p, decisions)
        reindex_pack(output_dir, pack_id(cid), public_base_url=public_base_url)
    return {"id": cid, "decision": status, **out}


def withdraw(output_dir: str | Path, cid: str, *, public_base_url: str = "",
             path: str | Path | None = None, person: str = "") -> dict[str, Any] | None:
    """Undo a decision: the cycle is a proposal again and its pack (if idle) is obsolete."""
    from auditor.agent_pack import pack_lock, reindex_pack

    p = Path(path or decisions_path())
    with locked(p), pack_lock(output_dir):
        decisions = load_decisions(p)
        if cid not in decisions:
            return None
        had = close_idle(output_dir, pack_id(cid), "obsolete", "cycle approval withdrawn", person=person,
                         ended=decisions[cid])
        del decisions[cid]
        save_decisions(p, decisions)
        reindex_pack(output_dir, pack_id(cid), public_base_url=public_base_url)
    return {"id": cid, "decision": None, "pack_status": "obsolete" if had else None}


def _reopened_since(output_dir: str | Path, pid: str, scan: dict[str, Any] | None) -> bool:
    """Whether a person reopened the pack after *scan* was made: only a later one may say that its defect is gone."""
    from auditor.agent_pack import load_pack

    return person_close.reopened_after((load_pack(output_dir, pid) or {}).get("status_history"), (scan or {}).get("at"))


def sync_packs(output_dir: str | Path, *, public_base_url: str = "", run_id: str = "",
               path: str | Path | None = None) -> dict[str, Any]:
    """Bring the packs in line with the decisions and the latest scan (see the module docstring)."""
    from auditor.agent_pack import list_packs, load_pack, pack_lock, rebuild_index

    p = Path(path or decisions_path())
    out = {"written": 0, "reopened": 0, "gone": 0, "unapproved": 0, "unknown": 0, "returned": 0}
    changed = False
    with locked(p), pack_lock(output_dir):
        decisions = load_decisions(p)
        scan = load_report(output_dir)
        by_id = {r["id"]: r for r in rows(scan, decisions, _resolved(output_dir, decisions))}
        approved = {c: d for c, d in decisions.items() if d.get("status") == "approved"}
        for cid, d in approved.items():
            reported = by_id[cid]["reported"]
            status = (load_pack(output_dir, pack_id(cid)) or {}).get("status")
            if reported is None:
                out["unknown"] += 1
            elif by_id[cid]["decision"] is None:
                out["returned"] += 1  # a proposal again: only a fresh approval reopens its pack
            elif not reported and status == "resolved" and not d.get("gone_at"):
                d["gone_at"] = utc_now_iso()  # the fix has merged
                changed = True
            elif reported and status in (None, "obsolete"):
                now = _write(output_dir, cid, d, ("obsolete",), "the cycle is on dev again",
                             public_base_url=public_base_url, run_id=run_id)
                out["written" if status is None else "reopened"] += now == "open"  # one a person closed stays closed
            elif not reported and status == "open" and not _reopened_since(output_dir, pack_id(cid), scan):
                close_idle(output_dir, pack_id(cid), "obsolete", "the structure scan no longer finds this cycle on dev")
                out["gone"] += 1
        if changed:
            save_decisions(p, decisions)
        wanted = {pack_id(c) for c in approved}
        for entry in list_packs(output_dir, kind=KIND, status="open", limit=1_000_000):
            pid = str(entry.get("id") or "")
            if pid not in wanted and (load_pack(output_dir, pid) or {}).get("status", "open") == "open":
                close_idle(output_dir, pid, "obsolete", "not approved: cycle packs exist only for cycles approved "
                                                        "on /ui/architecture")
                out["unapproved"] += 1
        rebuild_index(output_dir, public_base_url=public_base_url)
    return out


PROPOSAL_STATES = ("none", "offered", "review", "leave", "stale")


def proposal_state(p: dict[str, Any] | None) -> str:
    """none | offered (fills the note box) | review (a fix below high confidence) | leave | stale."""
    if not p:
        return "none"
    if p.get("stale"):
        return "stale"
    if p.get("verdict") == "leave":
        return "leave"
    return "offered" if p.get("offered") else "review"


def listing(output_dir: str | Path, *, repo: str = "", proposal: str = "") -> dict[str, Any] | None:
    """Every cycle with its decision and where its agent proposal stands, without the imports.
    ValueError for a *proposal* filter that isn't one of PROPOSAL_STATES."""
    if proposal and proposal not in PROPOSAL_STATES:
        raise ValueError(f"proposal must be one of {PROPOSAL_STATES}")
    data = ui_data(output_dir)
    if data is None:
        return None
    out = []
    for r in data["cycles"]:
        p, state = r["proposal"], proposal_state(r["proposal"])
        if (repo and r["repo"] != repo) or (proposal and state != proposal):
            continue
        d = r["decision"] or {}
        out.append({"id": r["id"], "repo": r["repo"], "members": r["members"], "cuts": r["cuts"], "reported": r["reported"],
                    "decision": d.get("status"), "decision_note": d.get("note") or "", "was": r["was"],
                    "pack": r["pack"], "proposal_state": state,
                    "proposal": {k: p.get(k) for k in ("author", "verdict", "confidence", "at")} if p else None})
    return {"at": data["at"], "cycles": out, "unread": data["unread"], "decisions_error": data["decisions_error"]}


def one(output_dir: str | Path, cid: str) -> dict[str, Any] | None:
    """One cycle as an agent needs it to write or read a proposal, and a person to decide on it: its imports and their
    ``edges_key``, its decision and pack, and the stored proposal (None when there is none). None when the cycle is unknown."""
    try:
        decisions = load_decisions(decisions_path())
    except (OSError, ValueError):
        decisions = {}
    row = next((r for r in rows(load_report(output_dir), decisions, _resolved(output_dir, decisions))
                if r["id"] == cid), None)
    if row is None:
        return None
    p = view(_proposals().get(cid), row["edges"]) if row["reported"] else None
    return {"id": cid, "repo": row["repo"], "members": row["members"], "reported": row["reported"],
            "edges": row["edges"], "cuts": row["cuts"], "edges_key": edges_key(row["edges"]),
            "decision": row["decision"], "was": row["was"], "pack": _pack_ref(output_dir, cid) if row["decision"] else None,
            "proposal_state": proposal_state(p), "proposal": p, "note_min": NOTE_MIN, "agents": agents(row["repo"])}


def _pack_ref(output_dir: str | Path, cid: str) -> dict[str, str] | None:
    from auditor.agent_pack import load_pack

    pk = load_pack(output_dir, pack_id(cid))
    return {"id": pack_id(cid), "status": pk.get("status") or "open"} if pk else None


def ui_data(output_dir: str | Path, path: str | Path | None = None) -> dict[str, Any] | None:
    p = Path(path or decisions_path())
    try:
        decisions, error = load_decisions(p), ""
    except (OSError, ValueError) as exc:
        decisions, error = {}, str(exc)[:300]
    report = load_report(output_dir)
    if report is None and not decisions and not error:  # an unreadable decisions file is reported, not "no data"
        return None
    out = rows(report, decisions, _resolved(output_dir, decisions))
    proposals = _proposals()
    for r in out:
        r["edges_key"] = edges_key(r["edges"])
        r["proposal"] = view(proposals.get(r["id"]), r["edges"]) if r["reported"] else None
        r["pack"] = _pack_ref(output_dir, r["id"]) if r["decision"] else None
    unread = sorted(n for n, r in ((report or {}).get("repos") or {}).items() if r.get("error") or not r.get("complete"))
    return {"at": (report or {}).get("at"), "cycles": out, "unread": unread, "note_min": NOTE_MIN,
            "decisions_error": error}


# ── private imports (#154, #2327) ────────────────────────────────────────────

def private_import_decisions_path() -> str:
    """Path to human decisions for ``private_import`` findings, outside git."""
    return os.getenv("AI_AUDIT_PRIVATE_IMPORT_DECISIONS_PATH", "").strip() or "rules/private_import_decisions.json"


def private_import_id(repo: str, path: str, defined_in: str, name: str) -> str:
    """Stable short id for one private-import finding in *repo*."""
    digest = hashlib.sha256("\n".join([repo, path, defined_in, name]).encode()).hexdigest()[:10]
    return f"priv-{digest}"


def _read_structure_report(output_dir: str | Path) -> dict[str, Any] | None:
    """Read ``<output_dir>/structure.json`` safely through ``safe_join`` + ``read_text_lenient``."""
    try:
        report_file = safe_join(Path(output_dir), REPORT_NAME, label="structure report")
        text = read_text_lenient(report_file)
    except (OSError, PathRefused):
        return None
    try:
        data = json.loads(text)
    except ValueError as exc:
        logger.warning("structure report unreadable at %s: %s", report_file, exc)
        return None
    return data if isinstance(data, dict) else None


def _resolved_private_imports(output_dir: str | Path, decisions: dict[str, dict[str, Any]]) -> set[str]:
    """Approved private-import ids whose pack is resolved."""
    from auditor.agent_pack import load_pack

    return {iid for iid, d in decisions.items() if d.get("status") == "approved"
            and (load_pack(output_dir, pack_id(iid)) or {}).get("status") == "resolved"}


def private_import_rows(report: dict[str, Any] | None, decisions: dict[str, dict[str, Any]],
                        resolved: set[str]) -> list[dict[str, Any]]:
    """Reported ``private_import`` findings joined with decisions, mirroring :func:`rows` for cycles."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    repos = (report or {}).get("repos") or {}
    for repo, r in sorted(repos.items()):
        if not isinstance(r, dict):
            continue
        for entry in r.get("private_imports") or []:
            if not isinstance(entry, dict):
                continue
            path = str(entry.get("path") or "").strip()
            defined_in = str(entry.get("defined_in") or "").strip()
            name = str(entry.get("name") or "").strip()
            if not (path and defined_in and name):
                continue
            iid = private_import_id(repo, path, defined_in, name)
            if iid in seen:
                continue
            seen.add(iid)
            d = decisions.get(iid)
            spent = d is not None and iid in resolved and bool(d.get("gone_at"))
            lines = [int(n) for n in entry.get("lines") or () if isinstance(n, int)]
            out.append({
                "id": iid,
                "repo": repo,
                "key": str(entry.get("key") or f"private-import:{path}->{defined_in}::{name}"),
                "path": path,
                "defined_in": defined_in,
                "name": name,
                "lines": sorted(set(lines)),
                "reported": True,
                "decision": None if spent else d,
                "was": iid if spent else None,
            })
    for iid, d in sorted(decisions.items()):
        if iid in seen:
            continue
        repo = str(d.get("repo") or "")
        r = repos.get(repo) if isinstance(repos, dict) else None
        known = isinstance(r, dict) and not r.get("error") and bool(r.get("complete"))
        out.append({
            "id": iid,
            "repo": repo,
            "key": str(d.get("key") or ""),
            "path": str(d.get("path") or ""),
            "defined_in": str(d.get("defined_in") or ""),
            "name": str(d.get("name") or ""),
            "lines": [int(n) for n in d.get("lines") or () if isinstance(n, int)],
            "reported": False if known else None,
            "decision": d,
            "was": None,
        })
    return out


def build_private_import_pack(item_id: str, d: dict[str, Any], *, public_base_url: str = "", run_id: str = "") -> Any:
    """Build an ``AgentCodingPack`` of ``kind="private_import"`` matching ``structure.judge`` and ``evidence.py``."""
    from auditor.agent_pack import AgentCodingPack

    repo = str(d["repo"])
    path = str(d["path"])
    defined_in = str(d["defined_in"])
    name = str(d["name"])
    lines = [int(n) for n in d.get("lines") or () if isinstance(n, int)]
    first_line = lines[0] if lines else 0
    pid = pack_id(item_id)
    base = public_base_url.rstrip("/")
    note = str(d.get("note") or "").strip()
    default_rec = (f"Stop importing private symbol {name} from {defined_in} in {path}: "
                   f"expose a narrow public API in {defined_in} or extract the shared helper into a public module.")
    recommendation = note or default_rec
    line_suffix = f" (lines {', '.join(str(n) for n in lines[:10])})" if lines else ""
    evidence_line = f"{path} -> {defined_in}::{name}{line_suffix}"
    desc_lines = [
        f"Approved {str(d.get('decided_at', ''))[:10]}. Guidance: {recommendation}" if note else recommendation,
        "",
        f"- Importer: {path}",
        f"- Defined in: {defined_in}",
        f"- Private symbol: {name}",
    ]
    if lines:
        desc_lines.append(f"- Reference lines: {', '.join(str(n) for n in lines[:10])}")
    return AgentCodingPack(
        work_item_id=pid,
        kind=PRIVATE_IMPORT_KIND,
        priority={"severity": "MEDIUM", "score": 0.45},
        repo={"name": repo, "path": "", "base_branch": "dev"},
        location={
            "file_path": path,
            "line": first_line,
            "symbol": name,
            "code_snippet": "",
            "evidence": evidence_line[:4000],
        },
        narrative={
            "title": f"Remove private import {name} from {Path(defined_in).stem} in {Path(path).stem}",
            "description": "\n".join(desc_lines),
            "recommendation": recommendation,
            "acceptance_criteria": [
                f"{path} no longer imports or accesses private symbol {name} from {defined_in}",
                "No private import added or moved",
                "No module cycle added",
                "The project's tests pass",
            ],
            "missing_evidence": "",
        },
        impact={"impacted_repos": [repo], "call_path": [], "directly_changed": [path, defined_in]},
        governance={
            "architecture_rules_hit": [],
            "related_findings": [],
            "structure": {"path": path, "defined_in": defined_in, "name": name},
            "private_import_decision": {
                "id": item_id,
                "note": note,
                "decided_at": str(d.get("decided_at") or ""),
            },
        },
        verification={
            "suggested_test_commands": ["pytest -q --tb=short"],
            "tool": "pytest",
            "max_iterations": 3,
            "validate_endpoint": "POST /audit/validate_patch",
        },
        repair={"pack_url": f"{base}/audit/packs/{pid}" if base else "", "slug": f"repair/{item_id}"},
        provenance={
            "source": str(d.get("source") or "structure_private_import"),
            "run_id": run_id,
            "detected_at": utc_now_iso(),
            "handoff_path": str(d.get("handoff_path") or private_import_decisions_path()),
        },
    )


def _write_private_import(output_dir: str | Path, item_id: str, d: dict[str, Any], reopen: tuple[str, ...], why: str,
                          *, public_base_url: str = "", run_id: str = "", person: str = "") -> str:
    """Write a ``private_import`` pack preserving status unless in *reopen*, or closed by a person and *person* approves it
    again. Caller holds ``pack_lock``."""
    from auditor.agent_pack import load_pack, write_pack

    pid = pack_id(item_id)
    prev = load_pack(output_dir, pid) or {}
    pack = build_private_import_pack(item_id, d, public_base_url=public_base_url, run_id=run_id)
    write_pack(pack, output_dir)
    if person if pack.person_closed() else str(prev.get("status") or "open") in reopen:
        pack.apply_status("open", why, person=person)
        write_pack(pack, output_dir, preserve_status=False, person=person)
    return str(pack.status or "open")


def emit_private_import_pack(output_dir: str | Path, repo: str, entry: dict[str, Any], *, note: str = "",
                             public_base_url: str = "", run_id: str = "", reopen: tuple[str, ...] = (),
                             reopen_reason: str = "private import reported on dev") -> dict[str, Any]:
    """Emit (or refresh) one ``kind="private_import"`` pack, preserving lifecycle status across re-emits."""
    from auditor.agent_pack import pack_lock, reindex_pack

    path = str(entry.get("path") or "").strip()
    defined_in = str(entry.get("defined_in") or "").strip()
    name = str(entry.get("name") or "").strip()
    if not (repo and path and defined_in and name):
        raise ValueError("repo, path, defined_in, and name are required to emit a private_import pack")
    item_id = private_import_id(repo, path, defined_in, name)
    pid = pack_id(item_id)
    payload = {
        "repo": repo,
        "path": path,
        "defined_in": defined_in,
        "name": name,
        "lines": [int(n) for n in entry.get("lines") or () if isinstance(n, int)],
        "note": (note or "").strip()[:2000],
        "decided_at": str(entry.get("decided_at") or ""),
        "source": str(entry.get("source") or "structure_private_import"),
    }
    with pack_lock(output_dir):
        status = _write_private_import(
            output_dir, item_id, payload, reopen, reopen_reason,
            public_base_url=public_base_url, run_id=run_id,
        )
        reindex_pack(output_dir, pid, public_base_url=public_base_url)
    return {"id": item_id, "pack_id": pid, "kind": PRIVATE_IMPORT_KIND, "status": status}


def decide_private_import(output_dir: str | Path, item_id: str, status: str, *, note: str = "",
                          public_base_url: str = "", path: str | Path | None = None,
                          report: dict[str, Any] | None = None, person: str = "") -> dict[str, Any] | None:
    """Approve or dismiss a ``private_import`` finding, as *person* when a person's own credential asks. None when unknown; ValueError on bad input;
    ``DecisionConflict`` when an agent holds its pack."""
    from auditor.agent_pack import load_pack, pack_lock, reindex_pack

    note = (note or "").strip()[:2000]
    if status not in DECISION_STATUSES:
        raise ValueError(f"status must be one of {DECISION_STATUSES}")
    if status == "approved" and len(note) < NOTE_MIN:
        raise ValueError(f"say how to replace the private import ({NOTE_MIN} characters or more)")
    p = Path(path or private_import_decisions_path())
    with locked(p), pack_lock(output_dir):
        decisions = load_decisions(p)
        scan = report if report is not None else _read_structure_report(output_dir)
        row = next((r for r in private_import_rows(scan, decisions, _resolved_private_imports(output_dir, decisions))
                    if r["id"] == item_id), None)
        if row is None:
            return None
        if status == "approved" and not row["reported"]:
            raise ValueError("the latest scan doesn't report this private import, so there is nothing to approve")
        d = {
            "status": status,
            "repo": row["repo"],
            "key": row["key"],
            "path": row["path"],
            "defined_in": row["defined_in"],
            "name": row["name"],
            "lines": list(row["lines"]),
            "note": note,
            "decided_at": utc_now_iso(),
            "source": "structure_private_import_decision",
        }
        pid = pack_id(item_id)
        if status == "approved":
            held = str((load_pack(output_dir, pid) or {}).get("status") or "open")
            if held in ("claimed", "in_progress", "unverified"):
                close_idle(output_dir, pid, "obsolete", "")
            pack_status = _write_private_import(
                output_dir, item_id, d, ("obsolete", "wontfix", "resolved"),
                "private import approved", public_base_url=public_base_url, person=person,
            )
            out: dict[str, Any] = {"pack_id": pid, "status": pack_status}
        else:
            had = close_idle(output_dir, pid, "wontfix", f"private import dismissed{': ' + note if note else ''}",
                             person=person, ended=decisions.get(item_id))
            out = {"pack_id": pid if had else None, "status": "wontfix" if had else None}
        decisions[item_id] = d
        save_decisions(p, decisions)
        reindex_pack(output_dir, pid, public_base_url=public_base_url)
    return {"id": item_id, "decision": status, **out}


def sync_private_import_packs(output_dir: str | Path, *, public_base_url: str = "", run_id: str = "",
                              path: str | Path | None = None, report: dict[str, Any] | None = None,
                              auto_emit_unapproved: bool = False, repos: Collection[str] | None = None,
                              dry_run: bool = False) -> dict[str, Any]:
    """Reconcile ``kind="private_import"`` packs with decisions and the latest ``structure.json`` scan.

    When *auto_emit_unapproved* is False (default), only approved private imports have packs and stray
    unapproved open packs are closed as ``obsolete``. When *auto_emit_unapproved* is True, every reported
    private import that has not been dismissed gets an emitted pack while preserving lifecycle status across
    re-emits. With *dry_run*, computes counts without modifying packs or decisions on disk.
    """
    from auditor.agent_pack import index_path, list_packs, load_pack, pack_lock, rebuild_index

    p = Path(path or private_import_decisions_path())
    repo_filter = set(repos) if repos is not None else None
    out: dict[str, Any] = {
        "written": 0,
        "reopened": 0,
        "preserved": 0,
        "gone": 0,
        "unapproved": 0,
        "unknown": 0,
        "returned": 0,
        "dry_run": dry_run,
    }
    changed = False
    decisions_guard = nullcontext() if dry_run else locked(p)
    packs_guard = nullcontext() if dry_run else pack_lock(output_dir)
    with decisions_guard, packs_guard:
        decisions = load_decisions(p)
        scan = report if report is not None else _read_structure_report(output_dir)
        all_rows = private_import_rows(scan, decisions, _resolved_private_imports(output_dir, decisions))
        by_id = {r["id"]: r for r in all_rows}
        approved = {iid: d for iid, d in decisions.items()
                    if d.get("status") == "approved" and (repo_filter is None or d.get("repo") in repo_filter)}
        wanted: set[str] = set()
        for iid, d in sorted(approved.items()):
            row = by_id[iid]
            reported = row["reported"]
            pid = pack_id(iid)
            status = (load_pack(output_dir, pid) or {}).get("status")
            wanted.add(pid)
            if reported is None:
                out["unknown"] += 1
            elif row["decision"] is None:
                out["returned"] += 1
            elif not reported and status == "resolved" and not d.get("gone_at"):
                if not dry_run:
                    d["gone_at"] = utc_now_iso()
                    changed = True
            elif reported and status in (None, "obsolete"):
                now = "open" if dry_run else _write_private_import(
                    output_dir, iid, d, ("obsolete",), "the private import is on dev again",
                    public_base_url=public_base_url, run_id=run_id,
                )
                out["written" if status is None else "reopened"] += now == "open"
            elif reported:
                if not dry_run:
                    _write_private_import(
                        output_dir, iid, d, (), "",
                        public_base_url=public_base_url, run_id=run_id,
                    )
                out["preserved"] += 1
            elif not reported and status == "open" and not _reopened_since(output_dir, pid, scan):
                if not dry_run:
                    close_idle(output_dir, pid, "obsolete",
                               "the structure scan no longer finds this private import on dev")
                out["gone"] += 1
        if auto_emit_unapproved:
            for row in all_rows:
                if repo_filter is not None and row["repo"] not in repo_filter:
                    continue
                if not row["reported"]:
                    continue
                iid = row["id"]
                if iid in approved:
                    continue
                dec = row["decision"]
                if isinstance(dec, dict) and dec.get("status") == "dismissed":
                    continue
                pid = pack_id(iid)
                wanted.add(pid)
                status = (load_pack(output_dir, pid) or {}).get("status")
                payload = {
                    "repo": row["repo"],
                    "path": row["path"],
                    "defined_in": row["defined_in"],
                    "name": row["name"],
                    "lines": list(row["lines"]),
                    "note": "",
                    "source": "spin_private_import",
                }
                if status in (None, "obsolete"):
                    now = "open" if dry_run else _write_private_import(
                        output_dir, iid, payload, ("obsolete",), "private import reported on dev",
                        public_base_url=public_base_url, run_id=run_id,
                    )
                    out["written" if status is None else "reopened"] += now == "open"
                else:
                    if not dry_run:
                        _write_private_import(
                            output_dir, iid, payload, (), "",
                            public_base_url=public_base_url, run_id=run_id,
                        )
                    out["preserved"] += 1
        if changed and not dry_run:
            save_decisions(p, decisions)
        repos_map = (scan or {}).get("repos") or {}
        open_entries = (
            list_packs(output_dir, kind=PRIVATE_IMPORT_KIND, status="open", limit=1_000_000)
            if (not dry_run or index_path(output_dir).is_file())
            else []
        )
        for entry in open_entries:
            pid = str(entry.get("id") or "")
            entry_repo = str(entry.get("repo") or "")
            if repo_filter is not None and entry_repo not in repo_filter:
                continue
            if pid in wanted:
                continue
            if (load_pack(output_dir, pid) or {}).get("status", "open") != "open":
                continue
            if auto_emit_unapproved:
                r = repos_map.get(entry_repo) if isinstance(repos_map, dict) else None
                known = isinstance(r, dict) and not r.get("error") and bool(r.get("complete"))
                if not known or _reopened_since(output_dir, pid, scan):
                    out["unknown"] += 1
                    continue
                if not dry_run:
                    close_idle(output_dir, pid, "obsolete",
                               "the structure scan no longer finds this private import on dev")
                out["gone"] += 1
            else:
                if not dry_run:
                    close_idle(output_dir, pid, "obsolete",
                               "not approved: private_import packs require approval or auto_emit_unapproved")
                out["unapproved"] += 1
        if not dry_run:
            rebuild_index(output_dir, public_base_url=public_base_url)
    return out
