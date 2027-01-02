"""Specialist coding packs from ranked verification targets (Phase 4.2, #917).

Turns deterministic detections from :mod:`auditor.verification_targets` (state machines, retries,
concurrency/leases, round-trip codecs, money arithmetic, expiry, sync cursors) into opt-in
``kind="verification"`` coding packs (``ai-audit verification-targets --packs``).

Safety & isolation invariants:
- **Report isolation:** Nothing that resolves, closes, or gates packs or decides autonomy reads
  ``verification_targets.json`` or imports this module. ``validate_patch`` judges ``kind="verification"``
  packs purely from the pack's own ``kind``/``location`` and the patch's AST/test execution in
  :mod:`auditor.evidence`.
- **Untrusted repo text (#272):** Every path, symbol, signal, and suggested property expression comes
  from a scanned repo's mirror. Control characters and newlines are stripped from one-line metadata,
  and all repo-derived text lives inside ``AgentCodingPack``'s ``location`` / ``narrative`` / ``verification``
  fields, which ``to_brief_md``, ``to_compact_md``, ``to_rag_text``, and ``work.handoff`` wrap inside
  ``untrusted-repo-data`` fences.
- **Unreadable mirrors fail safe:** If a repo's mirror could not be read (``error`` in the report), its
  existing ``verification`` packs are left untouched rather than marked ``obsolete``.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from argus_cortex.hashing import sha256_hex
from argus_cortex.timestamps import utc_now_iso

from auditor import agent_pack, person_close
from auditor import verification_targets as vt
from auditor.textio import read_text_lenient

PACK_KIND = "verification"
SUPPORTED_PACK_LANGUAGES = frozenset({"python", "typescript", "javascript", "rust", "go"})
_HIGH_VALUE_TARGET_KINDS = frozenset({vt.STATE_MACHINE, vt.CONCURRENCY, vt.MONEY})
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def _one_line(value: Any, *, limit: int = 240) -> str:
    cleaned = " ".join(str(value or "").replace("\x00", " ").split())
    return cleaned[:limit]


def _safe_repo_slug(repo: str) -> str:
    slug = _SAFE_SLUG_RE.sub("-", str(repo or "").strip().lower()).strip("-")[:32].rstrip("-")
    return slug or "repo"


def pack_id_for(repo: str, path: str, symbol: str, target_kind: str) -> str:
    """Deterministic pack ID for one ``(repo, path, symbol, target_kind)`` verification target."""
    key = f"{repo.strip()}:{_one_line(path, limit=400)}:{_one_line(symbol, limit=200)}:{_one_line(target_kind, limit=60)}"
    return f"pack-verify-{_safe_repo_slug(repo)}-{sha256_hex(key.encode('utf-8'))[:10]}"


def _severity_for(target_kind: str, score: int) -> str:
    if score >= 5 or (target_kind in _HIGH_VALUE_TARGET_KINDS and score >= 4):
        return "MEDIUM"
    return "LOW"


def _suggested_test_command(lang: str) -> list[str]:
    if lang == "python":
        return ["pytest -q"]
    if lang in ("typescript", "javascript"):
        return ["npm test"]
    if lang == "rust":
        return ["cargo test"]
    if lang == "go":
        return ["go test ./..."]
    return []


def target_to_pack(
    repo: str,
    target: Mapping[str, Any],
    *,
    run_id: str = "verification-targets",
    detected_at: str = "",
) -> agent_pack.AgentCodingPack:
    """Build an :class:`agent_pack.AgentCodingPack` (``kind='verification'``) for one ranked target."""
    clean_repo = _one_line(repo, limit=120)
    path = _one_line(target.get("path"), limit=400)
    symbol = _one_line(target.get("symbol") or path, limit=160)
    target_kind = _one_line(target.get("kind") or "property", limit=60)
    lang = _one_line(target.get("language") or vt.language(path) or "python", limit=40)
    raw_score = target.get("score")
    score = int(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else vt.MIN_SCORE
    line_no_raw = target.get("start_line") or target.get("line")
    if not isinstance(line_no_raw, int) or isinstance(line_no_raw, bool) or line_no_raw < 1:
        sigs = target.get("signals")
        first_sig = sigs[0] if isinstance(sigs, list) and sigs and isinstance(sigs[0], Mapping) else {}
        s_line = first_sig.get("line")
        line_no = int(s_line) if isinstance(s_line, int) and not isinstance(s_line, bool) and s_line >= 1 else 1
    else:
        line_no = line_no_raw

    raw_tool = target.get("tool")
    tool_info: Mapping[str, Any] = raw_tool if isinstance(raw_tool, Mapping) else {}
    tool_name = _one_line(tool_info.get("name") or "hypothesis", limit=80)
    tool_how = _one_line(tool_info.get("how") or "", limit=300)
    prop_text = _one_line(target.get("property") or "", limit=400)
    spec_text = _one_line(target.get("spec") or "", limit=300)

    raw_signals_val = target.get("signals")
    raw_signals: list[Any] = raw_signals_val if isinstance(raw_signals_val, list) else []
    clean_signals: list[dict[str, Any]] = []
    signal_lines: list[str] = []
    for sig in raw_signals[:10]:
        if not isinstance(sig, Mapping):
            continue
        s_name = _one_line(sig.get("signal"), limit=80)
        s_ln = sig.get("line")
        ln_val = int(s_ln) if isinstance(s_ln, int) and not isinstance(s_ln, bool) and s_ln >= 1 else line_no
        if s_name:
            clean_signals.append({"signal": s_name, "line": ln_val})
            signal_lines.append(f"{s_name} (L{ln_val})")

    pid = pack_id_for(clean_repo, path, symbol, target_kind)
    sev = _severity_for(target_kind, score)
    stamp = detected_at or utc_now_iso()
    norm_score = round(min(0.95, 0.35 + 0.08 * max(0, score)), 3)

    desc_parts = [
        f"Deterministic verification target ({target_kind}, score={score}, language={lang}) at {path}:{line_no} ({symbol}).",
    ]
    if prop_text:
        desc_parts.append(f"Candidate invariant / property: {prop_text}")
    if tool_how:
        desc_parts.append(f"Suggested approach ({tool_name}): {tool_how}")
    if signal_lines:
        desc_parts.append("Detected signals: " + ", ".join(signal_lines))
    if spec_text:
        desc_parts.append(f"Optional formal spec note: {spec_text}")

    recommendation = (
        f"Add an executable {tool_name} property-based or stateful model test covering {symbol} in {path}"
        + (f" ({prop_text})" if prop_text else "")
        + ". Use non-trivial input generators (never a constant-only strategy) and assert the invariant across "
        "generated sequences/inputs. If your property test uncovers a real latent defect on dev, fix the defect "
        "in the same patch so the test fails on dev and passes with the fix."
    )

    criteria = [
        (
            f"Adds or extends a test file naming {PurePosixPath(path).stem or 'target'} (or listed in pack_tests) "
            f"with a genuine {tool_name} property or stateful model test."
        ),
        (
            "Generators explore non-trivial inputs/transitions (not constant-only strategies or max_examples <= 1) "
            "and assert explicit domain invariants."
        ),
        (
            "The test suite runs and passes in validate_patch (resolving with Evidence: property, or Evidence: repro "
            "when the patch also fixes a latent bug uncovered on dev)."
        ),
    ]

    return agent_pack.AgentCodingPack(
        work_item_id=pid,
        kind=PACK_KIND,
        priority={"severity": sev, "score": norm_score},
        repo={"name": clean_repo, "path": "", "base_branch": "dev"},
        location={
            "file_path": path,
            "line": line_no,
            "symbol": symbol,
            "evidence": "\n".join(desc_parts),
        },
        narrative={
            "title": f"Add {tool_name} property test for {symbol} ({target_kind})",
            "finding_type": PACK_KIND,
            "description": "\n".join(desc_parts),
            "recommendation": recommendation,
            "acceptance_criteria": criteria,
        },
        governance={
            "verification_target": {
                "target_kind": target_kind,
                "language": lang,
                "tool": tool_name,
                "score": score,
                "property": prop_text,
                "signals": clean_signals,
            }
        },
        verification={
            "suggested_test_commands": _suggested_test_command(lang),
        },
        provenance={
            "source": "verification_targets",
            "run_id": _one_line(run_id, limit=120) or "verification-targets",
            "detected_at": stamp,
        },
    )


def _material(doc: Mapping[str, Any]) -> Any:
    """Material pack fields compared before rewriting an existing active/closed verification pack."""
    raw_pri = doc.get("priority")
    pri: Mapping[str, Any] = raw_pri if isinstance(raw_pri, Mapping) else {}
    raw_loc = doc.get("location")
    loc: Mapping[str, Any] = raw_loc if isinstance(raw_loc, Mapping) else {}
    raw_nar = doc.get("narrative")
    nar: Mapping[str, Any] = raw_nar if isinstance(raw_nar, Mapping) else {}
    raw_gov = doc.get("governance")
    gov: Mapping[str, Any] = raw_gov if isinstance(raw_gov, Mapping) else {}
    raw_vt = gov.get("verification_target")
    vt_meta: Mapping[str, Any] = raw_vt if isinstance(raw_vt, Mapping) else {}
    return (
        pri.get("severity"),
        pri.get("score"),
        loc.get("file_path"),
        loc.get("line"),
        loc.get("symbol"),
        nar.get("title"),
        nar.get("description"),
        nar.get("recommendation"),
        vt_meta.get("score"),
        vt_meta.get("property"),
    )


def _load_existing_verification_packs(
    out: Path,
    wanted_repos: set[str],
    *,
    dry_run: bool,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Load existing ``kind='verification'`` packs by ``repo -> id -> dict``, surviving missing or corrupt ``INDEX.json``."""
    existing_by_repo: dict[str, dict[str, dict[str, Any]]] = {}
    seen_ids: set[str] = set()

    def _record(doc: dict[str, Any] | None, fallback_id: str = "") -> None:
        if not isinstance(doc, dict) or doc.get("kind") != PACK_KIND:
            return
        pid = str(doc.get("work_item_id") or fallback_id).strip()
        repo_block = doc.get("repo")
        rname = str(repo_block.get("name") or "").strip() if isinstance(repo_block, Mapping) else ""
        if not pid or not rname or pid in seen_ids:
            return
        if wanted_repos and rname not in wanted_repos:
            return
        seen_ids.add(pid)
        existing_by_repo.setdefault(rname, {})[pid] = doc

    if not dry_run:
        # list_packs rebuilds INDEX.json from YAML files if missing or unreadable (caller holds pack_lock).
        for entry in agent_pack.list_packs(out, kind=PACK_KIND, limit=1_000_000):
            pid = str(entry.get("id") or "").strip()
            rname = str(entry.get("repo") or "").strip()
            if not pid or (wanted_repos and rname not in wanted_repos):
                continue
            _record(agent_pack.load_pack(out, pid), fallback_id=pid)
        pdir = agent_pack.packs_dir(out)
        if pdir.is_dir():
            for yml in sorted(pdir.glob("pack-verify-*.yaml")):
                if yml.stem not in seen_ids:
                    _record(agent_pack.load_pack(out, yml.stem), fallback_id=yml.stem)
    else:
        idx_file = agent_pack.index_path(out)
        idx_ok = False
        if idx_file.is_file():
            try:
                idx_doc = json.loads(read_text_lenient(idx_file))
                idx_packs = idx_doc.get("packs") if isinstance(idx_doc, Mapping) else None
                if isinstance(idx_packs, list):
                    idx_ok = True
                    for entry in idx_packs:
                        if not isinstance(entry, Mapping) or entry.get("kind") != PACK_KIND:
                            continue
                        pid = str(entry.get("id") or "").strip()
                        rname = str(entry.get("repo") or "").strip()
                        if not pid or (wanted_repos and rname not in wanted_repos):
                            continue
                        _record(agent_pack.load_pack(out, pid), fallback_id=pid)
            except (OSError, ValueError):
                idx_ok = False
        if not idx_ok:
            pdir = agent_pack.packs_dir(out)
            if pdir.is_dir():
                for yml in sorted(pdir.glob("pack-verify-*.yaml")):
                    _record(agent_pack.load_pack(out, yml.stem), fallback_id=yml.stem)

    return existing_by_repo


def sync_packs(
    output_dir: str | Path,
    report: Mapping[str, Any] | None = None,
    *,
    repos: Iterable[str] | None = None,
    min_score: int = vt.MIN_SCORE,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Open, refresh, reopen, or mark ``obsolete`` ``kind='verification'`` packs from *report*."""
    out = Path(output_dir)
    rep = dict(report) if isinstance(report, Mapping) else (vt.load_report(out) or {})
    raw_repos = rep.get("repos")
    if raw_repos is None:
        raise ValueError("verification-targets report has no 'repos' mapping; run `ai-audit verification-targets` first")
    if not isinstance(raw_repos, Mapping):
        raise TypeError("verification-targets report 'repos' entry must be a mapping")
    repos_map = raw_repos

    wanted_repos = {str(r).strip() for r in repos if str(r).strip()} if repos else set()
    generated_at = _one_line(rep.get("generated_at") or "", limit=64) or utc_now_iso()

    def _run_sync() -> dict[str, Any]:
        existing_by_repo = _load_existing_verification_packs(out, wanted_repos, dry_run=dry_run)
        opened: list[str] = []
        updated: list[str] = []
        unchanged: list[str] = []
        reopened: list[str] = []
        obsoleted: list[str] = []
        kept_closed: list[str] = []
        unread_repos: list[str] = []
        touched_packs: list[agent_pack.AgentCodingPack] = []

        for repo_name, repo_data in sorted(repos_map.items()):
            if wanted_repos and repo_name not in wanted_repos:
                continue
            if not isinstance(repo_data, Mapping):
                continue
            repo_status = str(repo_data.get("status") or "").strip().lower()
            if repo_data.get("error") or repo_status not in ("", "read"):
                unread_repos.append(str(repo_name))
                continue

            raw_targets_val = repo_data.get("targets")
            raw_targets: list[Any] = raw_targets_val if isinstance(raw_targets_val, list) else []
            active_ids: set[str] = set()
            repo_existing = existing_by_repo.get(repo_name, {})

            for tgt in raw_targets:
                if not isinstance(tgt, Mapping):
                    continue
                sc = tgt.get("score")
                score_val = int(sc) if isinstance(sc, (int, float)) and not isinstance(sc, bool) else 0
                if score_val < min_score:
                    continue
                tgt_path = _one_line(tgt.get("path"), limit=400)
                lang = _one_line(tgt.get("language") or vt.language(tgt_path) or "python", limit=40).lower()
                if lang not in SUPPORTED_PACK_LANGUAGES:
                    continue
                pack = target_to_pack(repo_name, tgt, detected_at=generated_at)
                pid = pack.work_item_id
                active_ids.add(pid)
                old = repo_existing.get(pid)
                old_status = str((old or {}).get("status") or "")

                if old is None:
                    opened.append(pid)
                    if not dry_run:
                        agent_pack.write_pack(pack, out, preserve_status=True)
                        touched_packs.append(pack)
                elif old_status == "obsolete" and not ((old or {}).get("governance") or {}).get(person_close.KEY):
                    reopened.append(pid)
                    if not dry_run:
                        # write_pack(..., preserve_status=True) carries over history and reopens 'obsolete' -> 'open'
                        agent_pack.write_pack(pack, out, preserve_status=True)
                        refreshed = agent_pack.load_pack(out, pid)
                        if isinstance(refreshed, dict) and refreshed.get("status") == "obsolete":
                            refreshed = agent_pack.update_pack_status(
                                out,
                                pid,
                                "open",
                                "reported again by verification-targets on origin/dev",
                                expect=("obsolete",),
                            )
                        if isinstance(refreshed, dict):
                            touched_packs.append(agent_pack.AgentCodingPack.from_dict(refreshed, fallback_id=pid))
                elif old_status in person_close.CLOSED:  # "obsolete" here is a person's close
                    kept_closed.append(pid)
                    if not dry_run and _material(old) != _material(pack.to_dict()):
                        agent_pack.write_pack(pack, out, preserve_status=True)
                        refreshed = agent_pack.load_pack(out, pid)
                        if isinstance(refreshed, dict):
                            touched_packs.append(agent_pack.AgentCodingPack.from_dict(refreshed, fallback_id=pid))
                elif _material(old) != _material(pack.to_dict()):
                    updated.append(pid)
                    if not dry_run:
                        agent_pack.write_pack(pack, out, preserve_status=True)
                        refreshed = agent_pack.load_pack(out, pid)
                        if isinstance(refreshed, dict):
                            touched_packs.append(agent_pack.AgentCodingPack.from_dict(refreshed, fallback_id=pid))
                else:
                    unchanged.append(pid)

            # Only auto-obsolete untouched 'open' packs (never 'unverified', 'claimed', or 'in_progress')
            for old_id, old_doc in sorted(repo_existing.items()):
                if old_id in active_ids:
                    continue
                old_st = str(old_doc.get("status") or "open")
                # one a person reopened since this report was made waits for a newer one
                if old_st == "open" and not person_close.reopened_after(old_doc.get("status_history"), rep.get("generated_at")):
                    obsoleted.append(old_id)
                    if not dry_run:
                        agent_pack.update_pack_status(
                            out,
                            old_id,
                            "obsolete",
                            "verification-targets report no longer ranks this target on origin/dev",
                            expect=("open",),
                        )

        if not dry_run and touched_packs:
            idx_file = agent_pack.index_path(out)
            if idx_file.is_file():
                agent_pack.upsert_index_entries(out, touched_packs)
            else:
                agent_pack.rebuild_index(out)

        return {
            "opened": opened,
            "updated": updated,
            "unchanged": unchanged,
            "reopened": reopened,
            "obsoleted": obsoleted,
            "kept_closed": kept_closed,
            "unread_repos": unread_repos,
            "dry_run": dry_run,
        }

    if dry_run:
        return _run_sync()
    with agent_pack.pack_lock(out):
        return _run_sync()
