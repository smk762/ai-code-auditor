#!/usr/bin/env python3
"""Build the full agent pack loop: scan → world model → specialist packs.

Usage:
    python scripts/emit_agent_packs.py [--limit 30] [--no-rag] [--quick]

Slim RAG ingest is on by default; disable with --no-rag or AI_AUDIT_PACK_RAG_INGEST=0.
Agent-set pack statuses (claimed/in_progress/resolved/wontfix) survive a re-emit.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# first: importing auditor.config loads .env and the profile, before anything binds the findings DB
from auditor.config import load_architecture_rules, load_ecosystem_config
from auditor.agent_pack import (
    architecture_findings,
    emit_packs_from_violations,
    emit_world_model_packs,
    ingest_packs_to_rag,
    list_packs,
    pack_rag_ingest_enabled,
    rebuild_index,
    restore_pack_lifecycle,
    snapshot_pack_lifecycle,
)
from auditor.repo_resolver import resolve_repo_path
from auditor.repo_scanner import scan_repo
from conductor.publish import public_base_url
from ecosystem.arch_contracts import ROLE_KEY
from ecosystem.architecture_engine import ArchitectureEngine
from ecosystem.call_graph_analyzer import analyze_call_graph, violations_from_edges
from patterns.service_role_violations import detect_competing_providers, detect_ui_in_worker


# Kinds this script rebuilds from scratch. Packs from findings (nightly, diff_audit, ask, conductor
# missions) come from runs this script doesn't repeat, so it must leave them, and their claims, alone.
OWNED_KINDS = frozenset({"world_model", "architecture", "extraction"})


def remove_owned_packs(out: Path, keep: frozenset[str] | set[str] | None = None) -> int:
    """Delete the packs this script re-emits (YAML + brief), except those in *keep* (the ids this
    run emitted), so stale ones don't linger. Omitting *keep* (``None``) deletes nothing."""
    if keep is None:
        return 0
    import yaml

    removed = 0
    for path in (out / "agent_packs").glob("pack-*.yaml"):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError):  # ValueError: bad UTF-8
            continue
        if not isinstance(data, dict):  # a foreign or hand-edited file: not ours to judge
            continue
        wid = data.get("work_item_id", path.stem)
        if not isinstance(wid, str):
            continue
        if data.get("kind") in OWNED_KINDS and wid not in keep:
            path.unlink(missing_ok=True)
            path.with_suffix(".md").unlink(missing_ok=True)
            removed += 1
    return removed


# Architecture rules checked by reading repo files (call graph, service roles), not from the graph db:
# a run that skips them (--quick) or can't scan a repo has no evidence their issues there are gone.
FILE_RULES = frozenset({"call_graph_violation", "ui_in_worker", "competing_providers"})


def skipped_rules(rules: dict) -> set[str]:
    """The rules only the ecosystem run (pipelines/ecosystem_audit.py) evaluates: ``forbid`` rules need the repos'
    imports, domain boundaries need the duplicate clusters. No run of this script has evidence on them, and the
    ecosystem run itself closes the open ones whose issue is gone."""
    return {str(r.get("name") or "unnamed_rule") for r in rules.get("rules") or [] if r.get(ROLE_KEY)} | {
        "domain_boundary_violation"}


def unjudged_packs(out: Path, repos: set[str] | None, skipped: set[str]) -> set[str]:
    """Ids of architecture packs this run can't judge: those from a rule in *skipped*, and those from
    :data:`FILE_RULES` in *repos* (every repo when None)."""
    import yaml

    ids = set()
    for path in (out / "agent_packs").glob("pack-*.yaml"):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError, yaml.YAMLError):
            continue
        if not isinstance(data, dict) or data.get("kind") != "architecture":
            continue
        narrative, repo, impact = (v if isinstance(v := data.get(k), dict) else {}
                                   for k in ("narrative", "repo", "impact"))
        rule = str(narrative.get("finding_type") or "")
        touched = {str(repo.get("name") or ""), *map(str, impact.get("impacted_repos") or [])}
        if rule in skipped or (rule in FILE_RULES and (repos is None or touched & repos)):
            ids.add(str(data.get("work_item_id") or path.stem))
    return ids


# list_packs stops at `limit` and does not say the listing was cut. A single capped call
# would drop every pack past the cap with no error; page until a short page instead.
_LOAD_PAGE = 10_000


def _load_packs(out: Path) -> list:
    """Reload every emitted pack from disk (picks up restored status)."""
    from auditor.agent_pack import AgentCodingPack, load_pack

    packs = []
    offset = 0
    while True:
        page = list_packs(out, limit=_LOAD_PAGE, offset=offset)
        for entry in page:
            data = load_pack(out, str(entry.get("id") or ""))
            if data:
                packs.append(AgentCodingPack.from_dict(data))
        if len(page) < _LOAD_PAGE:
            return packs
        offset += len(page)


def _resolve_repo_paths(repos) -> dict[str, Path]:
    repo_paths: dict[str, Path] = {}
    for r in repos:
        try:
            repo_paths[r.name] = resolve_repo_path(r)
        except Exception as exc:  # noqa: BLE001 — one unresolvable repo must not stop the emit
            print(f"  skipping {r.name}: can't resolve its path: {exc}")
            continue
    return repo_paths


def _emit_owned(args, cfg, out: Path, base: str) -> set[str]:
    """Emit the world-model, architecture and extraction packs; the ids emitted."""
    print("=== 1. Compressed world model ===")
    world: list = []
    if not args.no_world:
        world = emit_world_model_packs(
            output_dir=out,
            run_id="emit-packs-manual",
            public_base_url=base,
            ingest_rag=False,
            include_repos=True,
        )
        print(f"  world_model packs: {len(world)}")
    else:
        # skipping regeneration is no evidence the world model changed: keep the packs already there
        world = [SimpleNamespace(work_item_id=str(e.get("id")))
                 for e in list_packs(out, kind="world_model", limit=1_000_000)]

    print("=== 2. Specialist packs (architecture) ===")
    rules = load_architecture_rules()
    engine = ArchitectureEngine(rules=rules)
    violations = engine.evaluate()
    print(f"  graph rule violations: {len(violations)}")

    # Repos the file-read checks (call graph, roles) didn't cover this run; None means every repo
    # (--quick). Their packs from those checks can't be judged gone, so they are kept below.
    unchecked: set[str] | None = None
    if not args.quick:
        repo_files: dict[str, list[Path]] = {}
        for repo in cfg.repos:
            if not repo.enabled:
                continue
            try:
                files = scan_repo(repo)
                if files:
                    repo_files[repo.name] = files
            except Exception as exc:  # noqa: BLE001 — a repo that can't be scanned is skipped
                print(f"  skip scan {repo.name}: {exc}")
        unchecked = {r.name for r in cfg.repos if r.enabled and r.name not in repo_files}

        if repo_files:
            observed = analyze_call_graph(
                repo_files=repo_files,
                call_graph_rules=rules.get("call_graph_rules", {}),
            )
            call_v = violations_from_edges(observed)
            role_v = detect_ui_in_worker(
                repo_files=repo_files,
                service_roles=rules.get("service_roles", []),
            ) + detect_competing_providers(
                repo_files=repo_files,
                service_roles=rules.get("service_roles", []),
            )
            violations = violations + call_v + role_v
            print(f"  call-graph: {len(call_v)}; role: {len(role_v)}")

    repo_paths = _resolve_repo_paths(cfg.repos)

    arch = emit_packs_from_violations(
        violations,
        output_dir=out,
        run_id="emit-packs-manual",
        public_base_url=base,
        ingest_rag=False,
        repo_paths=repo_paths,
        limit=args.limit,
    )
    print(f"  architecture packs: {len(arch)}")
    # --limit caps the packs written, not the issues reported: one past the cap is still live
    # and its pack (status, history) must survive remove_owned_packs
    reported_arch = {f.id for f in architecture_findings(violations)}
    unjudged = unjudged_packs(out, unchecked, skipped_rules(rules))
    if unjudged:
        print(f"  keeping {len(unjudged)} architecture packs this run didn't check")
    reported_arch |= unjudged

    print("=== 3. Specialist packs (extraction: approved candidates only) ===")
    from auditor.extraction import sync_packs

    ext = sync_packs(out, repo_paths, public_base_url=base, run_id="emit-packs-manual")
    print(f"  extraction packs: {ext}")
    # Extraction packs come from approvals, not this run: keep every approved one, and any an agent
    # holds or closed, so only open/obsolete leftovers of the old unapproved emit are removed.
    extraction = {str(e.get("id")) for e in list_packs(out, kind="extraction", limit=1_000_000)
                  if e.get("status") not in ("open", "obsolete")} | set(ext["left"])
    return {p.work_item_id for p in (*world, *arch)} | reported_arch | extraction


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=40, help="Max specialist packs from violations")
    parser.add_argument(
        "--ingest-rag",
        action="store_true",
        help="(default; kept for compatibility) ingest slim pack docs into RAG",
    )
    parser.add_argument("--no-rag", action="store_true", help="Skip RAG ingest")
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Skip per-repo call-graph / role scans (graph rules only)",
    )
    parser.add_argument(
        "--no-world",
        action="store_true",
        help="Skip compressed world-model packs",
    )
    parser.add_argument(
        "--no-shared-helpers",
        action="store_true",
        help="Skip distiller shared-helper cortex_dedupe packs",
    )
    args = parser.parse_args()

    cfg = load_ecosystem_config()
    base = public_base_url()
    out = Path(cfg.output_dir)
    ingest_rag = pack_rag_ingest_enabled(False if args.no_rag else True)
    lifecycle = snapshot_pack_lifecycle(out)

    try:
        emitted = _emit_owned(args, cfg, out, base)
    except BaseException:
        # nothing was deleted, and re-emitted packs kept their status (write_pack carries it over):
        # just make the index match what is on disk
        rebuild_index(out, public_base_url=base)
        raise
    # only now, after every stage succeeded, drop owned packs this run no longer produces
    removed = remove_owned_packs(out, keep=emitted)
    print(f"Removed {removed} stale world-model/architecture/extraction packs; finding packs are kept")

    restored = restore_pack_lifecycle(out, lifecycle, public_base_url=base)
    if restored:
        print(f"  restored lifecycle status on {restored} packs")

    from auditor.class_packs import emit as emit_class_packs

    print(f"Class packs: {emit_class_packs(out, public_base_url=base)}")
    if not args.no_shared_helpers:
        from auditor.shared_helper_packs import REPORT_NAME as SHARED_HELPERS_REPORT
        from auditor.shared_helper_packs import sync_from_report as sync_shared_helper_packs

        if (out / SHARED_HELPERS_REPORT).is_file():
            sh_res = sync_shared_helper_packs(
                out,
                repo_paths=_resolve_repo_paths(cfg.repos),
                public_base_url=base,
                run_id="emit-packs-manual",
                rebuild=False,
            )
            print(f"Shared helper packs: {sh_res}")
    idx = rebuild_index(out, public_base_url=base)

    if ingest_rag:
        # One ingest of the final pack set (status restored, class packs emitted), so RAG
        # metadata matches the YAML.
        result = ingest_packs_to_rag(_load_packs(out), output_dir=out, full=True)
        print(f"  RAG ingest: {result}")
    print(
        f"\nDone. total={idx['count']} "
        f"world_model={len(idx.get('layers', {}).get('world_model', []))} "
        f"specialist={len(idx.get('layers', {}).get('specialist', []))} "
        f"kinds={idx.get('kind_counts')}"
    )
    print("World model samples:")
    for entry in list_packs(out, layer="world_model", limit=5):
        print(f"  [world] {entry.get('id')}  {(entry.get('title') or '')[:60]}")
    print("Specialist samples:")
    for entry in list_packs(out, layer="specialist", limit=8):
        print(
            f"  [{entry.get('kind')}] {entry.get('severity') or '?':8} "
            f"{entry.get('repo') or '':20} {entry.get('id')}"
        )
    from auditor.pack_savings import refresh_quietly

    print(f"Pack savings: {refresh_quietly(out)}")
    print(f"Discover: {base}/audit/packs")
    print(f"Bundle: {base}/audit/packs/bundle?repo=<name>")
    print(f"World model: {base}/audit/packs?kind=world_model")


if __name__ == "__main__":
    main()
