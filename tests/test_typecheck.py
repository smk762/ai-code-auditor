"""mypy over the shipped tree. A file outside ``KNOWN`` must type-check; ``KNOWN`` (the files that had errors
when the check came in, #527) may only shrink: a file that now passes must leave it, so it can't regress.

Trust-critical modules (evidence, autonomy, merge trust, tokens, auth, spend, limits, validate) are not in it.
Config is ``[tool.mypy]`` in pyproject.toml, so a plain ``mypy`` shows the same errors."""
from __future__ import annotations

import os
import tempfile
from collections import defaultdict
from pathlib import Path

import pytest

api = pytest.importorskip("mypy.api", reason="mypy is in .[dev]")

ROOT = Path(__file__).resolve().parents[1]

KNOWN = frozenset({
    "auditor/agent_usage.py",
    "auditor/api_evidence.py",  # with api_merge and api_packs: moved out of audit_api.py as they were
    "auditor/api_merge.py",
    "auditor/api_packs.py",
    "auditor/area_recurrence.py",
    "auditor/audit_api.py",
    "auditor/batch_review.py",
    "auditor/class_gold.py",
    "auditor/class_packs.py",
    "auditor/class_review.py",
    "auditor/db.py",
    "auditor/demo_tape.py",
    "auditor/diff_auditor.py",
    "auditor/eval_seeded.py",
    "auditor/extraction.py",
    "auditor/finding_class_council.py",
    "auditor/finding_embeddings.py",
    "auditor/finding_match.py",
    "auditor/git_ops.py",
    "auditor/guard_seeded.py",
    "auditor/harness_changes.py",
    "auditor/history_replay.py",
    "auditor/linchpin.py",
    "auditor/llm_cache.py",
    "auditor/llm_client.py",
    "auditor/merge_hook.py",
    "auditor/netns.py",
    "auditor/pack_awareness.py",
    "auditor/pack_loop.py",
    "auditor/persistence.py",
    "auditor/proc.py",
    "auditor/prompt_gate.py",
    "auditor/prose_rules.py",
    "auditor/recurrence_judge.py",
    "auditor/reland.py",
    "auditor/repo_readiness.py",
    "auditor/repro_fidelity.py",
    "auditor/stranded.py",
    "auditor/structure_packs.py",
    "auditor/structure.py",
    "auditor/suite_rules.py",
    "auditor/test_env_readiness.py",
    "auditor/timers.py",
    "auditor/topology_public.py",
    "auditor/trailers.py",
    "auditor/tripwire.py",
    "auditor/trust_eval.py",
    "auditor/trust_metrics.py",
    "auditor/ui_runs.py",
    "auditor/usage_dashboard.py",
    "auditor/validate_cache.py",
    "auditor/validate_node.py",
    "auditor/vendored.py",
    "auditor/watchdog.py",
    "auditor/workaround.py",
    "auditor/work.py",
    "cli.py",
    "conductor/draft_pr.py",
    "conductor/webhook.py",
    "copilot/context_orchestrator.py",
    "ecosystem/arch_contracts.py",
    "ecosystem/call_graph_analyzer.py",
    "patterns/extraction_candidate_builder.py",
    "pipelines/ecosystem_audit.py",
    "pipelines/nightly_repo_audit.py",
    "semantic/embedding_index.py",
    "wiki/batch.py",
    "wiki/build.py",
    "wiki/citations.py",
    "wiki/public.py",
    "wiki/rag.py",
    "wiki/refresh.py",
    "wiki/sources.py",
})


def _shared_cache() -> list[str]:
    """One mypy cache for every worktree of this repo, or mypy's own default where it can't be written (the validator's
    sandbox). A new worktree has no ``.mypy_cache`` and paid 40 CPU seconds for a full check. mypy keeps the cache by
    Python version and uses an entry only for a file whose contents match it."""
    if os.environ.get("MYPY_CACHE_DIR"):
        return []
    try:
        cache = Path.home() / ".cache" / "ai-audit-mypy"
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=cache):
            pass
    except (OSError, RuntimeError):
        return []
    return ["--cache-dir", str(cache)]


@pytest.fixture(scope="module")
def errors() -> dict[str, list[str]]:
    out, err, _status = api.run(["--config-file", str(ROOT / "pyproject.toml"), "--no-error-summary", *_shared_cache()])
    assert not err.strip(), err
    by_file: dict[str, list[str]] = defaultdict(list)
    for line in out.splitlines():
        path, sep, rest = line.partition(":")
        if sep and ": error:" in rest:
            by_file[Path(path).as_posix()].append(line)
    return dict(by_file)


def test_every_file_outside_known_type_checks(errors: dict[str, list[str]]) -> None:
    new = [line for f, lines in sorted(errors.items()) if f not in KNOWN for line in lines]
    assert not new, "fix these type errors (don't add the file to KNOWN):\n" + "\n".join(new)


def test_known_only_shrinks(errors: dict[str, list[str]]) -> None:
    fixed = sorted(KNOWN - errors.keys())
    assert not fixed, f"these now type-check: remove them from KNOWN so they stay clean: {fixed}"
