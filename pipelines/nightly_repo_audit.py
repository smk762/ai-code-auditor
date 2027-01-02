from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from auditor import dropped_findings
from auditor.static_tools import recording_failures, recording_warnings
from auditor.aggregator import dedupe_findings
from auditor.archive import archive_reports
from auditor.auth import enforce_cli_role
from auditor.config import load_ecosystem_config
from auditor.job_models import Plan
from auditor.llm_client import LLMClient
from auditor.locks import pipeline_lock
from auditor.persistence import record_run_finish, record_run_start, store_findings, upsert_repo_run, write_checkpoint
from auditor.repo_auditor import run_repo_audit
from auditor.repo_resolver import head_commit, resolve_scan_root
from auditor.reporter import write_nightly_repo_report, write_security_report
from auditor.runtime import RunMetadata, require_auth, setup_logging, write_run_metadata
from auditor.retry import with_retries
from auditor.settings import get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Audited:
    """A repo whose audit finished: it counts as scanned only once the run's findings are stored."""

    name: str
    attempts: int
    units: int
    code: dict[str, str]  # the commit the scan read ({} when it could not be told)


def _mark_scanned(meta: RunMetadata, audited: list[_Audited]) -> None:
    """The findings are stored: every audited repo is scanned, whatever happens to the run after this."""
    for repo in audited:
        meta.scanned_repos.append(repo.name)
        if repo.code:
            meta.extra.setdefault("scanned_code", {})[repo.name] = repo.code
    for repo in audited:
        upsert_repo_run(meta.run_id, repo.name, "completed", attempts=repo.attempts)
        write_checkpoint("repo-audit", meta.run_id, repo.name, "completed", {"units": repo.units})


def _mark_not_stored(meta: RunMetadata, audited: list[_Audited]) -> None:
    """The run ended before its findings were stored: no audited repo counts as scanned."""
    error = "the run ended before this repo's findings were stored"
    for repo in audited:
        try:
            upsert_repo_run(meta.run_id, repo.name, "failed", attempts=repo.attempts, error_message=error)
            write_checkpoint("repo-audit", meta.run_id, repo.name, "failed", {"error": error})
        except Exception:  # often the DB that lost the findings: the run's own record must still be written
            logger.exception("nightly audit: %s not marked failed", repo.name)


def run(review_plan: Plan | None = None) -> None:
    """The nightly repo audit. *review_plan*: the model or mix the batch review runs (``repo-run --batch``)."""
    began = time.monotonic()
    from auditor.db import normalized_database_url
    from auditor.profile import check_db_bound

    check_db_bound(normalized_database_url)  # an audit profile's findings never go into another profile's DB (auditor/profile.py)
    cfg = load_ecosystem_config()
    setup_logging(level=cfg.log_level, log_file_path=cfg.log_file_path, output_dir=cfg.output_dir)
    meta = RunMetadata.start("repo-audit")
    all_findings = []
    audited: list[_Audited] = []
    stored = False
    drops = dropped_findings.Record(run_id=meta.run_id)  # candidates the scan drops, and why (#166)
    llm = LLMClient()
    settings = get_settings()
    try:
        require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=os.getenv("AI_AUDIT_AUTH_CODE_INPUT", ""))
        enforce_cli_role(cfg.auth_mode, os.getenv("AI_AUDIT_AUTH_TOKEN", ""), "admin", "pipeline:repo-run")
        ok, reason = llm.health_check()
        if not ok and settings.llm_healthcheck_required:
            raise RuntimeError(f"LLM health check failed: {reason}")

        record_run_start(meta.run_id, "repo-audit")
        batch_mode = os.getenv("AI_AUDIT_LLM_BATCH", "").strip().lower() in {"1", "true", "yes", "on"}
        prev_cache_only = os.environ.get("AI_AUDIT_LLM_CACHE_ONLY")
        prev_llm_cache_only = getattr(llm, "cache_only", False)
        with pipeline_lock("repo-audit", ttl_s=8 * 3600 if batch_mode else 7200) as lock:
            if batch_mode:
                from auditor.batch_review import prefetch_reviews

                # Review all uncached units via the Batches API first (half price); the
                # per-repo pass below then reads them from the cache and never calls the
                # model synchronously (misses — oversize / over budget / failed — are skipped).
                stats = prefetch_reviews(cfg.repos, **({"plan": review_plan} if review_plan else {}))
                logger.info("batch prefetch stats: %s", stats)
                # The pass below reads the cache of every model that may have reviewed a unit, not one model's.
                llm.reviewers = getattr(stats, "reviewers", ())
                if review_plan and (arms := getattr(stats, "arms", None)):
                    meta.extra["review_mix"] = {"mix": review_plan.mix.name if review_plan.mix else "", "arms": arms,
                                                "unrecorded": list(getattr(stats, "unrecorded", ()))}
                if oversize := getattr(stats, "oversize_units", None):
                    # No batch will ever take these (scan.max_unit_chars): named in the run's record every night
                    meta.extra["oversize_units"] = list(oversize)
                os.environ["AI_AUDIT_LLM_CACHE_ONLY"] = "1"
                # *llm* was built above and reads the variable only when it is built, and the pass below uses this
                # very client: without this line each miss is a full-price sync call.
                llm.cache_only = True
            try:
                t0 = time.monotonic()
                for repo in cfg.repos:
                    # Outside the per-repo except below: a lost lock ends the pass, it is not one repo's failure.
                    lock.ensure_held()
                    tries = [0]  # every call with_retries makes, not just the first
                    leases: list[dict] = []
                    attempt: list[dropped_findings.Record] = []
                    try:
                        unreviewed: set[str] = set()
                        static_failed: list[str] = []
                        static_warned: list[dict[str, str]] = []

                        def audit(repo=repo, unreviewed=unreviewed, tries=tries, leases=leases, attempt=attempt,
                                  static_failed=static_failed, static_warned=static_warned):
                            tries[0] += 1
                            unreviewed.clear()  # a retry starts over
                            static_failed.clear()
                            static_warned.clear()
                            attempt[:] = [dropped_findings.Record(run_id=meta.run_id)]  # and so do its drops
                            with (dropped_findings.recording(attempt[0]), recording_failures() as failed,
                                  recording_warnings() as warned):
                                try:
                                    return run_repo_audit(repo, llm=llm, unreviewed=unreviewed, lease_events=leases)
                                finally:
                                    static_failed.extend(failed)
                                    static_warned.extend(warned)
                        units, findings = with_retries(audit, retries=3, base_delay_s=1.0)
                        # Everything that can still fail runs before the repo joins *audited*, and it counts as
                        # scanned only after store_findings: a repo in scanned_repos whose findings were never
                        # stored would read as "all fixed" to pack GC and the trust metrics.
                        unreviewed_rel: list[str] = []
                        if unreviewed:
                            # Silence about these files proves nothing (pack GC, trust metrics).
                            from auditor.repo_paths import rel_path

                            unreviewed_rel = sorted({rel_path(repo.name, f) for f in unreviewed})
                        # The commit the scan read, so trust metrics only count findings from code
                        # that could contain a fix (the mirrors lag dev until the nightly sync).
                        code = head_commit(resolve_scan_root(repo))
                        n_files = len({u.file_path for u in units})
                        if unreviewed_rel:
                            meta.extra.setdefault("unreviewed_files", {})[repo.name] = unreviewed_rel
                        if static_failed:
                            # A failed scanner's silence is not a clean repo: the run is partial, and
                            # trust metrics and pack GC read this scan as proving nothing.
                            meta.extra.setdefault("static_failures", {})[repo.name] = list(static_failed)
                            meta.add_error(f"{repo.name}: static scan incomplete: {'; '.join(static_failed)[:400]}")
                        if static_warned:
                            # Files a scanner couldn't analyse: reported for a person to triage, but the rest of
                            # the scan ran, so the run stays complete (no error, so no partial_success).
                            meta.extra.setdefault("static_warnings", {})[repo.name] = list(static_warned)
                        meta.scanned_files += n_files
                        meta.code_units += len(units)
                        all_findings.extend(findings)
                        if attempt:
                            drops.merge(attempt[0])
                        audited.append(_Audited(repo.name, tries[0], len(units), code))
                    except Exception as repo_exc:  # one bad repo must not stop the nightly pass
                        logger.warning("nightly audit: %s failed: %s", repo.name, repo_exc, exc_info=True)
                        attempts = tries[0]
                        upsert_repo_run(meta.run_id, repo.name, "failed", attempts=attempts, error_message=str(repo_exc))
                        write_checkpoint("repo-audit", meta.run_id, repo.name, "failed", {"error": str(repo_exc)})
                        meta.add_error(f"{repo.name}: {repo_exc}")
                    finally:
                        # The repo's GPU lease (argus-iris): granted and on which node, or why not (broker
                        # down, a 4xx, a refusal). Only a local-Ollama provider with a coordinator has one.
                        if leases:
                            meta.extra.setdefault("gpu_leases", {})[repo.name] = leases
            finally:
                # Cache-only covers the per-repo pass alone: post-run steps (pack classes)
                # need live calls, and a long-lived caller's next run must not inherit it.
                if batch_mode:
                    llm.cache_only = prev_llm_cache_only
                    llm.reviewers = ()
                    if prev_cache_only is None:
                        os.environ.pop("AI_AUDIT_LLM_CACHE_ONLY", None)
                    else:
                        os.environ["AI_AUDIT_LLM_CACHE_ONLY"] = prev_cache_only
            meta.mark_stage("repo_scan_and_audit", int((time.monotonic() - t0) * 1000), status="partial_success" if meta.errors else "success")

            t1 = time.monotonic()
            lock.ensure_held()  # before any report or finding is written
            with dropped_findings.recording(drops):
                deduped = dedupe_findings(all_findings)
            meta.extra["dropped_findings"] = dropped_findings.write_quietly(drops, cfg.output_dir)
            meta.findings = len(deduped)
            write_nightly_repo_report(deduped, output_dir=cfg.output_dir)
            write_security_report(deduped, output_dir=cfg.output_dir)
            store_findings(meta.run_id, deduped)
            stored = True
            _mark_scanned(meta, audited)
            try:
                from auditor.agent_pack import emit_packs_from_findings, pack_rag_ingest_enabled
                from auditor.repo_resolver import resolve_repo_path
                from conductor.publish import public_base_url

                repo_paths = {r.name: resolve_repo_path(r) for r in cfg.repos}
                packs = emit_packs_from_findings(
                    deduped,
                    output_dir=cfg.output_dir,
                    kind="nightly",
                    run_id=meta.run_id,
                    public_base_url=public_base_url(),
                    ingest_rag=pack_rag_ingest_enabled(),
                    repo_paths=repo_paths,
                )
                logger.info("emitted %d agent coding packs from nightly findings", len(packs))
            except Exception:
                logger.exception("agent pack emission from nightly findings failed")
            archive_reports(cfg.output_dir, meta.run_id)
            meta.mark_stage("report_generation", int((time.monotonic() - t1) * 1000))
            meta.finish("partial_success" if meta.errors else "success")
    except Exception as exc:
        meta.add_error(str(exc))
        meta.finish("failed")
        raise
    finally:
        if not stored:
            _mark_not_stored(meta, audited)
        record_run_finish(meta, "repo-audit")
        write_run_metadata(meta, output_dir=cfg.output_dir)
    # After the run is recorded, so this scan counts. GC first (#67), so the metrics see its closures (#52).
    # Neither ever fails the run.
    # Which PRs and issues blocked packs wait for have closed: GC's expiry and tonight's loop both read it.
    from auditor.blocked_packs import run_quietly as blocked_packs
    from auditor.pack_gc import run_quietly as pack_gc
    from auditor.release_stuck import run_quietly as release_stuck
    from auditor.trust_metrics import refresh_quietly as refresh_trust

    logger.info("blocked packs: %s", blocked_packs(cfg.output_dir))
    logger.info("pack gc: %s", pack_gc(cfg.output_dir))
    logger.info("stuck claims: %s", release_stuck(cfg.output_dir))  # before the loop starts, which may work them tonight
    # The repos' own nightly Bombadil runs, as findings on the run just recorded and packs for tonight's loop
    # (auditor/bombadil_nightly.py). Bounded in time; no model call.
    from auditor.bombadil_nightly import run_quietly as ingest_bombadil

    logger.info("bombadil: %s", ingest_bombadil(cfg.output_dir))
    # Classes onto new packs (#53): only re-asks packs whose text changed; the classes lane caps it.
    from auditor.pack_classes import run_quietly as classify_packs

    logger.info("pack classes: %s", classify_packs(cfg.output_dir))
    # Then class guard packs (#54): emit, prove recorded guards, close children whose guard holds.
    from auditor.class_packs import run_quietly as class_packs

    logger.info("class packs: %s", class_packs(cfg.output_dir))
    # Embeddings of new and reclassified finding packs, and today's statuses (#335), with AI_AUDIT_FINDING_EMBEDDINGS=1
    # on a pgvector Postgres. Evidence only: nothing reads them for a metric yet. Never fails the run.
    from auditor.finding_embeddings import refresh_after_emit as refresh_embeddings

    logger.info("finding embeddings: %s", refresh_embeddings(cfg.output_dir))
    # Which projects validate_patch can run tests for (missing test deps make every fix lint-only).
    from auditor.test_env_readiness import run_quietly as test_env

    logger.info("test env: %s", test_env(cfg.output_dir))
    # Agent readiness per repo (#164), on that test-env report: read by no gate or autonomy. Its failed checks
    # open readiness packs, capped, and a check that passes resolves its own (#545).
    from auditor.repo_readiness import run_quietly as readiness

    readied = readiness(cfg.output_dir)
    logger.info("readiness: %s", readied)
    if not readied.get("error"):
        from auditor.readiness_packs import sync_quietly as readiness_packs

        logger.info("readiness packs: %s", readiness_packs(cfg.output_dir))
    # Module cycles and private imports inside each repo (#154). A cycle has a pack only once a person
    # approved it; the packs follow a scan that finished, never an older report.
    from auditor.structure import run_quietly as structure

    scanned = structure(cfg.output_dir)
    logger.info("structure: %s", scanned)
    if scanned and not scanned.get("error"):
        from auditor.structure_packs import sync_packs as sync_cycle_packs
        from conductor.publish import public_base_url

        try:
            # Its full index rebuild is the nightly repair for an index that drifted from the pack files.
            logger.info("cycle packs: %s", sync_cycle_packs(cfg.output_dir, public_base_url=public_base_url()))
        except Exception as exc:  # noqa: BLE001 — reported, not fatal
            logger.warning("cycle packs not synced: %s", exc)
    # The night's packs exist: start the pack loop now, beside the tail below (auditor/night_start.py). Nothing
    # after this line feeds the loop's choice of packs or models; revalidate's batch is reserved first, so the loop
    # leaves those packs to it.
    try:
        from auditor.night_start import packs_ready

        logger.info("packs ready: %s", packs_ready(cfg.output_dir))
    except Exception as exc:  # noqa: BLE001 — reported, not fatal: the batch review's end starts the loop
        logger.warning("packs ready not signalled: %s", exc)
    # Re-check merged fixes that were waived or left unverified, now the test envs may run them (#58).
    # Bounded per night; it only ever records stronger evidence. Before the metrics, which read it.
    from auditor.revalidate import run_quietly as revalidate

    logger.info("revalidate: %s", revalidate(cfg.output_dir))
    # Label every open agent PR from the facts (#1456): first, because the re-validation below selects by them.
    from auditor.pr_labeller import held_for, sweep_quietly as label_prs

    logger.info("pr labels: %s", label_prs(cfg.output_dir))
    # The evidence sweeper: agent PRs idle for days are brought up to date, listed for the bots, or closed when merging
    # them would change nothing (auditor/stale_prs.py); then the PRs labelled needs-evidence are re-validated,
    # cleared or handed over.
    from auditor.awaiting_evidence import run_quietly as awaiting_evidence
    from auditor.stale_prs import run_quietly as stale_prs

    logger.info("awaiting evidence: %s", awaiting_evidence(cfg.output_dir, held=held_for, began=began, stale=stale_prs))
    # Every open PR's status card, whoever opened it (auditor/pr_card.py): after the labels and the evidence
    # sweep, which its Status, Waiting on and Evidence rows read.
    from auditor.pr_card import sweep_quietly as card_prs

    logger.info("pr cards: %s", card_prs(cfg.output_dir))
    # Merges into dev the server's merge route didn't make (#546 task 5): caught the next morning where the
    # forge doesn't refuse them. Read-only on GitHub.
    from auditor.merge_enforcement import reconcile_quietly as reconcile_merges

    logger.info("merge reconciliation: %s", reconcile_merges(cfg.output_dir))
    # The size of each PR a session worked on, for the cost report's size bands: read-only on GitHub, before the lock
    # (the report reads the cache, never the forge).
    from auditor.pr_sizes import refresh_quietly as refresh_pr_sizes

    logger.info("pr sizes: %s", refresh_pr_sizes(cfg.output_dir))
    # What each merged PR cost (#1612): read by nothing that ranks, gates or caps. The API serves it.
    from auditor.pr_usage import refresh_quietly as refresh_pr_usage

    logger.info("pr usage: %s", refresh_pr_usage(cfg.output_dir))
    from auditor.autonomy import refresh_quietly as refresh_autonomy
    from auditor.comparison_report import refresh_quietly as refresh_comparisons
    from auditor.cost_efficiency import refresh_quietly as refresh_cost
    from auditor.trust_metrics import build_lock
    from auditor.usage_store import refresh_quietly as refresh_usage_store

    # One trust build at a time: `ai-audit trust recompute` (after the pack loop, before the tags) takes the same
    # lock over these five, so a rank never moves twice on two builds at once (#825).
    with build_lock(cfg.output_dir):
        logger.info("trust metrics: %s", refresh_trust(cfg.output_dir))
        # Cost efficiency (#546): read by nothing that ranks or gates (cost never moves a rank). The API serves it.
        logger.info("cost efficiency: %s", refresh_cost(cfg.output_dir))
        # The hash-split comparisons' paired report (#546 task 6): informs a person, moves no rank. The API serves it.
        logger.info("comparisons: %s", refresh_comparisons(cfg.output_dir))
        # Trust-gated autonomy (#61): each (repo, class) moves at most one level on the fresh metrics.
        logger.info("autonomy: %s", refresh_autonomy(cfg.output_dir))
        # The stored action record and per-agent usage (#546): the API serves these files, never builds them.
        logger.info("action record: %s", refresh_usage_store(cfg.output_dir))
    # What each model of the finders mix found (#1636): only a person and the API read it.
    from auditor.finder_report import refresh_quietly as refresh_finders

    logger.info("finder models: %s", refresh_finders(cfg.output_dir))
    # Gates last: they read the fresh metrics. The seeded-defect eval re-runs when it's a week old (#63).
    from auditor.trust_eval import evaluate_quietly

    logger.info("trust eval: %s", evaluate_quietly(cfg.output_dir))
    # The kill switch (#273): a failed zero-tolerance gate suspends autonomous work and tells someone.
    from auditor.suspension import auto_suspend_quietly

    logger.info("autonomy suspension: %s", auto_suspend_quietly(cfg.output_dir))
    # Each automatic suspension is a P0 issue until it lifts (auditor/suspension_issues.py).
    from auditor.suspension_issues import sync_quietly as sync_suspension_issues

    logger.info("suspension issues: %s", sync_suspension_issues(cfg.output_dir))
    # Then the harness change log (#223): observe each change whose judge date has passed, on those gates.
    from auditor.harness_changes import observe_quietly as observe_harness_changes

    logger.info("harness changes: %s", observe_harness_changes(cfg.output_dir))


if __name__ == "__main__":
    run()
