from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor.archive import archive_reports
from auditor.auth import enforce_cli_role
from auditor.config import load_architecture_rules, load_ecosystem_config
from auditor.contracts import CodeUnit
from auditor.locks import pipeline_lock
from auditor.persistence import (
    completed_repos_for_run,
    recent_findings,
    record_run_finish,
    record_run_progress,
    record_run_start,
    upsert_repo_run,
    write_checkpoint,
)
from auditor.proc import end_with_parent
from auditor.repo_scanner import scan_repo
from auditor.chunker import extract_code_units
from auditor.reporter import (
    write_architecture_violations,
    write_extraction_candidates_markdown,
    write_extraction_candidates_yaml,
)
from auditor.runtime import RunMetadata, require_auth, setup_logging, write_run_metadata
from auditor.retry import with_retries
from auditor.settings import get_settings
from auditor.service_topology import write_service_topology
from ecosystem.arch_contracts import repo_dependencies
from ecosystem.architecture_engine import ArchitectureEngine
from ecosystem.graph_builder import GraphBuilder
from ecosystem.call_graph_analyzer import analyze_call_graph, violations_from_edges
from ecosystem.unread import unread_files
from patterns.boundary_violation_detector import detect_boundary_violations
from patterns.extraction_candidate_builder import collect_git_metrics, detect_duplicate_clusters
from patterns.pattern_clusterer import cluster_patterns
from patterns.service_role_violations import detect_competing_providers, detect_ui_in_worker
from patterns.pattern_feedback import write_pattern_report
from patterns.pattern_miner import mine_patterns
from patterns.pattern_proposer import propose_extraction_candidates, propose_patterns
from patterns.pattern_scorer import score_pattern_prevalence
from semantic.embedding_index import EmbeddingIndex

logger = logging.getLogger(__name__)


def _write_ecosystem_report(
    output_dir: str,
    unit_count: int,
    violation_count: int,
    proposal_count: int,
    extraction_candidate_count: int,
    repos: list[str],
) -> Path:
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    report = out / "ecosystem_report.md"
    health_score = max(0, 100 - (violation_count * 5))
    lines = [
        "# Ecosystem Report",
        "",
        f"- Ecosystem Health Score: {health_score}%",
        f"- Repositories scanned: {len(repos)}",
        f"- Code units indexed: {unit_count}",
        f"- Architecture violations: {violation_count}",
        f"- Pattern proposals: {proposal_count}",
        f"- Extraction candidates: {extraction_candidate_count}",
        "",
        "Service topology: [service_topology.html](service_topology.html)",
        "",
    ]
    report.write_text("\n".join(lines), encoding="utf-8")
    return report


def _scan_and_extract(
    repos: list,
    meta: RunMetadata,
    completed: set[str],
    all_units: list[CodeUnit],
    repo_roots: dict[str, str],
    repo_files: dict[str, list],
) -> None:
    """Scan each repo and extract its code units into *all_units* / *repo_roots* / *repo_files*.

    A repo's results are added only once the whole repo has succeeded: one that fails part
    way is recorded as failed and contributes nothing, so later stages never mix its partial
    units into the graph, embeddings and reports.

    A repo already in *completed* (a resumed run) is scanned again rather than skipped: the
    graph, the embedding index (rebuilt from *all_units*) and the reports are built only from
    what this call collects, so a skipped repo would vanish from all of them. Scanning and
    extraction are local and cheap; nothing expensive was checkpointed to restore instead."""
    for i, repo in enumerate(repos, start=1):
        if repo.name in completed:
            logger.info("Repo %s finished before the resume; reloading its units", repo.name)
        logger.info("Scanning repo %s (%d / %d) …", repo.name, i, len(repos))
        try:
            files = with_retries(lambda repo=repo: scan_repo(repo), retries=3, base_delay_s=1.0)
            root = ""
            if files:
                root = str(Path(files[0]).resolve().parent)
                for parent in Path(files[0]).resolve().parents:
                    if (parent / ".git").exists():
                        root = str(parent)
                        break
            units: list[CodeUnit] = []
            for file_path in files:
                units.extend(extract_code_units(repo.name, file_path))
        except Exception as repo_exc:  # one bad repo must not stop the ecosystem pass
            logger.warning("ecosystem audit: %s failed: %s", repo.name, repo_exc, exc_info=True)
            upsert_repo_run(meta.run_id, repo.name, "failed", attempts=1, error_message=str(repo_exc))
            write_checkpoint("ecosystem-audit", meta.run_id, repo.name, "failed", {"error": str(repo_exc)})
            meta.add_error(f"{repo.name}: {repo_exc}")
            record_run_progress(meta)
            continue
        if files:
            repo_roots[repo.name] = root
            repo_files[repo.name] = files
        all_units.extend(units)
        meta.scanned_repos.append(repo.name)
        meta.scanned_files += len(files)
        meta.code_units += len(units)
        upsert_repo_run(meta.run_id, repo.name, "completed", attempts=1)
        write_checkpoint("ecosystem-audit", meta.run_id, repo.name, "completed", {"files": len(files)})
        record_run_progress(meta)


def run() -> None:
    from auditor.profile import refuse

    refuse("the ecosystem run")  # public or suite-only (auditor/profile.py)
    cfg = load_ecosystem_config()
    setup_logging(level=cfg.log_level, log_file_path=cfg.log_file_path, output_dir=cfg.output_dir)
    rules = load_architecture_rules()

    # AI_AUDIT_RUN_ID lets the audit API pre-assign the run_id so it can
    # insert a DB record and return it to callers before the pipeline starts.
    forced_run_id = os.getenv("AI_AUDIT_RUN_ID", "")
    meta = RunMetadata.start("ecosystem-audit", run_id=forced_run_id)
    meta.repos_total = len(cfg.repos)

    # Everything from setup on runs inside the try, so a failure in setup (opening the graph DB,
    # settings) still records the run as finished.
    graph: GraphBuilder | None = None
    try:
        if api_pid := os.getenv("AI_AUDIT_API_PID", ""):
            # Started by the audit API, whose cap and cancel are all that stop this run: don't outlive it.
            end_with_parent(int(api_pid))
        all_units: list[CodeUnit] = []
        repo_roots: dict[str, str] = {}
        repo_files: dict[str, list] = {}
        graph = GraphBuilder(cfg.graph_db_path)
        settings = get_settings()
        require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=os.getenv("AI_AUDIT_AUTH_CODE_INPUT", ""))
        enforce_cli_role(cfg.auth_mode, os.getenv("AI_AUDIT_AUTH_TOKEN", ""), "admin", "pipeline:ecosystem-run")
        logger.info("Recording run %s in database …", meta.run_id)
        record_run_start(meta.run_id, "ecosystem-audit")
        meta.current_stage = "scan_and_extract"
        record_run_progress(meta)
        logger.info(
            "Acquiring distributed pipeline lock (set REDIS_URL to a reachable host; "
            "or rely on no-lock fallback if REDIS_LOCK_REQUIRED is not set) …"
        )
        # The API's run id is the lock's token, so the API can free the lock of a run it had to kill.
        with pipeline_lock("ecosystem-audit", ttl_s=7200, token=forced_run_id) as lock:
            logger.info("Pipeline lock step complete — starting scan of %d repo(s) …", len(cfg.repos))
            resume_run_id = os.getenv("AI_AUDIT_RESUME_RUN_ID", "")
            completed = completed_repos_for_run("ecosystem-audit", resume_run_id) if resume_run_id else set()
            t0 = time.monotonic()
            _scan_and_extract(cfg.repos, meta, completed, all_units, repo_roots, repo_files)
            meta.mark_stage("scan_and_extract", int((time.monotonic() - t0) * 1000), status="partial_success" if meta.errors else "success")
            lock.ensure_held()  # each stage writes shared state: stop as soon as the lock is gone
            meta.current_stage = "graph_and_embedding_index"
            record_run_progress(meta)
            logger.info(
                "Building graph and embedding index (%d code units) …",
                len(all_units),
            )

            t1 = time.monotonic()
            graph.upsert_code_units(all_units)
            embedding_index = EmbeddingIndex(cfg.embedding_index_path)
            ok, reason = embedding_index.health_check()
            if not ok and settings.embedder_healthcheck_required:
                raise RuntimeError(f"Embedding provider health check failed: {reason}")
            embedding_index.rebuild(all_units)
            meta.mark_stage("graph_and_embedding_index", int((time.monotonic() - t1) * 1000))
            lock.ensure_held()  # each stage writes shared state: stop as soon as the lock is gone
            meta.current_stage = "pattern_mining"
            record_run_progress(meta)
            logger.info("Pattern mining and duplicate detection …")

            t2 = time.monotonic()
            mined = mine_patterns(all_units)
            clusters = cluster_patterns(mined)
            scores = score_pattern_prevalence(clusters)
            proposals = propose_patterns(scores)
            write_pattern_report(proposals, output_dir=cfg.output_dir)

            duplicate_clusters = detect_duplicate_clusters(all_units)
            findings = recent_findings(limit=2000)
            git_metrics = {
                cluster["cluster_id"]: collect_git_metrics(cluster, repo_roots)
                for cluster in duplicate_clusters
            }
            extraction_candidates = propose_extraction_candidates(
                duplicate_clusters=duplicate_clusters,
                graph=graph,
                audit_findings=findings,
                git_metrics=git_metrics,
            )
            from auditor.extraction import (
                group_candidates,
                load_decisions,
                stabilize_ids,
            )

            try:
                decisions = load_decisions()
            except (OSError, ValueError) as exc:
                logger.warning("extraction decisions unreadable, ids matched on the last run only: %s", exc)
                decisions = {}
            reported = len(extraction_candidates)
            extraction_candidates = group_candidates(extraction_candidates, cfg.output_dir, decisions)
            logger.info("extraction: %d candidates reported, %d left after grouping", reported, len(extraction_candidates))
            stabilize_ids(extraction_candidates, cfg.output_dir, decisions)
            from auditor.extraction import annotate_copy_risk
            from auditor.trust_metrics import load_prs_cache

            try:
                annotate_copy_risk(extraction_candidates, repo_roots, load_prs_cache(cfg.output_dir))
            except Exception as exc:  # the candidates still go out, unranked by copy risk
                logger.warning("copy risk not computed: %s", exc, exc_info=True)
            write_extraction_candidates_yaml(extraction_candidates, output_dir=cfg.output_dir, ecosystem_name="smk-stack")
            write_extraction_candidates_markdown(extraction_candidates, output_dir=cfg.output_dir)
            meta.mark_stage("pattern_mining", int((time.monotonic() - t2) * 1000))
            lock.ensure_held()  # each stage writes shared state: stop as soon as the lock is gone
            meta.current_stage = "governance_and_reports"
            record_run_progress(meta)
            logger.info("Architecture / governance and report generation …")

            t3 = time.monotonic()
            unread = unread_files(repo_files, repo_roots)
            if unread:
                meta.extra["unread_files"] = unread
                logger.warning("files no architecture check could read: %s", unread)
            dependencies = repo_dependencies(repo_files, repo_roots, [r.name for r in cfg.repos])
            engine = ArchitectureEngine(graph=graph, rules=rules, dependencies=dependencies)
            violations = engine.evaluate()
            boundary_violations = detect_boundary_violations(
                duplicate_clusters=duplicate_clusters,
                domain_ownership=rules.get("domain_ownership", []),
                service_roles=rules.get("service_roles", []),
            )
            observed_call_edges = analyze_call_graph(
                repo_files=repo_files,
                call_graph_rules=rules.get("call_graph_rules", {}),
                service_roles=rules.get("service_roles", []),
            )
            call_graph_violations = violations_from_edges(observed_call_edges)
            service_role_violations = detect_ui_in_worker(
                repo_files=repo_files,
                service_roles=rules.get("service_roles", []),
            ) + detect_competing_providers(
                repo_files=repo_files,
                service_roles=rules.get("service_roles", []),
            )
            violations = violations + boundary_violations + call_graph_violations + service_role_violations
            meta.violations = len(violations)
            write_architecture_violations(violations, output_dir=cfg.output_dir)
            try:
                from auditor.agent_pack import (
                    architecture_findings,
                    emit_packs_from_violations,
                    emit_world_model_packs,
                    pack_rag_ingest_enabled,
                )
                from auditor.pack_gc import close_unreported_architecture
                from auditor.pack_gc import enabled as pack_gc_enabled
                from auditor.repo_resolver import resolve_repo_path
                from conductor.publish import public_base_url

                base = public_base_url()
                rag_ingest = pack_rag_ingest_enabled()
                world = emit_world_model_packs(
                    output_dir=cfg.output_dir,
                    run_id=meta.run_id,
                    public_base_url=base,
                    ingest_rag=rag_ingest,
                )
                repo_paths = {r.name: resolve_repo_path(r) for r in cfg.repos}
                packs = emit_packs_from_violations(
                    violations,
                    output_dir=cfg.output_dir,
                    run_id=meta.run_id,
                    public_base_url=base,
                    ingest_rag=rag_ingest,
                    repo_paths=repo_paths,
                )
                if pack_gc_enabled():
                    arch_gc = close_unreported_architecture(
                        cfg.output_dir,
                        architecture_findings(violations),
                        {name for name, files in repo_files.items() if files},
                        unread=unread,
                        public_base_url=base,
                    )
                    logger.info("architecture pack gc: %s",
                                {k: arch_gc[k] for k in ("planned", "closed", "by_rule", "held", "unknown")})
                from auditor.extraction import sync_packs

                ext = sync_packs(cfg.output_dir, repo_paths, public_base_url=base, run_id=meta.run_id)
                logger.info(
                    "agent packs: world_model=%d architecture=%d extraction=%s",
                    len(world),
                    len(packs),
                    {k: ext[k] for k in ("refreshed", "closed")},
                )
                from auditor.pack_savings import refresh_quietly

                logger.info("pack savings: %s", refresh_quietly(cfg.output_dir))
            except Exception:
                logger.exception("agent pack emission failed")
            write_service_topology(
                rules=rules,
                observed_edges=observed_call_edges,
                violations=violations,
                enabled_repos=[r.name for r in cfg.repos],
                output_dir=cfg.output_dir,
                run_metadata=meta,
            )

            _write_ecosystem_report(
                output_dir=cfg.output_dir,
                unit_count=len(all_units),
                violation_count=len(violations),
                proposal_count=len(proposals),
                extraction_candidate_count=len(extraction_candidates),
                repos=[r.name for r in cfg.repos],
            )
            archive_reports(cfg.output_dir, meta.run_id)
            meta.mark_stage("governance_and_reports", int((time.monotonic() - t3) * 1000))
            meta.finish("partial_success" if meta.errors else "success")
    except Exception as exc:
        meta.add_error(str(exc))
        meta.finish("failed")
        raise
    except BaseException as exc:
        # KeyboardInterrupt / SystemExit (a SIGTERM handler, a cancelled worker): the run must
        # still be recorded with a terminal status, not left looking like it is running.
        meta.add_error(f"interrupted: {type(exc).__name__}")
        meta.finish("cancelled")
        raise
    finally:
        # Each cleanup step on its own: one failing (the DB being down is a likely cause of the
        # original failure too) must neither skip the rest nor replace the exception in flight.
        run_json_path: Path | None = None
        if graph is not None:
            try:
                graph.close()
            except Exception:
                logger.exception("closing the graph DB failed")
        try:
            record_run_finish(meta, "ecosystem-audit")
        except Exception:
            logger.exception("recording the run finish for %s failed", meta.run_id)
        try:
            run_json_path = write_run_metadata(meta, output_dir=cfg.output_dir)
        except Exception:
            logger.exception("writing run metadata for %s failed", meta.run_id)
        report_dir = Path(cfg.output_dir).resolve()
        if meta.status in ("success", "partial_success"):
            logger.info(
                "Ecosystem audit finished (%s). Reports: %s (e.g. ecosystem_report.md) — run record: %s",
                meta.status,
                report_dir,
                run_json_path,
            )
        else:
            logger.error(
                "Ecosystem audit finished with status=%s. See %s and run metadata: %s",
                meta.status,
                report_dir,
                run_json_path,
            )


if __name__ == "__main__":
    run()
