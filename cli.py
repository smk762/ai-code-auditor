from __future__ import annotations

import argparse
import contextlib
import functools
import json
from dataclasses import asdict
import os
from pathlib import Path
import sys
import yaml

# First, before anything imports auditor.config or auditor.settings: `--profile` sets AI_AUDIT_PROFILE_DIR, which
# env_loader applies before the findings DB engine binds (auditor/profile.py).
from auditor.profile import select_from_argv

select_from_argv(sys.argv[1:])

from auditor.auth import enforce_role  # noqa: E402
from auditor.config import load_ecosystem_config  # noqa: E402
from auditor.runtime import require_auth  # noqa: E402
from copilot.copilot_engine import CopilotEngine  # noqa: E402
from pipelines.ecosystem_audit import run as run_ecosystem_audit  # noqa: E402
from pipelines.nightly_repo_audit import run as run_repo_audit  # noqa: E402
from qa.benchmark import run_benchmark  # noqa: E402
from semantic.embedding_index import EmbeddingIndex  # noqa: E402
from semantic.semantic_search import SemanticSearch  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI Code Auditor CLI")
    parser.add_argument("--profile", default="", metavar="NAME|DIR",
                        help="Audit profile: a repo set run apart from the default one, with its own config, state, DB "
                             "and spend cap (a name under ~/.config/ai-code-auditor/profiles/, or a directory). "
                             "Goes before the command; AI_AUDIT_PROFILE_DIR does the same")
    sub = parser.add_subparsers(dest="command", required=True)

    repo = sub.add_parser("repo-run", help="Run nightly repo audit pipeline")
    repo.add_argument("--auth-code", default="", help="Auth code when auth mode is enabled")
    repo.add_argument("--auth-token", default="", help="JWT token with admin role")
    repo.add_argument(
        "--batch",
        action="store_true",
        help="Review uncached units first, in batches where the provider has them (half price, slower), with "
             "the model or mix of jobs.batch_review in config/models.yaml",
    )
    repo.add_argument("--model", default="", help="Override AI_AUDIT_LLM_MODEL for this run (e.g. claude-opus-5-5); with "
                      "--batch it goes before jobs.batch_review in config/models.yaml")
    repo.add_argument("--effort", default="", help="Override AI_AUDIT_LLM_EFFORT (low|medium|high|xhigh|max)")
    repo.add_argument(
        "--estimate",
        action="store_true",
        help="With --batch: print how many units would be reviewed and the estimated cost, then exit",
    )
    repo.add_argument("--sync-mirrors", action="store_true",
                      help="Sync the repo set's mirrors to dev first (rest-run does it for the default profile's)")

    prof = sub.add_parser("profile", help="Audit profiles: show the active one, or check a timer's start time")
    prof_sub = prof.add_subparsers(dest="profile_command", required=True)
    prof_sub.add_parser("show", help="Validate the active profile (--profile) and print its repos, state dir, cap and "
                                     "autonomy")
    psched = prof_sub.add_parser("schedule", help="Check a daily start time (HH:MM, the timer host's local time) "
                                                  "against the rest window, the other overnight timers and GPU "
                                                  "lease windows; exit 1 on a conflict")
    psched.add_argument("--at", required=True, metavar="HH:MM")

    budget = sub.add_parser("budget", help="Show this budget month's API spend by lane and model, spend, tokens and "
                                          "calls per provider and model this month and last, and budget and "
                                          "credit left per provider")
    budget.add_argument("--json", action="store_true", help="Machine-readable output")
    budget.add_argument("--record", type=float, default=None, metavar="USD",
                        help="Record spend made outside the auditor (e.g. evals) against --lane")
    budget.add_argument("--lane", default="eval", help="Lane for --record (default: eval)")
    budget.add_argument("--note", default="", help="Note for --record")

    credit = sub.add_parser("credit", help="Provider account credit: record a reading of the prepaid balance, or show "
                                           "credit left (the reading minus spend recorded since)")
    credit_sub = credit.add_subparsers(dest="credit_command", required=True)
    cset = credit_sub.add_parser("set", help="Record a reading of a provider account's prepaid balance, taken now")
    cset.add_argument("provider", choices=["anthropic", "xai", "gemini", "openai"])
    cset.add_argument("usd", type=float, help="The balance the provider's console shows, in USD")
    cset.add_argument("--note", default="", help="Where the reading came from (e.g. 'console, after top-up')")
    cset.add_argument("--auth-token", default="", help="JWT token with admin role (needed when auth_mode is on)")
    credit_sub.add_parser("show", help="Budget left, credit left (or unknown) and run-out per provider")

    pusage = sub.add_parser("provider-usage", help="What Google says was billed and used, and Antigravity's quotas "
                                                   "(auditor/tally_client.py): read them now, or show them")
    pusage_sub = pusage.add_subparsers(dest="provider_usage_command", required=True)
    psync = pusage_sub.add_parser("sync", help="Ask the usage collector to read each configured source that is due; exits 1 when one fails")
    psync.add_argument("--source", action="append", choices=["billing", "monitoring", "antigravity"],
                       help="Only this source (repeatable)")
    psync.add_argument("--force", action="store_true", help="Read it even if it isn't due yet")
    pshow = pusage_sub.add_parser("show", help="The bill, balance left, live usage and quotas last read")
    pshow.add_argument("--json", action="store_true", help="Machine-readable output")
    pread = pusage_sub.add_parser("reading", help="Record what a provider's own page says of a plan window, taken "
                                                  "now: its used share and reset time (auditor/tally_client.py)")
    pread.add_argument("provider", choices=["anthropic", "xai", "gemini", "openai"])
    pread.add_argument("window", choices=["5h", "weekly", "monthly"])
    pread.add_argument("--used-pct", type=float, required=True, help="The share of the window used, 0 to 100")
    pread.add_argument("--resets-at", required=True,
                       help="When the window resets, ISO with its offset (2026-12-28T09:00:00+00:00)")
    pread.add_argument("--group", default="", help="The plan's name, when one provider has two (default: its plan)")
    pread.add_argument("--note", default="", help="Where the reading came from")
    pwin = pusage_sub.add_parser("windows", help="Each plan window's burn rate against its time to reset: spare, or "
                                                 "running out before it")
    pwin.add_argument("--json", action="store_true", help="Machine-readable output")

    susage = sub.add_parser("session-usage", help="Interactive Claude Code sessions' tokens, kept before their "
                                                  "transcripts are deleted (auditor/session_usage.py)")
    susage_sub = susage.add_subparsers(dest="session_usage_command", required=True)
    scollect = susage_sub.add_parser("collect", help="Read every transcript on this host into the store; exits 1 when "
                                                     "one can't be read")
    scollect.add_argument("--dry-run", action="store_true", help="Write nothing; print what the store would hold")
    scollect.add_argument("--json", action="store_true", help="Machine-readable output")

    eco = sub.add_parser("ecosystem-run", help="Run ecosystem audit pipeline")
    eco.add_argument("--auth-code", default="", help="Auth code when auth mode is enabled")
    eco.add_argument("--auth-token", default="", help="JWT token with admin role")

    rest = sub.add_parser(
        "rest-run",
        help="Night conductor rest session (scanners → Opus workers → packs → status report)",
    )
    rest.add_argument("--dry-run", action="store_true", help="Stub workers; still publish LATEST")
    rest.add_argument("--force", action="store_true", help="Run outside the rest window")
    rest.add_argument("--no-webhook", action="store_true", help="Skip the companion status webhook")
    rest.add_argument("--no-rag", action="store_true", help="Skip slim RAG ingest")
    rest.add_argument("--draft-prs", action="store_true",
                      help="Open notes-only draft PRs for findings (off: findings stay packs)")
    rest.add_argument("--no-pr-review", action="store_true")
    rest.add_argument("--auth-code", default="")
    rest.add_argument("--auth-token", default="")

    hw = sub.add_parser(
        "hunt-weekly",
        help="Weekly bughunt pass (conductor/weekly_hunt.py): the bughunt tool loop on the repos that changed "
             "most, in the hunter_weekly lane; findings become packs, counted new or already known",
    )
    hw.add_argument("--dry-run", action="store_true", help="Print the repos it would hunt; no model call")
    hw.add_argument("--repos", type=int, default=6, help="How many repos (default 6)")
    hw.add_argument("--days", type=int, default=7, help="Change window in days (default 7)")
    hw.add_argument("--auth-code", default="")
    hw.add_argument("--auth-token", default="")

    ask = sub.add_parser("ask", help="Ask ecosystem copilot a question")
    ask.add_argument("query", type=str, help="Natural language query")
    ask.add_argument("--json", action="store_true", help="Output as JSON")
    ask.add_argument("--deep", action="store_true", help="Run iterative deep research mode")
    ask.add_argument("--iterations", type=_positive_int, default=3, help="Deep research iterations")
    ask.add_argument(
        "--context-profile",
        choices=("lean", "balanced", "deep"),
        default="balanced",
        help="Context budget profile for ask mode",
    )
    ask.add_argument(
        "--max-context-tokens",
        type=_positive_int,
        default=2200,
        help="Maximum tokens to keep in curated context window",
    )
    ask.add_argument("--disable-compaction", action="store_true", help="Disable context compaction step")
    ask.add_argument("--disable-notes", action="store_true", help="Disable persistent context note-taking")
    ask.add_argument("--enable-subagents", action="store_true", help="Enable specialist sub-agent summaries")
    ask.add_argument(
        "--agent-brief",
        action="store_true",
        help="Append an external/paid-agent briefing section to the answer",
    )
    ask.add_argument("--notes-path", default="",
                     help="Path to persistent context notes (default: AI_AUDIT_CONTEXT_NOTES_PATH, else "
                          "memory/context_notes.md)")
    ask.add_argument("--auth-code", default="", help="Auth code when auth mode is enabled")
    ask.add_argument("--auth-token", default="", help="JWT token with analyst role")

    srch = sub.add_parser("search", help="Semantic search over the audit RAG collection (wiki sections, packs) via rag-chat")
    srch.add_argument("query", type=str, help="Natural language query")
    srch.add_argument("--repo", default="", help="Only hits tagged repo:<name>")
    srch.add_argument("--kind", default="", help="Only hits tagged kind:<kind> (wiki, agent_coding_pack, ...)")
    srch.add_argument("--top-k", type=_top_k, default=5, help="Number of hits (1-20)")
    srch.add_argument("--json", action="store_true", help="Print rag-chat's JSON response")

    qa = sub.add_parser("qa-benchmark", help="Run benchmark dataset for precision/recall")
    qa.add_argument("--dataset", default="qa/fixtures/benchmark_queries.yaml", help="Path to benchmark dataset")
    qa.add_argument("--json", action="store_true", help="Output as JSON")
    qa.add_argument("--auth-token", default="", help="JWT token with analyst role")

    approve = sub.add_parser("approve-extraction",
                             help="Approve an extraction candidate: writes its pack (same as the Approve button)")
    approve.add_argument("--candidate-id", required=True, help="Candidate id from reports/extraction_candidates.yaml")
    approve.add_argument("--target-repo", default="argus-cortex", help="Repo the shared code goes in")
    approve.add_argument("--target-module", default="", help="Module for it, e.g. argus_cortex.hashing (optional)")
    approve.add_argument("--unit", action="append", default=None,
                         help="repo:path:symbol of a copy to include (repeat); default: all but tests/scripts/demos")
    approve.add_argument("--note", default="", help="Note for the agent")
    approve.add_argument("--dismiss", action="store_true", help="Dismiss the candidate instead")
    approve.add_argument("--auth-token", default="", help="JWT token with admin role")

    repair_cmd = sub.add_parser("repair", help="Run agentic repair loop via rag-chat repair API")
    repair_cmd.add_argument(
        "--repo", default="",
        help="Repo name from ecosystem config (optional with --pack-id: taken from the pack)",
    )
    repair_cmd.add_argument(
        "--pack-id", dest="repair_pack_id", default="", metavar="ID",
        help="Drive the repair from an agent pack: rag-chat fetches GET /audit/packs/ID (+ brief) "
             "and injects acceptance criteria, tests and constraints. A diff source is then optional.",
    )
    repair_cmd.add_argument(
        "--audit-api-base", dest="repair_audit_api_base", default="", metavar="URL",
        help="Audit API base rag-chat uses to fetch --pack-id "
             "(default: rag-chat's AI_AUDIT_PUBLIC_BASE_URL / AUDIT_API_URL). rag-chat only accepts "
             "its configured audit API or an origin in its AUDIT_API_ALLOWED_HOSTS; others are a 422.",
    )
    _repair_src = repair_cmd.add_mutually_exclusive_group(required=False)
    _repair_src.add_argument("--diff", dest="repair_diff_file", metavar="FILE", help="Path to a unified diff file")
    _repair_src.add_argument("--stdin", dest="repair_stdin", action="store_true", help="Read unified diff from stdin")
    _repair_src.add_argument("--compare-branch", dest="repair_compare_branch", metavar="BRANCH", help="Compare HEAD against BRANCH")
    repair_cmd.add_argument("--mode", choices=("auto_fix", "review", "suggest"), default="review")
    repair_cmd.add_argument("--fix-model", default="", help="Override fixer model")
    repair_cmd.add_argument("--critique-model", default="", help="Enable critic with this model")
    repair_cmd.add_argument("--adversarial-model", default="", help="Enable adversary with this model")
    repair_cmd.add_argument("--max-iterations", type=int, default=3)
    repair_cmd.add_argument("--apply", action="store_true", help="Apply final patch in-place")
    repair_cmd.add_argument(
        "--validate-tests", dest="validate_tests", action="store_true", default=True,
        help="Run repo test/lint suite after each patch (default: on)",
    )
    repair_cmd.add_argument(
        "--no-validate-tests", dest="validate_tests", action="store_false",
        help="Skip test-suite validation (faster, static-audit only)",
    )
    # Git automation flags (only meaningful with --apply --mode auto_fix)
    repair_cmd.add_argument("--commit", action="store_true", help="Create a repair branch and commit the patch after apply")
    repair_cmd.add_argument("--push", action="store_true", help="Push the repair branch after commit (implies --commit)")
    repair_cmd.add_argument("--override-autonomy", default="", metavar="REASON",
                            help="Push even where trust-gated autonomy (#61) keeps the pack's scope at `report`; "
                                 "the reason is logged")
    repair_cmd.add_argument("--agent", default=os.getenv("AI_AUDIT_AGENT", ""), metavar="TOOL[:MODEL]",
                            help="Who is making the fix, for the autonomy gate (#61), e.g. antigravity:gemini-4-neon "
                                 "(default $AI_AUDIT_AGENT; none answers for the never-promoted `unknown` scope)")
    repair_cmd.add_argument("--base-branch", default="", help="Base branch for the repair branch (default: repo default)")
    repair_cmd.add_argument("--remote", default="origin", help="Remote name for push (default: origin)")
    repair_cmd.add_argument("--author-name", default="ai-code-auditor", help="Git commit author name")
    repair_cmd.add_argument("--author-email", default="noreply@ai-audit.local", help="Git commit author e-mail")
    repair_cmd.add_argument("--repair-api-url", default="", help="rag-chat base URL (default: RAG_CHAT_URL env, else the rag-ingest host on :9150)")
    repair_cmd.add_argument("--auth-code", default="")
    repair_cmd.add_argument("--auth-token", default="", help="ai-audit JWT, checked locally only (never sent to rag-chat)")
    repair_cmd.add_argument(
        "--rag-chat-api-key",
        default="",
        help="rag-chat API key, required for --apply/--commit/--push (default: RAG_CHAT_API_KEY env; "
        "prefer the env var so the key stays out of shell history and ps)",
    )

    diff_cmd = sub.add_parser("diff-audit", help="Audit only files touched by a diff")
    diff_cmd.add_argument("--repo", required=True, help="Repo name from ecosystem config")
    _diff_src = diff_cmd.add_mutually_exclusive_group(required=True)
    _diff_src.add_argument("--diff", dest="diff_file", metavar="FILE", help="Path to a unified diff file")
    _diff_src.add_argument("--stdin", action="store_true", help="Read unified diff from stdin")
    _diff_src.add_argument("--compare-branch", metavar="BRANCH", help="Compare HEAD against BRANCH (git diff BRANCH...HEAD)")
    diff_cmd.add_argument("--json", action="store_true", help="Output findings as JSON")
    diff_cmd.add_argument("--auth-code", default="", help="Auth code when auth mode is enabled")
    diff_cmd.add_argument("--auth-token", default="", help="JWT token with analyst role")

    packs = sub.add_parser(
        "packs",
        help="List/search agent packs (world model + specialist coding packs)",
    )
    packs.add_argument("--repo", default="", help="Filter by repo name substring")
    packs.add_argument("--severity", default="", help="Filter by severity (CRITICAL/HIGH/...)")
    packs.add_argument(
        "--kind",
        default="",
        help="Filter by kind (world_model/architecture/extraction/security/...)",
    )
    packs.add_argument(
        "--layer",
        default="",
        help="Filter by layer: world_model | specialist",
    )
    packs.add_argument("--q", default="", help="Substring match on id/title/repo/path")
    packs.add_argument("--run-id", default="", help="Filter by conductor/diff run id")
    packs.add_argument("--limit", type=int, default=50)
    packs.add_argument("--id", dest="pack_id", default="", help="Fetch one pack by id")
    packs.add_argument("--brief", action="store_true", help="Print markdown brief (with --id)")
    packs.add_argument("--json", action="store_true", help="JSON output")
    packs.add_argument("--reindex", action="store_true",
                       help="Before listing, re-read every pack file into INDEX.json (after editing one by hand)")
    packs.add_argument(
        "--status",
        default="",
        help="Filter by status: open|claimed|in_progress|unverified|resolved|wontfix|obsolete (comma-separated)",
    )
    packs.add_argument(
        "--bundle",
        action="store_true",
        help="Mission bundle for --repo NAME: world model + ranked specialists, token-capped",
    )
    packs.add_argument("--token-budget", type=int, default=2500, help="Bundle brief cap (~4 chars/token)")
    packs.add_argument("--limit-specialists", type=int, default=5, help="Max specialists in bundle")
    packs.add_argument(
        "--set-status",
        default="",
        choices=["", "open", "claimed", "in_progress", "unverified", "resolved", "wontfix", "obsolete"],
        help="Set lifecycle status on --id PACK_ID",
    )
    packs.add_argument("--note", default="", help="Optional note with --set-status")
    packs.add_argument("--override-reason", default="",
                       help="With --set-status resolved: why it resolves without validate_patch (>= 20 chars; counted)")
    packs.add_argument(
        "--dedupe",
        action="store_true",
        help="Close open packs that repeat another (same file, reworded title) as wontfix 'duplicate of <id>'",
    )
    packs.add_argument(
        "--link-duplicates",
        action="store_true",
        help="Backfill governance.duplicate_of on wontfix packs whose note says 'Duplicate of pack-<id>' (#657), so "
             "pack GC's keeper_closed sees them. Lists what it would link and changes nothing unless --apply",
    )
    packs.add_argument("--apply", action="store_true", help="With --link-duplicates: write the links")
    packs.add_argument(
        "--gc",
        action="store_true",
        help="Close open finding packs no scan reports any more as obsolete (file gone, missed by the last nightly "
             "scans, changed and unreported, diff_audit TTL); they reopen if found again",
    )
    packs.add_argument("--classes", action="store_true",
                       help="Emit class guard packs, prove recorded guards and close their children (#54)")
    packs.add_argument("--guard", action="store_true",
                       help="Record a merged guard on a class pack: --id --repo --commit --proof-test [--fixture ...]")
    packs.add_argument("--commit", default="", help="With --guard: the guard's merge commit on dev")
    packs.add_argument("--proof-test", default="", help="With --guard: test that shows the guard firing on fixtures")
    packs.add_argument("--fixture", action="append", default=[], help="With --guard: a fixture path (repeatable)")
    packs.add_argument("--rule", default="",
                       help="With --guard: the static rule the guard enforces, e.g. ruff:B905,S110,S112 or "
                            "suite:data-path-join (argus-ci's). Only "
                            "children that rule fired on before the guard can be closed by it")
    packs.add_argument("--exempt", action="store_true",
                       help="Record that --repo won't carry the class pack --id's guard, with --note as the reason "
                            "(>= 20 chars): it then counts as covered (#771)")
    packs.add_argument("--class-recheck", action="store_true",
                       help="Re-evaluate resolved class packs: reopen each one whose class still has open findings in "
                            "a repo with no proven guard or exemption (#771); --dry-run lists them and changes nothing")
    packs.add_argument("--classify", action="store_true",
                       help="Write finding classes onto packs where Haiku, Sonnet and Opus agree on a guardable "
                            "class (Batch API, classes lane; --dry-run prices it)")
    packs.add_argument("--force", action="store_true", help="With --gc: override the hold on repos where it would "
                       "close more than half the open packs")
    packs.add_argument("--dry-run", action="store_true", help="With --dedupe or --gc: list what would close, change nothing")

    merge = sub.add_parser(
        "merge-refresh",
        help="Lightweight merge-to-dev refresh: fetch the merge (never into the mirror) → diff packs → RAG (debounced via API, or --now)",
    )
    merge.add_argument("--repo", required=True, help="Repo name from ecosystem / mirrors config")
    merge.add_argument("--before", default="", help="Pre-merge SHA (optional)")
    merge.add_argument("--after", default="", help="Post-merge SHA (optional; default HEAD after sync)")
    merge.add_argument(
        "--now",
        action="store_true",
        help="Run immediately in-process (skip debounce scheduler)",
    )
    merge.add_argument(
        "--schedule",
        action="store_true",
        help="POST /audit/merge on the local API (honours debounce + global gap)",
    )
    merge.add_argument("--api-base", default="", help="Audit API base (default AI_AUDIT_PUBLIC_BASE_URL)")
    merge.add_argument("--no-sync", action="store_true", help="Skip fetching dev (the merge range must already be in the mirror)")
    merge.add_argument("--no-rag", action="store_true", help="Skip pack RAG ingest")
    merge.add_argument("--json", action="store_true")

    poll = sub.add_parser(
        "merge-poll",
        help="Poll GitHub API for dev tip changes across mirrors; enqueue merge-refresh for moved SHAs",
    )
    poll.add_argument(
        "--schedule",
        action="store_true",
        help="POST each change to audit-api /audit/merge (recommended under systemd)",
    )
    poll.add_argument(
        "--local",
        action="store_true",
        help="Enqueue into this process's scheduler (default when audit-api is not targeted)",
    )
    poll.add_argument(
        "--baseline-only",
        action="store_true",
        help="Record current tips without enqueueing refreshes (first-run priming)",
    )
    poll.add_argument("--api-base", default="", help="Audit API base for --schedule")
    poll.add_argument("--json", action="store_true")
    poll.add_argument(
        "--no-pr-intel",
        action="store_true",
        help="Skip the blocked-PR intel refresh that follows each poll",
    )

    pri = sub.add_parser(
        "pr-intel",
        help="Blocked-PR intel across mirrors: blockers, resolution path, spoken brief (read-only)",
    )
    pri.add_argument("--json", action="store_true", help="Print the full report as JSON")
    pri.add_argument("--cached", action="store_true", help="Show the last report instead of querying GitHub")
    pri.add_argument(
        "--label-p0",
        action="store_true",
        help="Put the P0 label on linchpins (and take it off ones it labelled that no longer are)",
    )
    pri.add_argument("--dry-run", action="store_true", help="With --label-p0: show label changes, write nothing")

    bom = sub.add_parser(
        "bombadil",
        help="Ingest nightly Bombadil violations as findings and agent packs (#50)",
    )
    bom.add_argument("--repo", action="append", default=None, help="Only this mirror (repeatable)")
    bom.add_argument("--json", action="store_true", help="Print the ingest result as JSON")
    bom.add_argument("--dry-run", action="store_true", help="Fetch and print; write no findings or packs")

    shh = sub.add_parser(
        "shared-helpers",
        help="Per repo: is it on cortex's shared helpers, and does the rule that refuses local copies reach it (#771)",
    )
    shh.add_argument("--repo", action="append", default=None, help="Only this repo (repeat)")
    shh.add_argument("--json", action="store_true", help="Print the full report as JSON")

    sav = sub.add_parser(
        "pack-savings",
        help="Estimated token savings from agent packs vs crawling, per repo (tracked over time)",
    )
    sav.add_argument("--json", action="store_true", help="Print the full report as JSON")
    sav.add_argument("--cached", action="store_true", help="Show the last report instead of re-measuring")
    sav.add_argument("--history", action="store_true", help="Show the recorded trend instead")

    aut = sub.add_parser(
        "autonomy",
        help="Trust ranks (#546): each (agent, risk tier) rank, its run and why; --refresh recomputes them",
    )
    aut.add_argument("action", nargs="?", choices=["suspend", "resume", "suspensions"],
                     help="Kill switch (#273): suspend a scope, resume one once its zero-tolerance gates pass, or list active ones")
    aut.add_argument("--scope", default="*/*/*", help="suspend: repo/class/agent, * for any (default: everything)")
    aut.add_argument("--id", default="", help="resume: the suspension id (sus-…)")
    aut.add_argument("--reason", default="", help="suspend/resume: why (20+ characters)")
    aut.add_argument("--repo", default="", help="Only units with a PR in this repo")
    aut.add_argument("--refresh", action="store_true",
                     help="Recompute every rank from the current trust metrics (the nightly run does this)")
    aut.add_argument("--json", action="store_true", help="Print the state as JSON")

    hl = sub.add_parser(
        "harm-label",
        help="Harm review (#546): list fix-forward candidates, or label one harmful/incomplete/false_match/deferred (a person)",
    )
    hl.add_argument("action", choices=["list", "add"], help="list: candidates waiting for a label; add: label one")
    hl.add_argument("id", nargs="?", default="", help="add: the candidate id (<PR url>@<sha>, from list)")
    hl.add_argument("label", nargs="?", default="", help="add: harmful, incomplete, false_match or deferred")
    hl.add_argument("--note", default="", help="add: why (optional)")
    hl.add_argument("--fix", default="", help="add: the PR's commit the label is about, when it has several (optional)")
    hl.add_argument("--all", action="store_true", help="list: labelled candidates too")
    hl.add_argument("--diff", action="store_true", help="list: each commit's diff from the repo's mirror")
    hl.add_argument("--json", action="store_true", help="list: print JSON")

    dec = sub.add_parser(
        "decide",
        help="The packs that wait for a person (/ui/decisions), refused by agents or closed and asked about again: list them, "
             "answer one, or take an answer back",
    )
    dec.add_argument("action", choices=["list", "answer", "undo"],
                     help="list: what waits, most severe first; answer: record your answer (a person); undo: take it back (a person)")
    dec.add_argument("id", nargs="?", default="", help="answer, undo: the pack id, from list")
    dec.add_argument("answer", nargs="?", default="", help="answer: fix, not_a_defect or leave; for a pack you closed, reopen or keep_closed")
    dec.add_argument("--note", default="", help="answer: which way to fix it, or why not to; what to do differently, or why it stays closed (10+ characters)")
    dec.add_argument("--version", default="", help="answer: the pack's version as list showed it; refused when the pack changed since")
    dec.add_argument("--repo", default="", help="list: only this repo")
    dec.add_argument("--json", action="store_true", help="list: print JSON")

    hco = sub.add_parser(
        "harm-council",
        help="Harm council: models suggest a harm label for each fix-forward candidate; a person still decides, and "
             "the agreement is counted (run --dry-run prices it)",
    )
    hco.add_argument("action", choices=["run", "seats", "report"],
                     help="run: ask every empty seat; seats: who sits for each candidate and who is left out; "
                          "report: each member and the council against the person's first labels")
    hco.add_argument("--dry-run", action="store_true", help="run: price it and send nothing")
    hco.add_argument("--id", default="", help="run/seats: only this candidate (<PR url>@<sha>)")
    hco.add_argument("--limit", type=int, default=0, help="run/seats: at most this many candidates")
    hco.add_argument("--json", action="store_true", help="Print JSON")

    pa = sub.add_parser(
        "pr-audit",
        help="The pre-merge audit trial (#617): both arms so far, or audit one open PR's added lines now "
             "(run --dry-run prices it, free)",
    )
    pa.add_argument("action", choices=["report", "run"],
                    help="report: introduced findings per 1,000 lines in each arm; run: audit one PR and print what it finds")
    pa.add_argument("repo", nargs="?", default="", help="run: the scanned repo's name")
    pa.add_argument("pr", nargs="?", type=int, default=0, help="run: the PR number")
    pa.add_argument("--dry-run", action="store_true", help="run: price it and call no model")
    pa.add_argument("--json", action="store_true", help="Print JSON")

    rv = sub.add_parser(
        "revalidate",
        help="Re-check merged fixes resolved on a waiver or left unverified; records stronger evidence, never demotes",
    )
    rv.add_argument("--repo", default="", help="Only this repo's packs")
    rv.add_argument("--pack", action="append", default=None, metavar="PACK_ID",
                    help="Only this pack, by its full id (repeat for more); with --repo, only if it is that repo's")
    rv.add_argument("--limit", type=int, default=0, help="At most this many packs (0: all)")
    rv.add_argument("--dry-run", action="store_true",
                    help="Find each pack's fix and base; send, fetch and write nothing. Reads the PR list and git "
                         "objects as the last run left them, so --refresh-prs has no effect")
    rv.add_argument("--refresh-prs", action="store_true", help="Re-list agent PRs from GitHub first")
    rv.add_argument("--timeout", type=int, default=None,
                    help="validate_patch timeout per test run, seconds (default: validate.test_timeout_s)")
    rv.add_argument("--json", action="store_true", help="Print the full report as JSON")

    ae = sub.add_parser(
        "awaiting-evidence",
        help="The nightly evidence sweeper: re-validate open PRs labelled needs-evidence, clear the labels of a proven "
             "one, label one it can't prove sweeper-unblock-failed",
    )
    ae.add_argument("--limit", type=int, default=0, help="At most this many PRs (0: all)")
    ae.add_argument("--dry-run", action="store_true", help="Find each PR's diff and packs, send nothing, change no PR")
    ae.add_argument("--timeout", type=int, default=None,
                    help="validate_patch timeout per test run, seconds (default: validate.test_timeout_s)")
    ae.add_argument("--json", action="store_true", help="Print the full report as JSON")

    rs = sub.add_parser("release-stuck", help="Free packs held by a dead claim: stale, no open PR, nobody on "
                        "them; the nightly run does it")
    rs.add_argument("--dry-run", action="store_true", help="Say what would be released; write nothing")
    rs.add_argument("--json", action="store_true", help="Print the full report as JSON")

    pl = sub.add_parser("pr-labels", help="Label open agent PRs from the facts (#1456): needs-human, needs-evidence "
                        "and why (house rules §8); the nightly run does every one")
    pl.add_argument("--repo", default="", help="Only this repo's PR (with --pr)")
    pl.add_argument("--pr", type=int, default=0, help="Only this PR (with --repo)")
    pl.add_argument("--dry-run", action="store_true", help="Say what would change; change no PR")
    pl.add_argument("--json", action="store_true", help="Print the full report as JSON")

    pc = sub.add_parser("pr-card", help="Write the status card at the top of open PRs' bodies from the facts "
                        "(auditor/pr_card.py); the nightly run does every open PR in AI_AUDIT_PR_CARD_REPOS")
    pc.add_argument("--repo", default="", help="Only this repo's PR (with --pr)")
    pc.add_argument("--pr", type=int, default=0, help="Only this PR (with --repo)")
    pc.add_argument("--dry-run", action="store_true", help="Say which bodies would change; change no PR")
    pc.add_argument("--json", action="store_true", help="Print the full report as JSON (a dry run of one PR "
                    "includes the body it would write)")

    sp = sub.add_parser("stale-prs", help="The evidence sweeper's other duty: close, update, list for the bots or report "
                        "each open agent PR idle for nightly.stale_pr_days (auditor/stale_prs.py)")
    sp.add_argument("--dry-run", action="store_true", help="Say what a night would do; write, push and post nothing")
    sp.add_argument("--limit", type=int, default=None, help="PRs acted on at most (default: nightly.stale_prs)")
    sp.add_argument("--days", type=float, default=None, help="Days idle that count (default: nightly.stale_pr_days)")
    sp.add_argument("--json", action="store_true", help="Print the full report as JSON")

    ps = sub.add_parser("pr-state", help="Refresh the labels and status card of each open PR whose state changed since "
                        "the last pass (auditor/pr_state.py); a timer runs it every five minutes")
    ps.add_argument("--dry-run", action="store_true", help="Say what would change; change no PR and keep no state")
    ps.add_argument("--json", action="store_true", help="Print the full report as JSON")

    vc = sub.add_parser("validate-circuit", help="The timeout circuit: repos validate_patch refuses on a base commit "
                        "whose tests kept timing out; --clear closes a repo's (a person's call)")
    vc.add_argument("--clear", default="", metavar="REPO", help="Close this repo's circuits (every base commit)")
    vc.add_argument("--json", action="store_true", help="Print as JSON")

    pg = sub.add_parser("prompt-gate", help="Prompt promotion gate (#224): decide a model_eval --compare run "
                        "again, waiving MEDIUM+ losses a reviewer accepts")
    pg.add_argument("eval_dir", help="reports/model_eval/<run> written by scripts/model_eval.py --compare")
    pg.add_argument("--waive", action="append", default=[], metavar="UNIT::ISSUE=WHY",
                    help="accept losing this issue, with why (at least 20 characters); repeatable")

    emb = sub.add_parser("embeddings", help="Finding-pack embeddings in the audit DB (pgvector, #335): set up, "
                                            "backfill, and find similar past findings")
    emb_sub = emb.add_subparsers(dest="emb_command", required=True)
    emb_sub.add_parser("init", help="Create the vector extension and finding_embeddings table (idempotent; Postgres "
                                    "with pgvector only, a hypertable where TimescaleDB is loaded)")
    emb_sub.add_parser("status", help="Rows by embedder and status, and whether the table is a hypertable")
    ebf = emb_sub.add_parser("backfill", help="Embed finding packs that have no row (local Ollama under a GPU "
                                              "lease), refresh the status of the rest; resumable")
    ebf.add_argument("--dry-run", action="store_true", help="Plan and price it, write nothing")
    ebf.add_argument("--limit", type=int, default=0, help="Embed at most this many packs this run")
    ebf.add_argument("--recheck", action="store_true", help="Re-read every pack's text; re-embed the changed ones")
    esim = emb_sub.add_parser("similar", help="Earlier findings near a pack (or a text), filtered by repo, status "
                                              "and time in one query. Candidates only: they change no status")
    esim.add_argument("pack_id", nargs="?", default="", help="A pack id (uses its stored vector)")
    esim.add_argument("--text", default="", help="Search by this text instead (embedded now)")
    esim.add_argument("--repo", default="", help="Repo to search (default: the pack's; * for any)")
    esim.add_argument("--status", default="resolved", help="Comma-separated statuses to search (default resolved)")
    esim.add_argument("--before", default="", help="ISO time: detected before (default: the pack's detection time)")
    esim.add_argument("--after", default="", help="ISO time: detected at or after")
    esim.add_argument("--max-distance", type=float, default=None, help="Cosine distance cap (default 0.35)")
    esim.add_argument("-k", type=int, default=10, help="Most matches to return")
    esim.add_argument("--json", action="store_true")
    epairs = emb_sub.add_parser("pairs", help="#334: sample resolved packs and queue each one's nearest later pack "
                                              "the current matcher misses, for hand labels at /ui/recurrence-labels")
    epairs.add_argument("--sample", type=int, default=200, help="Resolved packs to sample (default 200)")
    epairs.add_argument("--seed", type=int, default=334)
    epairs.add_argument("--max-distance", type=float, default=0.30, help="Queue no pair farther than this")
    elab = emb_sub.add_parser("labels", help="#334 report from the hand labels: the missed-recurrence share with "
                                             "its interval, precision by distance, the kill-line verdict")
    elab.add_argument("--what-if", action="store_true", help="Also rebuild the trust metrics with the labelled "
                      "misses linked and compare every scope's recurrence rate and autonomy step (writes nothing)")
    ejudge = emb_sub.add_parser("judge", help="#336: a model judges each hand-labelled pair (same defect or not) "
                                              "and is scored against the labels. Paid: run --dry-run first")
    ejudge.add_argument("--model", action="append",
                        help="claude-haiku-5-5, claude-sonnet-5-5, claude-opus-5-5, or an outside model as "
                             "<provider>/<model> (e.g. xai/grok-4.7: public repos only). Repeat for several; with "
                             "more than one, the consensus is scored too (default haiku)")
    ejudge.add_argument("--effort", default="medium", choices=["low", "medium", "high"])
    ejudge.add_argument("--mode", default="batch", choices=["batch", "sync"], help="sync = 2x price, no wait")
    ejudge.add_argument("--dry-run", action="store_true", help="Price it; send nothing")
    erc = emb_sub.add_parser("recheck", help="#336: a blind recheck round of the pairs where the judges and the "
                                             "hand label disagree, mixed with agreed controls, labelled at "
                                             "/ui/recurrence-labels?round=recheck into its own file")
    erc.add_argument("--controls", type=int, default=10, help="Agreed pairs mixed in (default 10)")
    erc.add_argument("--rebuild", action="store_true", help="Pick the round again (its saved labels stay)")
    erc.add_argument("--report", action="store_true", help="Score the round against round 1 and the models")
    emt = emb_sub.add_parser("matched", help="Does trust.regressed's \"came back\" mean the same defect? A blind round "
                                             "of pairs it counts mixed with same-file pairs it doesn't link, labelled "
                                             "at /ui/recurrence-labels?round=matched into its own file")
    emt.add_argument("--sample", type=int, default=50, help="Counted pairs (default 50)")
    emt.add_argument("--controls", type=int, default=10, help="Unlinked same-file pairs mixed in (default 10)")
    emt.add_argument("--seed", type=int, default=724, help="Sample seed (default 724, the 2026-12-12 round); a new "
                                                            "one draws a fresh blind round, after its labels are moved aside")
    emt.add_argument("--rebuild", action="store_true", help="Pick the round again (its saved labels stay)")
    emt.add_argument("--report", action="store_true", help="The matcher's precision and the corrected rate")
    ecr = emb_sub.add_parser("class-review", help="#360: what active packs' neighbourhoods say about the class "
                                                  "taxonomy: suggestions, new-class, split and boundary candidates "
                                                  "(class-free vectors; evidence only; /ui/class-review)")
    ecr.add_argument("--threshold", type=float, default=0.12, help="Cosine distance for close (default 0.12)")
    ecr.add_argument("--repo", default="", help="One repo (default: all)")
    ecr.add_argument("--json", action="store_true", help="The full report as JSON")
    ecr.add_argument("--summary", action="store_true", help="Counts only")
    earea = emb_sub.add_parser("area", help="#336: active packs in a file where a close finding was resolved "
                                            "before (same file + distance, no model), and the rule's gate on the "
                                            "hand labels. Evidence only")
    earea.add_argument("--repo", default="", help="One repo (default: all)")
    earea.add_argument("--max-distance", type=float, default=None, help="Distance threshold (default: the gated 0.14)")
    earea.add_argument("--gate", action="store_true", help="Only the gate and the precision curve; no DB query")
    earea.add_argument("--outcome", action="store_true", help="The brief trial's metric: of resolved area "
                       "recurrences, the share where the area came back again within 14 days, by arm")
    earea.add_argument("--since", default="", help="--outcome: only packs resolved on or after this ISO date")
    earea.add_argument("--json", action="store_true")

    hc = sub.add_parser("harness-change", help="Harness change log (#223): what changed, the metric that judges it, "
                                               "and what it did")
    hc_sub = hc.add_subparsers(dest="hc_command", required=True)
    hca = hc_sub.add_parser("add", help="Record a change to a prompt, guard, seed, evidence rule or autonomy setting")
    hca.add_argument("--component", required=True,
                     choices=["scan_prompt", "class_prompt", "guard", "guard_seed", "evidence_bar", "autonomy", "other"])
    hca.add_argument("--change", required=True, help="What changed: a commit, config key or prompt version")
    hca.add_argument("--why", required=True, help="Why (at least 20 characters)")
    hca.add_argument("--metric", required=True, help="A gate id from `ai-audit eval trust`, or manual:<name>")
    hca.add_argument("--expect", choices=["better", "hold"], default="better",
                     help="better: the metric moves its good way; hold: it doesn't get worse")
    hca.add_argument("--problem", default="", help="Tag shared by changes aimed at the same recurring problem")
    hca.add_argument("--gulf", choices=["comprehension", "specification", "generalization"], default="",
                     help="Which gap the change closes (#636): comprehension (we hadn't read enough real "
                          "inputs/outputs), specification (the prompt never said it), generalization (it said so "
                          "and the model still slips: examples, a guard or a check)")
    hca.add_argument("--judge-days", type=int, default=None, help="Judge no sooner than this many days (default: 3 for a counted or point gate, 14 for a rolling one)")
    hca.add_argument("--better", choices=["up", "down"], default="", help="Manual metric: which way is good")
    hca.add_argument("--before", type=float, default=None, help="Manual metric: its value now (omit it for a metric in "
                     "auditor/harness_metrics.py: it is computed)")
    hca.add_argument("--n", type=int, default=None, help="Manual metric: sample behind --before")
    hca.add_argument("--min-n", type=int, default=None, help="Manual metric: smallest sample that counts")
    hca.add_argument("--spend-lane", default="", metavar="LANE[,LANE]",
                     help="Spend ledger lanes this change costs in (read from the ledger, never typed in)")
    hca.add_argument("--spend-note-prefix", default="", help="Spend ledger rows whose note starts with this")
    hca.add_argument("--spend-since", default=None, help="Ledger window start, ISO date or time (default: the change)")
    hca.add_argument("--spend-until", default=None,
                     help="Ledger window end, ISO date or time (default: the judge date)")
    hca.add_argument("--spend-usd", type=float, default=None, help="Cost paid outside the spend ledger, USD")
    hca.add_argument("--expected-effect", type=float, default=None,
                     help="Gain hoped for, in the metric's units (e.g. 0.05, or -6 for six fewer issues)")
    hca.add_argument("--expected-value", default="",
                     help='What the gain is worth, in words (e.g. "~$105/month on audit_batch")')
    hcs = hc_sub.add_parser("spend", help="Add a cost paid for a change outside the spend ledger (a new line; "
                                          "the change's own line is never rewritten)")
    hcs.add_argument("id", help="The change id (hc-…)")
    hcs.add_argument("--usd", type=float, required=True, help="USD paid")
    hcs.add_argument("--note", required=True, help="What it paid for (at least 10 characters)")
    hco = hc_sub.add_parser("observe", help="Record the metric's value now (a gate metric is read from the gate)")
    hco.add_argument("id", help="The change id (hc-…)")
    hco.add_argument("--value", type=float, default=None, help="Manual metric: its value now")
    hco.add_argument("--n", type=int, default=None, help="Manual metric: sample behind --value")
    hco.add_argument("--min-n", type=int, default=None, help="Manual metric: smallest sample that counts")
    hcl = hc_sub.add_parser("list", help="Every change with its latest verdict")
    hcl.add_argument("--json", action="store_true", help="Print the report as JSON")
    hcl.add_argument("--due", action="store_true",
                     help="Only changes past their judge date with no verdict, and why each has none")

    at = sub.add_parser("agent-token", help="Per-agent API tokens (#270, #512): add, revoke, rotate, list (the file "
                        "keeps hashes only; same as /ui/agents/tokens)")
    at_sub = at.add_subparsers(dest="at_command", required=True)
    ata = at_sub.add_parser("add", help="Make a token for one agent; it is printed once and never stored")
    ata.add_argument("--agent", required=True, help="<tool>[:<model>], e.g. claude-code:claude-opus-5.5; a work token "
                     "only for a model in agent_tokens.LISTED_MODELS")
    ata.add_argument("--scope", choices=["read", "work", "admin"], default="work",
                     help="work: claim, status, feedback, validate_patch; admin: decisions and overrides too")
    ata.add_argument("--expires-days", type=int, default=None, help="Refuse the token after this many days")
    ata.add_argument("--label", default="", help="The machine it is for (a host name), shown in list and usage")
    ata.add_argument("--note", default="", help="Why it exists")
    ata.add_argument("--confirm-admin", action="store_true", help="Required with --scope admin")
    ata.add_argument("--suite-line", action="store_true",
                     help="Print the Argus suite file line (AUDIT_WORK_<MODEL>=...) instead of the bare token")
    atr = at_sub.add_parser("revoke", help="Refuse tokens from the next request on (every filter given must match)")
    atr.add_argument("--agent", default="", help="Every live token of this agent")
    atr.add_argument("--label", default="", help="Every live token labelled for this machine")
    atr.add_argument("--sha", default="", help="The token whose sha256 starts with this (from list)")
    atro = at_sub.add_parser("rotate", help="Issue a replacement (same agent, scope, label, expiry length) and "
                             "revoke the old one after tokens.rotate_grace_hours")
    atro.add_argument("--sha", required=True, help="The token to replace: its sha256 prefix (from list)")
    atro.add_argument("--grace-hours", type=float, default=None,
                      help="Hours the old token keeps working (default tokens.rotate_grace_hours in limits.yaml)")
    atro.add_argument("--suite-line", action="store_true", help="Print the suite file line instead of the bare token")
    atl = at_sub.add_parser("list", help="Every token: agent, scope, label, dates and a hash prefix")
    atl.add_argument("--json", action="store_true", help="Print the rows as JSON")

    mg = sub.add_parser("merge-grant", help="Merge grants (#546 task 5): a person's standing permission for the "
                        "server's merge route, with a required expiry; same as /audit/autonomy/grants")
    mg_sub = mg.add_subparsers(dest="mg_command", required=True)
    mga = mg_sub.add_parser("add", help="Let the merge route merge for an agent in named repos while its rank is pr "
                            "(never past the sensitive list, policy paths, a suspension, an unvalidated diff, red CI "
                            "or a repo whose CI isn't a merge signal)")
    mga.add_argument("--agent", required=True, help="<tool>[:<model>], or * for any agent")
    mga.add_argument("--repo", action="append", required=True, help="A repo it covers (repeat for more)")
    mga.add_argument("--tier-ceiling", default="", choices=["", "LOW", "MEDIUM", "HIGH"],
                     help="Only PRs up to this risk tier (default: any tier)")
    mga.add_argument("--reason", required=True, help="Why (20+ characters)")
    mga.add_argument("--by", required=True, help="Who gives it (your name)")
    mga.add_argument("--expires-days", type=float, required=True, help="Days until it ends (at most 30)")
    mgr = mg_sub.add_parser("revoke", help="End a live grant now")
    mgr.add_argument("--id", required=True, help="The grant id (mg-…)")
    mgr.add_argument("--reason", required=True, help="Why (20+ characters)")
    mgr.add_argument("--by", required=True, help="Who revokes it")
    mgl = mg_sub.add_parser("list", help="The live grants")
    mgl.add_argument("--json", action="store_true", help="Print them as JSON")

    tg = sub.add_parser("tag-grant", help="Tag grants (#608): a person's standing permission for the server's tag "
                        "route in one repo at one level, with a required expiry; same as /audit/autonomy/tag-grants")
    tg_sub = tg.add_subparsers(dest="tg_command", required=True)
    tga = tg_sub.add_parser("add", help="Let the tag route tag a repo at a level and those below it (nightly < rc < "
                            "release), while every other condition of the level holds")
    tga.add_argument("--repo", required=True, help="The repo it covers (one)")
    tga.add_argument("--level", required=True, choices=["nightly", "rc", "release"])
    tga.add_argument("--reason", required=True, help="Why (20+ characters)")
    tga.add_argument("--by", required=True, help="Who gives it (your name)")
    tga.add_argument("--expires-days", type=float, required=True, help="Days until it ends (at most 30)")
    tgr = tg_sub.add_parser("revoke", help="End a live tag grant now")
    tgr.add_argument("--id", required=True, help="The grant id (tg-…)")
    tgr.add_argument("--reason", required=True, help="Why (20+ characters)")
    tgr.add_argument("--by", required=True, help="Who revokes it")
    tgl = tg_sub.add_parser("list", help="The live tag grants")
    tgl.add_argument("--json", action="store_true", help="Print them as JSON")

    tagp = sub.add_parser("tag", help="The tag route (#608): decide says whether the server would tag a repo at a "
                         "level now and why; run tags it (nightly, rc or release), refusing with every reason; "
                         "nightly (the timer's step) asks it for every level each live tag grant covers")
    tagp.add_argument("action", choices=["decide", "run", "nightly"])
    tagp.add_argument("--repo", action="append", default=None,
                      help="decide, run: the repo (required); nightly: only this granted repo (repeat for more)")
    tagp.add_argument("--level", choices=["nightly", "rc", "release"], help="decide, run: the level (required)")
    tagp.add_argument("--dry-run", action="store_true", help="run, nightly: answer as decide does, tag nothing")
    tagp.add_argument("--json", action="store_true", help="Print the answer as JSON")

    me = sub.add_parser("merge-enforcement", help="Is the merge route the only thing merging into dev? Read-only: "
                        "branch protection per repo (check), merges the route's log doesn't account for (reconcile), "
                        "the merge credential works (credential)")
    me.add_argument("action", choices=["check", "reconcile", "credential"],
                    help="credential: which merge credential is set and, for a GitHub App, mint one token per repo "
                         "and report success or why not (the token is never printed)")
    me.add_argument("--repo", action="append", default=None, help="Only this repo (repeat for more)")
    me.add_argument("--days", type=int, default=14, help="reconcile: how far back to look")
    me.add_argument("--all-tags", action="store_true", help="check: report whether nightly-* and v* tags are "
                    "restricted on every repo, not only on those with a live tag grant")
    me.add_argument("--json", action="store_true", help="Print the report as JSON")

    ag = sub.add_parser("agents", help="Per-agent reports (#501)")
    ag_sub = ag.add_subparsers(dest="agents_command", required=True)
    agu = ag_sub.add_parser("usage", help="Per agent token (and the shared token): API calls, claims, validate_patch "
                            "runs, packs resolved/unverified/wontfix, PRs and pack-loop spend, this budget month and "
                            "the last 7 days")
    agu.add_argument("--json", action="store_true", help="Print the report as JSON")

    acts = sub.add_parser("actions", help="The action record (#546): each agent action with model, tier, outcome, "
                          "tokens and backed cost, joined from the action log, pack-loop logs and spend ledger")
    for flag in ("agent", "model", "tier", "repo"):
        acts.add_argument(f"--{flag}", default=None, help=f"Only this {flag}")
    acts.add_argument("--type", dest="action_type", default=None, help="Only this action type (claim, validate, "
                      "session, scan …)")
    acts.add_argument("--since", default=None, help="ISO date or time (default: 7 days before --until)")
    acts.add_argument("--until", default=None, help="ISO date or time; a bare date includes that day (default: now)")
    acts.add_argument("--group-by", default=None, help="Comma-separated fields to summarise by (action_type, model, "
                      "tier, agent, repo, finding_class, billing, source, outcome, error_class, origin, security)")
    acts.add_argument("--limit", type=int, default=50, help="Records shown, newest first (at most 5000)")
    acts.add_argument("--offset", type=int, default=0)
    acts.add_argument("--json", action="store_true", help="Print the report as JSON")

    costeff = sub.add_parser("cost-efficiency", help="Cost per successful outcome by action type, model and tier, "
                             "waste by cause, cheaper-model cells (#546); cost never moves a rank")
    costeff.add_argument("--since", default=None, help="ISO date or time (default: 30 days before --until)")
    costeff.add_argument("--until", default=None, help="ISO date or time; a bare date includes that day (default: now)")
    costeff.add_argument("--json", action="store_true", help="Print the report as JSON")

    prus = sub.add_parser("pr-usage", help="Tokens, billed dollars and a list-price estimate per merged PR, from "
                          "interactive and loop sessions, and what no PR accounts for (auditor/pr_usage.py)")
    prus.add_argument("--since", default=None, help="First UTC day, a date (default: 30 days before --until)")
    prus.add_argument("--until", default=None, help="Last UTC day, a date (default: today)")
    prus.add_argument("--all-repos", action="store_true", help="Name PRs of repos outside the auditor too; without it "
                      "they are one line")
    prus.add_argument("--refresh", action="store_true", help="First read from GitHub when PRs were made and merged "
                      "(read-only; the nightly step does this)")
    prus.add_argument("--top", type=int, default=20, help="Merged PRs listed, costliest first (--json has every PR)")
    prus.add_argument("--json", action="store_true", help="Print the report as JSON")

    prsz = sub.add_parser("pr-sizes", help="Size the PRs the cost report's sessions worked on (own hand-written "
                          "added lines, generated files and stack parents left out) into pr_sizes.json; read-only "
                          "on GitHub")
    prsz.add_argument("--limit", type=int, default=None, help="PRs sized in this run (default: the nightly's)")

    tst = sub.add_parser("model-taste", help="Work packs already fixed again on an outside or local model, chat only (no "
                         "claim, validation or PR), on public opted-in repos; results beside the real fix")
    tst.add_argument("--model", action="append", default=[], help="<provider>/<model>, repeatable "
                     "(e.g. openrouter/z-ai/glm-5.3:free, ollama/qwen3.6:35b-a3b)")
    tst.add_argument("--packs", type=int, default=5, help="Cases per model (default 5)")
    tst.add_argument("--max-added", type=int, default=None, help="Largest fix, in added lines (default 80)")
    tst.add_argument("--dry-run", action="store_true", help="List the cases and each model's rate; send nothing")
    tst.add_argument("--report", action="store_true", help="Sum the results on disk; send nothing")

    cmp_ = sub.add_parser("compare", help="Hash-split comparisons of agents within a tier (config/comparisons.yaml, "
                          "#546): where a pack falls, the paired report, a priced sample; informs a person, moves no rank")
    cmp_sub = cmp_.add_subparsers(dest="compare_cmd", required=True)
    ca = cmp_sub.add_parser("assign", help="Which comparison and arm a pack falls in, and why")
    ca.add_argument("pack", help="Pack id")
    ca.add_argument("--json", action="store_true", help="Print it as JSON")
    cr = cmp_sub.add_parser("report", help="Per comparison and arm: assigned, attempted, resolved (credited), wontfix, "
                            "errors, skipped and why, later outcomes, cost; per pair, the gap and what n can detect")
    cr.add_argument("--json", action="store_true", help="Print the report as JSON")
    ce = cmp_sub.add_parser("effort", help="The fix loop's thinking trial (fix_loop_effort in config/models.yaml): packs, "
                            "credited resolves and cost at the lower effort against the provider's default")
    ce.add_argument("--json", action="store_true", help="Print the report as JSON")
    cs = cmp_sub.add_parser("sample", help="A fixed sample of a comparison's open packs per arm, priced from the run "
                            "logs; spends nothing (run it with the pack-loop line it prints)")
    cs.add_argument("comparison", help="Comparison name")
    cs.add_argument("--per-arm", type=int, default=40, help="Packs per arm (default 40)")
    cs.add_argument("--dry-run", action="store_true", required=True,
                    help="Required: this command only prices; the pack loop runs the sample")
    cs.add_argument("--json", action="store_true", help="Print it as JSON")

    mix_ = sub.add_parser("mix", help="The models that share a job's work (config/models.yaml): what each job runs, and "
                          "which model a unit falls to")
    mix_sub = mix_.add_subparsers(dest="mix_cmd", required=True)
    ms = mix_sub.add_parser("show", help="Each job's model or mix, its effort and where that is set; each mix's shares")
    ms.add_argument("--json", action="store_true", help="Print it as JSON")
    ma = mix_sub.add_parser("assign", help="Which model of a mix each unit of a file falls to, and why; calls no model")
    ma.add_argument("mix", help="Mix name")
    ma.add_argument("repo", help="Repo name, as the repo config lists it")
    ma.add_argument("path", help="File path within the repo")
    ma.add_argument("--symbol", default="", help="Only this symbol's units")
    ma.add_argument("--json", action="store_true", help="Print it as JSON")

    from datetime import date

    mr = mix_sub.add_parser("report", help="Per model of a mix: units, findings, what became of them and cost, with "
                            "intervals; per pair better, worse or not enough data. Calls no model")
    mr.add_argument("--mix", default="finders", help="Mix name (default finders)")
    mr.add_argument("--start", type=date.fromisoformat, help="First UTC day (default: the mix's first night)")
    mr.add_argument("--end", type=date.fromisoformat, help="Last UTC day (default: today)")
    mr.add_argument("--json", action="store_true", help="Print it as JSON")
    mp = mix_sub.add_parser("paired", help="Price the paired sample: the same units reviewed by every model of a mix. "
                            "Only a dry run exists; calls no model")
    mp.add_argument("--mix", default="finders", help="Mix name (default finders)")
    mp.add_argument("--units", type=_positive_int, default=200, help="Units in the sample (default 200)")
    mp.add_argument("--dry-run", action="store_true", required=True, help="Required: this command only prices")
    mp.add_argument("--json", action="store_true", help="Print it as JSON")

    cd_ = cmp_sub.add_parser("draw", help="Draw a comparison's fixed sample from the packs the loop would pick, "
                             "balanced over repos, each arm from the same packs (auditor/comparison_sample.py)")
    cd_.add_argument("comparison", help="Comparison name")
    cd_.add_argument("--per-arm", type=int, default=40, help="Packs per arm (default 40)")
    cd_.add_argument("--write", nargs="?", const="", default=None, metavar="PATH",
                     help="Write the sample file (default: the comparison's sample: path, else "
                          "config/samples/<name>.json); without it, only print")
    cd_.add_argument("--json", action="store_true", help="Print it as JSON")
    crun = cmp_sub.add_parser("run", help="Work what is left of a comparison's fixed sample, each pack once, within "
                              "tonight's budgets; stops and says why (sample done, budgets, a failing provider)")
    crun.add_argument("comparison", help="Comparison name")
    crun.add_argument("--budget-usd", type=float, default=None,
                      help="The most Claude sessions may spend in this run (capped by what Anthropic's night budget "
                           "has left); required unless --dry-run or --nightly")
    crun.add_argument("--nightly", action="store_true",
                      help="Before the nightly loop (ai-audit-pack-loop.service): the Claude budget is "
                           "spend.compare_night_usd in ~/.config/ai-code-auditor/limits/limits.yaml (null: no Claude session)")
    crun.add_argument("--until", default="", help="Start no session after this local time (HH:MM): the hard stop")
    crun.add_argument("--window-minutes", type=_positive_int, default=None,
                      help="Start no session more than this many minutes after the run starts (--nightly: "
                           "pack_loop.compare_window_minutes in config/limits.yaml); --until still stops it first")
    crun.add_argument("--dry-run", action="store_true", help="Say what would run and price it; spends nothing")
    crun.add_argument("--json", action="store_true", help="Print it as JSON")

    tenv = sub.add_parser("test-env", help="Can validate_patch run each project's tests? Collects tests in the "
                          "validator's own envs, per repo (no tests run); reports missing test deps")
    tenv.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable); others keep their last result")
    tenv.add_argument("--workers", type=int, default=3, help="Repos checked in parallel")
    tenv.add_argument("--timeout", type=int, default=None, help="Seconds each project's test collection may take")
    tenv.add_argument("--json", action="store_true", help="Print the full report as JSON")
    tenv.add_argument("--cached", action="store_true", help="Show the last report instead of re-checking")

    st = sub.add_parser("structure", help="Module cycles and private imports inside each repo's dev (report-only, no LLM)")
    st.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable); others keep their last result")
    st.add_argument("--json", action="store_true", help="Print the full report as JSON")
    st.add_argument("--cached", action="store_true", help="Show the last report instead of re-scanning")

    st = sub.add_parser("stranded", help="Agent work outside a PR, and open PRs that are red, conflicting or "
                                         "labelled needs-human, across the suite checkouts (house rules)")
    st.add_argument("--prune", action="store_true", help="Remove worktrees whose branch is merged and tree is clean")
    st.add_argument("--json", action="store_true", help="Print the report as JSON")
    st.add_argument("--path", action="append", default=[], help="Check only this checkout (repeatable)")

    fp = sub.add_parser("feedback-patterns", help="What agents' pack feedback says again and again: scanner rules they "
                                                  "keep calling wrong, and what stops them")
    fp.add_argument("--json", action="store_true", help="Print as JSON")

    pl = sub.add_parser("pack-loop", help="Work the most severe resolvable packs, one headless Claude Code session "
                        "each, under a dollar cap (auditor/pack_loop.py); --dry-run lists the picks, free")
    pl.add_argument("--dry-run", action="store_true", help="List the packs it would work, most severe first; spends nothing")
    pl.add_argument("--nightly", action="store_true",
                    help="The nightly run (ai-audit-pack-loop.service): the budget, session cap and pack count come "
                         "from the limits, `ai-audit budget` (spend.pack_loop_night_usd.anthropic, spend.pack_loop_session_usd, "
                         "pack_loop.night_packs_per_severity, pack_loop.hand_over_packs_per_severity, and for Claude's "
                         "MEDIUM and LOW packs spend.pack_loop_below_high_night_usd) unless given here; a null night budget skips the run. To "
                         "stop it early: systemctl --user kill --kill-whom=main -s INT ai-audit-pack-loop.service "
                         "(its running sessions finish first)")
    pl.add_argument("--limit", type=int, default=None,
                    help="Packs to work at most (default 3; --nightly: no total, a cap per provider and severity instead)")
    pl.add_argument("--budget-usd", type=float, required=False, default=None,
                    help="The run's dollar cap for Claude sessions (an outside model's is its provider's "
                         "spend.pack_loop_night_usd); no session starts whose cap would pass it (required unless --dry-run "
                         "or --nightly)")
    pl.add_argument("--per-pack-usd", type=float, default=None, help="Each session's --max-budget-usd (default 5)")
    pl.add_argument("--severity", action="append", default=[], help="Only this severity (repeatable)")
    pl.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable)")
    pl.add_argument("--ids", default="", help="Only these pack ids (comma-separated), e.g. a chosen sample")
    pl.add_argument("--stale-days", type=int, default=7, help="A claim with no change this long and no PR is taken over")
    pl.add_argument("--until", default="", help="Start no session after this local time (HH:MM)")
    pl.add_argument("--claude", default="", help="Claude Code binary (default $AI_AUDIT_PACK_LOOP_CLAUDE or claude)")
    pl.add_argument("--ci-only", action="store_true", help="Only the CI pass: the loop's open PRs, a fix session for each red one")
    pl.add_argument("--claude-only", action="store_true",
                    help="Give the outside models (Grok, Gemini) no budget in this run: a pack a comparison deals them "
                         "is passed over and waits for the nightly loop, so the run spends only --budget-usd "
                         "(ai-audit-pack-loop-day.service). Without it, a run outside --nightly gives each outside "
                         "provider its whole spend.pack_loop_night_usd")
    pl.add_argument("--model", default="", help="Run every session on this model instead of routing by severity "
                    "(Opus for CRITICAL and security packs; HIGH, MEDIUM and LOW by config/comparisons.yaml, else Opus "
                    "for HIGH and Sonnet for MEDIUM, Haiku for LOW)")
    pl.add_argument("--assign", action="append", default=[], type=_assignment, metavar="MODEL=PACK",
                    help="Work this pack on this model (repeatable), and no other pack: several models in one run, "
                         "pack_loop.night_sessions sessions at once, each provider's night budget shared between its "
                         "sessions. Not with --model, --ids, --nightly or --ci-only; --budget-usd is needed only when a "
                         "Claude model is named. E.g. --assign openrouter/z-ai/glm-5.3=pack-a --assign xai/grok-4.7=pack-b")
    pl.add_argument("--json", action="store_true", help="Print the report as JSON")
    pl.add_argument("--box", action=argparse.BooleanOptionalAction, default=None,
                    help="Run Claude sessions in the agent box (auditor/agent_box.py), or not; default "
                         "config/agent_box.yaml's enabled")
    pl.add_argument("--claim-night", action="store_true",
                    help="The nightly unit's ExecCondition (auditor/night_start.py): exit 0 and record the start if "
                         "the nightly loop hasn't started yet tonight, else exit 1 so systemd skips the unit")

    ps = sub.add_parser("pr-scanner", help="One pass of the cleanup crew's PR bots (auditor/pr_scanner.py): a "
                        "conflict, CI-fix or review session, as its author, for each blocked agent PR, under "
                        "spend.pr_scanner_day_usd; a pass with nothing to do spends nothing")
    ps.add_argument("--bot", default="", choices=["", "conflict_resolution_bot", "red_ci_bot", "review_bot"],
                    help="The one bot to run (its own timer); default: each in turn")
    ps.add_argument("--dry-run", action="store_true", help="List what it would work and what it leaves; no session")
    ps.add_argument("--claude", default="", help="Claude Code binary (default $AI_AUDIT_PACK_LOOP_CLAUDE or claude)")
    ps.add_argument("--json", action="store_true", help="Print the pass as JSON")

    mb = sub.add_parser("merge-bot", help="One pass of merge_bot (auditor/merge_bot.py): ask the server to merge each "
                        "green pack-loop PR it says its agent may merge (no LLM)")
    mb.add_argument("--dry-run", action="store_true", help="Say what it would ask for; merge nothing")

    lq = sub.add_parser("landing-queue", help="One pass of the landing queue (auditor/landing_queue.py), on the server: "
                        "test the PRs a person labelled approved-to-land together on dev, merge a batch that passed (no LLM)")
    lq.add_argument("--status", action="store_true", help="Print what is queued and the trial's numbers; run nothing")

    es = sub.add_parser("error-signatures", help="A night's session errors per provider, by signature "
                        "(auditor/error_signatures.py): how many, and which are new; reads the logs, no LLM")
    es.add_argument("--night", default="", metavar="YYYY-MM-DD", help="The run logs' date (default: today, UTC)")

    ia = sub.add_parser("issues-audit", help="One run of issues_audit_bot (auditor/issues_audit.py): say which open issues "
                        "of this repo merged work already fixed or made stale, under spend.issues_audit_run_usd; --dry-run "
                        "prices it, free")
    ia.add_argument("--dry-run", action="store_true", help="Say which issues it would read and the price; no model call")
    ia.add_argument("--list-only", action="store_true", help="Ask the model, and print the verdicts without posting any")

    ab = sub.add_parser("agent-box", help="The agent box pack-loop sessions run in (auditor/agent_box.py): setup "
                        "builds the images, network and egress proxy; check also proves what a box can reach and "
                        "mints the agent App's token for a repo; probe starts a real box and tries from inside what "
                        "it must refuse (auditor/agent_box_probe.py, the watchdog's nightly box check) (no LLM)")
    ab.add_argument("action", choices=["setup", "check", "probe"])
    ab.add_argument("--repo", default="", help="With check: mint the agent App's token for this repo's GitHub slug")
    ab.add_argument("--json", action="store_true", help="Print the result as JSON")

    au = sub.add_parser("agent-user", help="The OS user interactive agents run as (auditor/agent_user.py): check, run as "
                        "that user, tries what it must not be able to do to the owner's account (no LLM)")
    au.add_argument("action", choices=["check"])
    au.add_argument("--owner", required=True, help="The owner's user name on this host")
    au.add_argument("--repo", action="append", required=True, metavar="OWNER/NAME",
                    help="A GitHub repo agents push to: its login must be able to push and not administer it (repeatable)")
    au.add_argument("--json", action="store_true", help="Print the results as JSON")

    wd = sub.add_parser("watchdog", help="Early warning (#364): model checks, quiet spend lanes, stuck merge retries, "
                        "unreadable repos, a scanner canary, provider spend that stops, jumps or nears its cap, and "
                        "unpriced models or price changes (#501), services and timers that are down, here and in the API container; alerts once (no LLM)")
    wd.add_argument("--only", default="",
                    help="Comma-separated checks to run (model,lanes,retries,poll,canary,spend,prices,services,jobs,...)")
    wd.add_argument("--json", action="store_true", help="Print the checks as JSON")
    wd.add_argument("--no-alert", action="store_true", help="Report only; send no webhook")
    wd.add_argument("--no-container", action="store_true", help="Skip the checks inside the API container")

    tm = sub.add_parser("timers", help="The host's ai-audit timers and jobs: state, recent runs from the journal and a "
                        "line of results each, to reports/timers.json for /ui/timers (no LLM; the watchdog runs it hourly)")
    tm.add_argument("--json", action="store_true", help="Print the snapshot as JSON")

    ma = sub.add_parser("memory-audit", help="Agent memory notes that events have overtaken: closed issues, passed "
                        "dates, missing files and broken links (auditor/memory_audit.py; no LLM, changes nothing)")
    ma.add_argument("--dir", type=Path, help="The memory folder (default: this host's ai-code-auditor sessions')")

    tp = sub.add_parser("triage-prescan", help="Triage packs whose code changed on dev since they were reported, which may be "
                        "solved already (auditor/triage_prescan.py; no LLM, closes nothing)")
    tp.add_argument("--repo", default="", help="Only this repo's (default: every repo's)")
    tp.add_argument("--json", action="store_true", help="Print the list as JSON")
    tp.add_argument("--still-open", nargs="+", metavar="PACK_ID", default=None,
                    help="Record packs you read and found still open, so they are listed again only when their code changes")

    sa = sub.add_parser("standing-agent", help="Recurring agent jobs (config/agents.yaml): list where each "
                        "stands, print one run's prompt, or record a run, quiet ones too (no LLM)")
    sa.add_argument("action", choices=["list", "prompt", "record"])
    sa.add_argument("id", nargs="?", default="", help="The job's id (prompt, record)")
    sa.add_argument("--outcome", choices=["quiet", "messaged", "failed", "done"], default=None, help="record: how it went")
    sa.add_argument("--note", default="", help="record: one line; required unless quiet")
    sa.add_argument("--cost-usd", type=float, default=0.0, help="record: model spend of this run")
    sa.add_argument("--json", action="store_true", help="list: print as JSON")

    rd = sub.add_parser("readiness", help="Agent readiness level per repo from its mirror's dev (#164): Runs, Checked, "
                        "Documented, Guarded, beside its waived and unverified rates; --packs opens readiness packs (no LLM)")
    rd.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable); others keep their last result")
    rd.add_argument("--json", action="store_true", help="Print the full report as JSON")
    rd.add_argument("--cached", action="store_true", help="Show the last report instead of re-checking")
    rd.add_argument("--packs", action="store_true",
                    help="Then open, resolve or close readiness packs from the report, within the caps (#545)")
    rd.add_argument("--dry-run", action="store_true", help="With --packs: say what would change, write no pack")
    rd.add_argument("--doc-refs", action="store_true",
                    help="Only list what each repo's agent docs name that isn't on dev (the doc_refs check, read "
                    "now; writes nothing)")

    rp = sub.add_parser("replay", help="History replay (#63): re-emit the stored repo-audit runs' findings into a "
                        "scratch dir with the real lifecycle applied, and compare pack identity, recurrence links and "
                        "which fixes stuck with what happened (no LLM, no network; never writes the packs or the DB)")
    rp.add_argument("--since", default="", help="Replay runs from this date (ISO); default every stored run")
    rp.add_argument("--days", type=int, default=0, help="Replay runs from the last N days")
    rp.add_argument("--no-landings", action="store_true",
                    help="Date fixes by their resolution, without reading when they landed from the mirrors' history")
    rp.add_argument("--json", action="store_true", help="Print the full report as JSON")
    rp.add_argument("--cached", action="store_true", help="Show the last report instead of replaying")
    pr_ = sub.add_parser("prose-rules", help="Rules in each repo's AGENTS.md/CLAUDE.md and the check that enforces each, "
                         "from its mirror's dev (#59): enforced, unenforced, judgment, no check (report-only; "
                         "model pass opt-in)")
    pr_.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable); others keep their last result")
    pr_.add_argument("--llm", action="store_true", help="Ask a model about the rules no check matched (paid; prose_rules lane)")
    pr_.add_argument("--dry-run", action="store_true", help="Price the model pass and exit: no call, nothing written")
    pr_.add_argument("--model", default=None, help="Model for --llm (default claude-haiku-5-5)")
    pr_.add_argument("--json", action="store_true", help="Print the full report as JSON")
    pr_.add_argument("--cached", action="store_true", help="Show the last report instead of re-reading the docs")

    vt = sub.add_parser("verification-targets", help="Where each repo would gain from a property test or a formal "
                        "check (#917): state machines, retries, leases, round trips, money, from its mirror's dev; "
                        "the tool and the property per language; --packs opens verification packs (no LLM)")
    vt.add_argument("--repo", action="append", default=[], help="Only this repo (repeatable); others keep their last result")
    vt.add_argument("--top", type=int, default=3, help="Targets per repo (default 3)")
    vt.add_argument("--json", action="store_true", help="Print the full report as JSON")
    vt.add_argument("--cached", action="store_true", help="Show the last report instead of re-reading the mirrors")
    vt.add_argument("--packs", action="store_true",
                    help="Then open, refresh or mark obsolete verification packs (kind=verification) from the report")
    vt.add_argument("--dry-run", action="store_true", help="With --packs: say what would change, write no pack")

    gh = sub.add_parser("guard-check", help="Write-time guard rules on one file (the Claude Code PostToolUse hook; "
                        "advice, never evidence)")
    gh.add_argument("--file", default="", help="Check this file and print its hits (default: read the hook's JSON on stdin)")
    gh.add_argument("--summary", action="store_true", help="Show the write-time metric from the hook history instead")

    ev = sub.add_parser("eval", help="Reliability evals (#63)")
    ev_sub = ev.add_subparsers(dest="eval_command", required=True)
    evt = ev_sub.add_parser("trust", help="Gates for the trust upgrade: what passes, fails, lacks data, or isn't built")
    evt.add_argument("--seeded", action="store_true",
                     help="Re-run the seeded-defect eval first (plants bugs in real repos; minutes, no API spend)")
    evt.add_argument("--repos", default="", help="With --seeded: comma-separated repos (default: a weekly sample)")
    evt.add_argument("--guards", action="store_true",
                     help="Re-run seeded recall of proven class guards first (seeds planted in scratch exports; "
                          "minutes, no API spend)")
    evt.add_argument("--json", action="store_true", help="Print the full report as JSON")
    evt.add_argument("--no-record", action="store_true", help="Don't write trust_eval.json or append the history")

    evc = ev_sub.add_parser("classes", help="Score finding classifiers on the private gold set (#53)")
    evc.add_argument("--llm", default="", help="Also score these models, comma-separated (e.g. claude-haiku-5-5)")
    evc.add_argument("--dry-run", action="store_true", help="With --llm: price it, send nothing")
    evc.add_argument("--sync", action="store_true", help="With --llm: streaming API (2x price, no batch wait)")
    evc.add_argument("--json", action="store_true", help="Print the full report as JSON")
    evc.add_argument("--review", action="store_true",
                     help="Second labeller: label held-out findings blind (resumable; no API spend)")
    evc.add_argument("--adjudicate", action="store_true",
                     help="Settle each disagreement between the two labels, shown unattributed")
    evc.add_argument("--limit", type=int, default=0, help="With --review: stop after this many findings")
    evc.add_argument("--council", action="store_true",
                     help="Three models check each held-out label against the pack's code (Batch API, classes lane)")
    evc.add_argument("--outside", action="store_true",
                     help="With --council: outside models (AI_AUDIT_OUTSIDE_MODELS) answer too, on public repos only, "
                          "as a control with no vote")
    evc.add_argument("--blind-set", type=int, default=0, metavar="N",
                     help="Sample N unlabelled finding packs as a fresh blind held-out set, labelled on /ui/class-gold")
    evc.add_argument("--force", action="store_true", help="With --blind-set: replace a set that already has labels")
    evc.add_argument("--promote", action="store_true",
                     help="Make the complete blind set the held-out set (earlier test rows become dev; .bak kept)")
    evc.add_argument("--set", default="", metavar="NAME", help="With --llm: score only this gold set (e.g. test3)")
    evc.add_argument("--settle", action="store_true",
                     help="Once the blind set is scored: queue its misses, mixed with as many it got right, to be "
                          "re-picked blind on /ui/class-gold?settle=1")

    from auditor import governance_surfaces

    governance_surfaces.register_cli_parsers(sub)

    prs_ = sub.add_parser("pr-summary", help="Commit trailers and the PR-body table for packs a change fixes (#73)")
    prs_.add_argument("--pack", action="append", default=[], help="Pack id (repeatable)")
    prs_.add_argument("--range", dest="rev_range", default="",
                      help="Read Pack: trailers from these commits instead (e.g. origin/dev..HEAD)")
    prs_.add_argument("--repo-path", default=".", help="With --range: the checkout to read")
    prs_.add_argument("--trailers", action="store_true", help="Print the commit trailer block instead of the table")
    prs_.add_argument("--title", action="store_true",
                      help="Print the PR title and commit subject (server-side facts, never a finding's title)")
    prs_.add_argument("--evidence", default="", help="With --trailers: evidence kind from validate_patch")
    prs_.add_argument("--waiver", default="", help="With --trailers: the evidence waiver reason")
    prs_.add_argument("--agent", default=os.getenv("AI_AUDIT_AGENT", ""), metavar="TOOL[:MODEL]",
                      help="With --trailers: who made the fix, as an Agent: trailer (default $AI_AUDIT_AGENT)")

    prb_ = sub.add_parser("pr-body", help="Render a v1 structured PR body with at-a-glance status card (#1458)")
    prb_.add_argument("--summary", required=True, help="Concise summary of what changed and why")
    prb_.add_argument("--kind", default="feature", choices=["pack-fix", "class-guard", "feature", "bugfix", "docs", "chore"])
    prb_.add_argument("--draft", action="store_true", help="Mark the PR as a draft")
    prb_.add_argument("--draft-reason", action="append", default=[], choices=["evidence", "sensitive", "blocked"],
                      help="Draft reason (repeatable; aligned with #1459 Draft: line)")
    prb_.add_argument("--waiting-on", action="append", default=[], help="Blocker/wait token (repeatable)")
    prb_.add_argument("--waiting-detail", default="", help="Human-readable detail for the top draft callout")
    prb_.add_argument("--sensitive", action="append", default=[], help="Sensitive area or touches-* label (repeatable)")
    prb_.add_argument("--evidence", default="", help="Verification evidence summary (e.g. 'repro (test_x)')")
    prb_.add_argument("--dep", action="append", default=[], help="Dependency or blocker ref (repeatable, e.g. 'depends on #12')")
    prb_.add_argument("--adr", default="n/a", help="ADR path or 'no-adr: <reason>'")
    prb_.add_argument("--origin", default="", help="Author/tool provenance (e.g. 'agent (claude-code:claude-opus-5.5)')")
    prb_.add_argument("--verification", default="", help="Tests and checks run locally")
    prb_.add_argument("--pack", action="append", default=[], help="Audit pack id (repeatable; renders Audit packs table)")
    prb_.add_argument("--risks", default="", help="Optional risks or follow-ups")
    prb_.add_argument("--json", action="store_true", help="Output JSON with markdown, labels, and validation")

    isb_ = sub.add_parser("issue-body", help="Render a v1 structured GitHub issue body (#1458)")
    isb_.add_argument("--problem", required=True, help="Problem statement or context")
    isb_.add_argument("--type", default="enhancement", choices=["bug", "enhancement", "audit-finding", "class-guard", "ops-incident", "epic"])
    isb_.add_argument("--priority", default="", choices=["", "P0", "P1", "P2", "P3"])
    isb_.add_argument("--area", action="append", default=[], help="Area tag (repeatable)")
    isb_.add_argument("--status", default="open", help="Status (e.g. open, parked (<reopen condition>))")
    isb_.add_argument("--blocked-by", action="append", default=[], help="Blocking PR/issue ref (repeatable)")
    isb_.add_argument("--linked", action="append", default=[], help="Linked pack/PR/issue ref (repeatable)")
    isb_.add_argument("--criterion", action="append", default=[], help="Acceptance criterion checkbox (repeatable)")
    isb_.add_argument("--ref", action="append", default=[], help="Reference link or path (repeatable)")
    isb_.add_argument("--json", action="store_true", help="Output JSON with markdown and validation")

    tr = sub.add_parser(
        "trust",
        help="Trust metrics: false-resolve, reopen, recurrence, scan persistence, agent PR reverts (#52)",
    )
    tr.add_argument("--json", action="store_true", help="Print the full report as JSON")
    tr.add_argument("--cached", action="store_true", help="Show the last report instead of recomputing")
    tr.add_argument("--history", action="store_true", help="Show the recorded trend instead")
    tr.add_argument("--github", action="store_true", help="Re-list agent PRs from GitHub (needs GITHUB_TOKEN)")
    tr.add_argument("view", nargs="?", choices=["status", "recompute", "fixes"],
                    help="status: where each agent stands per tier (rank and why, the run toward the next, what "
                         "broke the last, unlocks, cost beside it), as GET /audit/trust/ranks.json and /ui/trust. "
                         "recompute: the trust metrics, cost efficiency, comparisons, ranks and action record, as "
                         "the batch review's tail computes them; no model call. Exits 1 when a step fails (#641). "
                         "fixes: per agent, how many fixes merged as first validated and how many were "
                         "corrected first, as of the last trust refresh; information only (#713)")
    tr.add_argument("--agent", default="", help="status: only this agent")
    tr.add_argument("--tier", default="", choices=["", "LOW", "MEDIUM", "HIGH"], help="status: only this tier")
    tr.add_argument("--all", action="store_true", help="status: every agent × tier cell, those with no history too")

    wk = sub.add_parser("wiki", help="Generated per-repo wiki (DeepWiki-style): build or show status")
    wk_sub = wk.add_subparsers(dest="wiki_command", required=True)
    wkb = wk_sub.add_parser("build", help="Build wiki pages (notes → drafts → check-and-fix) via the Batch API")
    wkb.add_argument("--repos", default="", help="Comma-separated repo names (default: every enabled repo)")
    wkb.add_argument("--dry-run", action="store_true", help="Price the build without calling the API")
    wkb.add_argument("--sync", action="store_true", help="Streaming Messages API instead of Batch (2x price, no wait)")
    wkb.add_argument("--json", action="store_true", help="Print the build report as JSON")
    wkb.add_argument("--public", action="store_true",
                     help="Build the public variant (public argus repos only, scrubbed inputs) under reports/wiki/_public/")
    wke = wk_sub.add_parser("export", help="Gated public bundle for dragonhound.dev (public argus repos only; no API spend)")
    wke.add_argument("--out", default="", help="Bundle directory (default: <output_dir>/wiki_public)")
    wke.add_argument("--denylist", default="", help="Private deny-list file (default: $AI_AUDIT_OPSEC_DENYLIST or "
                     "~/.config/ai-code-auditor/opsec-denylist.txt); the export won't run without one")
    wke.add_argument("--json", action="store_true", help="Print the export report as JSON")
    wkm = wk_sub.add_parser("topology", help="Gated public topology (JSON) for dragonhound.dev/topology/ (public repos only; no API spend)")
    wkm.add_argument("--out", default="", help="JSON file (default: <output_dir>/topology_public.json)")
    wkm.add_argument("--denylist", default="", help="Private deny-list file (as for export)")
    wkp = wk_sub.add_parser("publish", help="Commit the exported bundle to the private docs repo (bot identity)")
    wkp.add_argument("--bundle", default="", help="Bundle directory (default: <output_dir>/wiki_public)")
    wkp.add_argument("--repo", default="smk762/argus-docs", help="Docs repo (owner/name or a git URL)")
    wkp.add_argument("--checkout", default="", help="Local checkout (default: $AI_AUDIT_DOCS_CHECKOUT or "
                     "~/.cache/ai-code-auditor/argus-docs); machine-managed, local edits are discarded")
    wkp.add_argument("--push", action="store_true", help="Push the commit (without it: commit locally only)")
    wkp.add_argument("--denylist", default="", help="Private deny-list file (as for export)")
    wkp.add_argument("--json", action="store_true", help="Print the result as JSON")
    wkr = wk_sub.add_parser("refresh", help="Rebuild pages with a critical change (at most every wiki.min_interval_days "
                            "per repo), then export + publish; exits without spending while wiki.refresh_paused")
    wkr.add_argument("--repos", default="", help="Comma-separated repo names (default: every enabled repo)")
    wkr.add_argument("--force", action="store_true", help="Rebuild every page now, ignoring staleness and the weekly limit")
    wkr.add_argument("--dry-run", action="store_true", help="Show the plan and its price; no API calls, nothing written")
    wkr.add_argument("--no-publish", action="store_true", help="Skip export + publish to the docs repo")
    wkr.add_argument("--no-push", action="store_true", help="Commit to the docs checkout but don't push")
    wkr.add_argument("--all-public", action="store_true",
                     help="Also build a public variant for public repos whose internal pages already pass the gate")
    wkr.add_argument("--ignore-pause", action="store_true",
                     help="Run even while wiki.refresh_paused is true in config/limits.yaml (a person's choice to spend)")
    wkr.add_argument("--json", action="store_true", help="Print the run record as JSON")
    wki = wk_sub.add_parser("ingest", help="Send wiki sections to the audit RAG collection (rag-ingest)")
    wki.add_argument("--repos", default="", help="Comma-separated repo names (default: every built repo)")
    wki.add_argument("--json", action="store_true", help="Print the result as JSON")
    wks = wk_sub.add_parser("status", help="Show built repos, their source SHAs and the wiki lane budget")
    wks.add_argument("--json", action="store_true", help="Print as JSON")

    return parser


def _run_search(args) -> None:
    import json as _json

    from auditor import rag_client

    try:
        res = rag_client.search(args.query, repo=args.repo or None, kind=args.kind or None, top_k=args.top_k)
    except (ValueError, RuntimeError) as exc:
        raise SystemExit(f"search failed: {exc}") from exc
    if args.json:
        print(_json.dumps(rag_client.untrusted_hits(res), indent=2))
        return
    from auditor import untrusted

    hits = res.get("hits") or []
    tags = ", ".join(res.get("tags") or []) or "no filter"
    print(f"{len(hits)} hit(s) from {res.get('collection')} ({tags})")
    if hits:
        print(untrusted.NOTE)
    for i, h in enumerate(hits, 1):
        # The title and text quote the scanned repo (#311): one block per hit, the text cut before it's wrapped.
        print(f"\n{i}. {h.get('doc_id') or ''}  [{h.get('score')}]")
        if h.get("url"):
            print(f"   {h['url']}")
        text = " ".join((h.get("text") or "").split())
        quoted = untrusted.escape(f"{h.get('title') or ''}\n{text[:300]}{'…' if len(text) > 300 else ''}")
        print(untrusted.wrap_escaped(quoted))


def _run_wiki(args) -> None:
    import json as _json
    from collections import Counter

    from auditor.config import load_ecosystem_config
    from auditor.spend_ledger import get_ledger

    out = load_ecosystem_config().output_dir
    if args.wiki_command == "ingest":
        from wiki.rag import ingest

        names = [n.strip() for n in args.repos.split(",") if n.strip()]
        res = ingest(out, {n: None for n in names} if names else None)
        if args.json:
            print(_json.dumps(res, indent=2))
            return
        if "skipped" in res:
            print(f"skipped: {res['skipped']}")
            return
        for repo, r in res["repos"].items():
            print(f"  {repo:22} {'ok' if r.get('ingested') else 'FAILED'} {r.get('count', 0)} sections"
                  + (f" ({r.get('status_code', '')} {r.get('error', '')})" if not r.get("ingested") else ""))
        if res.get("error"):
            print(res["error"])
        print(f"{res['count']} sections ingested")
        return
    if args.wiki_command == "refresh":
        from wiki.refresh import refresh

        names = [n.strip() for n in args.repos.split(",") if n.strip()] or None
        rec = refresh(out, names, force=args.force, dry_run=args.dry_run, publish=not args.no_publish,
                      push=not args.no_push, all_public=args.all_public, ignore_pause=args.ignore_pause)
        if args.json:
            print(_json.dumps(rec, indent=2))
            return
        if rec.get("paused"):
            print(f"wiki refresh {rec['paused']}; nothing spent")
            return
        for item in rec["plan"]:
            print(f"  rebuild   {item['repo'] + '/' + item['variant']:32} {', '.join(item['pages'])}")
            for page, why in sorted(item["reasons"].items()):
                print(f"              {page:13} {why[:110]}")
        for key, pages in sorted((rec.get("kept") or {}).items()):
            for page, why in sorted(pages.items()):
                print(f"  keep      {key:32} {page:13} {why[:90]}")
        for key, pages in sorted((rec.get("renumbered") or {}).items()):
            print(f"  renumber  {key:32} {', '.join(pages)} (cited code moved; citations follow it, no model call)")
        for key, why in sorted(rec["skipped"].items()):
            print(f"  skip      {key:32} {why}")
        for item in rec.get("deferred") or []:
            print(f"  deferred  {item['repo'] + '/' + item['variant']:32} ~${item['estimate_usd']:.2f} (over the wiki budget left)")
        money = rec["estimate_usd"] if args.dry_run else rec["cost_usd"]
        print(f"{'estimated' if args.dry_run else 'cost'} ${money:.2f}")
        for variant, b in rec["builds"].items():
            if b["stopped"]:
                print(f"{variant} build stopped: {b['stopped']}")
        if pub := rec.get("publish"):
            print("publish: " + (pub["error"] if "error" in pub else
                  f"{'new commit ' + str(pub['pin']['commit'])[:10] if pub['changed'] else 'unchanged'}"
                  + (" (pushed)" if pub.get("pushed") else "")))
        return
    if args.wiki_command == "publish":
        from pathlib import Path as _P

        from wiki.publish import publish

        res = publish(args.bundle or _P(out) / "wiki_public", repo=args.repo, checkout=args.checkout or None,
                      push=args.push, denylist_path=args.denylist or None)
        if args.json:
            print(_json.dumps(res, indent=2))
            return
        if not res["changed"]:
            print(f"unchanged: {res['repo']} already has bundle {res['bundle_sha256'][:12]} (commit {str(res['commit'])[:10]})")
            return
        print(f"committed {str(res['commit'])[:10]} to {res['checkout']} ({len(res['repos'])} repos)"
              + (" and pushed" if res["pushed"] else "; not pushed (add --push)"))
        print("docs.lock.json for dragonhound-site:")
        print(_json.dumps(res["pin"], indent=2))
        return
    if args.wiki_command == "topology":
        from pathlib import Path as _P

        from auditor.topology_public import export as export_map

        dest = _P(args.out or _P(out) / "topology_public.json")
        data = export_map(dest, denylist_path=args.denylist or None)
        kinds = Counter(n["kind"] for n in data["nodes"])
        print(f"topology: {dest} ({kinds['repo']} repos, {kinds['service']} services, {len(data['edges'])} edges)")
        return
    if args.wiki_command == "export":
        from wiki.public import export

        rep = export(out, args.out or None, denylist_path=args.denylist or None).to_dict()
        if args.json:
            print(_json.dumps(rep, indent=2))
            return
        print(f"bundle: {rep['out_dir']}")
        for name, pages in rep["exported"].items():
            print(f"  exported  {name:22} {', '.join(pages)}")
        for name, why in rep["skipped"].items():
            print(f"  skipped   {name:22} {why}")
        if rep["refused"]:
            print(f"{len(rep['refused'])} page(s) refused by the opsec gate; details (with the matched text) in "
                  f"{out}/wiki_public_report.json, which stays outside the bundle")
        return
    if args.wiki_command == "status":
        from wiki.build import wiki_dir

        try:
            idx = _json.loads((wiki_dir(out) / "INDEX.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            idx = {"repos": {}}
        led = get_ledger()
        payload = {**idx, "wiki_spent_usd": round(led.spent("wiki", profile=led.scope()), 2), "wiki_cap_usd": led.caps().get("wiki"),
                   "wiki_left_usd": round(led.remaining("wiki"), 2)}
        if args.json:
            print(_json.dumps(payload, indent=2))
            return
        print(f"wiki lane: ${payload['wiki_spent_usd']:.2f} spent of ${payload['wiki_cap_usd'] or 0:.2f} "
              f"this budget month (${payload['wiki_left_usd']:.2f} left)")
        for name, r in sorted(idx.get("repos", {}).items()):
            print(f"  {name:22} {str(r.get('source_sha') or '')[:10]:10} {r.get('pages', 0)} pages  built {r.get('built_at')}")
        if not idx.get("repos"):
            print("  no repos built yet: ai-audit wiki build --repos <name> --dry-run")
        return

    from wiki.build import build

    names = [n.strip() for n in args.repos.split(",") if n.strip()] or None
    rep = build(names, out, mode="sync" if args.sync else "batch", dry_run=args.dry_run,
                public=getattr(args, "public", False)).to_dict()
    if args.json:
        print(_json.dumps(rep, indent=2))
        return
    if rep["dry_run"]:
        print(f"dry run: {len(rep['repos'])} repos, {rep['stages']['notes']['requested']} files need notes, "
              f"estimated ${rep['estimate_usd']:.2f} ({'sync' if args.sync else 'batch'}); "
              f"wiki lane has ${rep['wiki_lane_left_usd']:.2f} left")
        for name, r in rep["repos"].items():
            if r["skipped"]:
                print(f"  {name}: skipped ({r['skipped']})")
        return
    for name, r in rep["repos"].items():
        state = r["skipped"] or f"{len(r['pages_written'])} pages written, {r['dropped_claims']} claims dropped"
        failed = f"; failed: {r['pages_failed']}" if r["pages_failed"] else ""
        print(f"  {name:22} {state}{failed}")
    print(f"cost ${rep['cost_usd']:.2f}; wiki lane has ${rep['wiki_lane_left_usd']:.2f} left")
    if rep["stopped"]:
        raise SystemExit(f"stopped: {rep['stopped']}")


def _refresh_pr_intel_quietly() -> dict:
    """merge-poll tail: refresh blocked-PR intel; never fails the poll."""
    from auditor.pr_intel import pr_intel_enabled, refresh

    if not pr_intel_enabled():
        return {"skipped": "AI_AUDIT_PR_INTEL=0"}
    try:
        return {"counts": refresh()["counts"]}
    except Exception as exc:  # noqa: BLE001 - the poll result matters more
        return {"error": str(exc)[:300]}


def _run_eval_classes(args) -> None:
    from auditor import finding_class as fc
    from auditor import finding_class_review as review

    if args.blind_set or args.promote or args.settle:
        from auditor import class_gold

        try:
            if args.settle:
                q = class_gold.build_settle(_output_dir_default())
                print(f"{len(q['ids'])} findings of {q['set']} to re-pick on /ui/class-gold?settle=1")
                return
            if args.promote:
                moved = class_gold.promote()
                print(f"promoted: {moved['blind_to_test']} blind rows are now test, {moved['test_to_dev']} earlier "
                      "test rows are now dev (.bak files kept)")
                return
            q = class_gold.build_queue(_output_dir_default(), n=args.blind_set, force=args.force)
        except (FileExistsError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        print(f"blind set: {len(q['items'])} of {q['candidates']} unlabelled finding packs; label them on "
              f"/ui/class-gold ({class_gold.queue_path()})")
        return
    if args.council:
        from auditor import finding_class_council as council

        first = review.load_gold(reviewed=False)
        clients, scope, models = [], None, []
        if args.outside:
            from auditor import outside_models as om

            models = om.configured_models()
            if not models:
                raise SystemExit("--outside: no outside model has its key set (AI_AUDIT_OUTSIDE_MODELS; "
                                 "AI_AUDIT_GEMINI_API_KEY, else the suite's GEMINI_API_KEY)")
        if models and not args.dry_run:
            from auditor import public_scope

            scope = public_scope.PublicScope()
            cache = Path(_output_dir_default()) / "_classes"
            clients = [om.OutsideClient(m, cache, lane=council.LANE) for m in models]
        out = council.run(first, _output_dir_default(), Path(_output_dir_default()) / "agent_packs",
                          mode="sync" if args.sync else "batch", dry_run=args.dry_run,
                          outside=clients, scope=scope)
        if args.dry_run:
            print(f"council: {out['n']} findings, {out['requests']} requests, estimated ${out['est_usd']:.4f}")
            if models:  # which findings they may see is only known once the real run looks each repo up
                print(f"not in that estimate: {', '.join(models)}, up to {-(-out['n'] // council.CHUNK)} "
                      "requests each (public repos only)")
            return
        oc = out["outcomes"]
        print(f"council on {out['n']} held-out labels: confirmed {oc.get('confirmed', 0)}, relabelled "
              f"{oc.get('relabelled', 0)}, contested {oc.get('contested', 0)}, split {oc.get('split', 0)} "
              f"(fidelity {out['fidelity']:.0%}); spent ${out['cost_usd']:.4f}, {out['failed_requests']} failed")
        for model, o in out["outside"].items():
            agree = "n/a" if o["agreement"] is None else f"{o['agreement']:.0%}"
            skipped = ", ".join(f"{n} {why}" for why, n in o["skipped"].items()) or "none"
            print(f"outside {model}: agrees with the council on {agree} of {o['settled']} settled "
                  f"({o['eligible']} eligible; skipped {skipped}; {o['sent']} sent, {o['cached']} cached, "
                  f"{o['failed_requests']} failed)")
        print(f"details: {fc.eval_dir() / council.SUMMARY_NAME}")
        return
    if args.review or args.adjudicate:
        first = review.load_gold(reviewed=False)
        if not first:
            raise SystemExit(f"No gold set under {fc.eval_dir()} (finding_classes_*.jsonl).")
        try:
            n = review.run_blind(first, limit=args.limit or None) if args.review else review.run_adjudicate(first)
        except (EOFError, KeyboardInterrupt):
            n = None
        print(f"\nsaved to {review.review_path()}" + (f" ({n} this session)" if n is not None else ""))
        _print_agreement(review.agreement(first, review.load_reviews()))
        return
    rows = review.load_gold()
    if not rows:
        raise SystemExit(f"No gold set under {fc.eval_dir()} (finding_classes_*.jsonl).")
    if args.set:
        rows = [r for r in rows if r.get("set", "dev") == args.set]
        if not rows:
            raise SystemExit(f"No gold rows in set {args.set!r}.")
    if args.llm:
        from auditor import finding_class_llm as llm

        rows = llm.with_paths(rows, _output_dir_default())  # v4 decides test_quality by location
    reports = {"rules": fc.evaluate(rows)}
    priced = []
    for model in [m.strip() for m in args.llm.split(",") if m.strip()]:
        system = llm.frozen_system(_output_dir_default(), review.load_gold(reviewed=False), freeze=not args.dry_run)
        out = llm.classify_rows(rows, model, _output_dir_default(), system=system,
                                mode="sync" if args.sync else "batch", dry_run=args.dry_run)
        priced.append(out)
        if out["preds"] is not None:
            llm.save_gold_preds(_output_dir_default(), rows, model, out["preds"])
            reports[model] = fc.evaluate(rows, predict=llm.predictor(rows, out["preds"]))
    if priced and all(p["preds"] is not None for p in priced):
        cp = llm.consensus_predictor(_output_dir_default())
        if cp:
            reports["consensus"] = fc.evaluate(rows, predict=cp)
    if args.json:
        print(json.dumps({"priced": [{k: v for k, v in p.items() if k != "preds"} for p in priced],
                          "reports": reports}, indent=2))
        return
    for p in priced:
        spent = f", spent ${p['cost_usd']:.4f} ({p['reused']} reused, {p['failed']} failed)" if "cost_usd" in p else ""
        print(f"{p['model']}: {p['requests']} requests, estimated ${p['est_usd']:.4f}{spent}")
    print(f"\n{'classifier':<22} {'set':<5} {'n':>4} {'precision':>9} {'coverage':>8}")
    for name, rep in reports.items():
        for s, d in rep["sets"].items():
            prec = "—" if d["precision"] is None else f"{d['precision']:.1%}"
            print(f"{name:<22} {s:<5} {d['n']:>4} {prec:>9} {d['coverage']:>8.1%}")
    ag = review.agreement(review.load_gold(reviewed=False), review.load_reviews())
    if ag["n"]:
        print()
        _print_agreement(ag)


def _print_agreement(ag: dict) -> None:
    if not ag.get("n"):
        print("no second labels yet")
        return
    kappa = "n/a" if ag["kappa"] is None else f"{ag['kappa']:.2f}"
    guard = "n/a" if ag["guard_raw"] is None else f"{ag['guard_raw']:.0%} of {ag['guard_n']}"
    print(f"labellers agree on {ag['agree']}/{ag['n']} ({ag['raw']:.0%}, kappa {kappa}); "
          f"where either says a guardable class: {guard}")
    print(f"disagreements {ag['disputed']}, adjudicated {ag['adjudicated']} "
          f"(first label kept {ag['first_label_kept']})")


def _run_eval_trust(args) -> None:
    from auditor import eval_seeded, trust_eval

    out = _output_dir_default()
    if args.seeded:
        r = eval_seeded.run(out, repos=[x for x in args.repos.split(",") if x] or None)
        # With --json, stdout must stay one JSON document: the summary goes to stderr and the
        # seeded result rides in the payload.
        print(f"seeded eval: {r['fix']['detected']}/{r['fix']['n']} bugs proven, "
              f"{r['control']['wrongly_accepted']}/{r['control']['n']} non-fixes wrongly accepted, "
              f"repos {', '.join(r['repos_with_scenarios']) or 'none'} ({r['seconds']}s)",
              file=sys.stderr if args.json else sys.stdout)
    guards = getattr(args, "guards", False)
    if guards:
        from auditor import guard_seeded

        gr = guard_seeded.run(out)
        gs = gr["summary"]
        print(f"guard seeded recall: {gs['caught']}/{gs['caught'] + gs['missed']} seeds caught, "
              f"{gs['invalid']} invalid, {gs['guards']} guard(s) ({gr['seconds']}s); "
              + "; ".join(f"{k} {v['right']}/{v['n']} right, {v['invalid']} invalid"
                          for k, v in gr["variants"].items()),
              file=sys.stderr if args.json else sys.stdout)
    rep = trust_eval.evaluate(out, record=not args.no_record)
    if args.json:
        if args.seeded:
            rep = {**rep, "seeded": r}
        if guards:
            rep = {**rep, "guard_seeded": gr}
        print(json.dumps(rep, indent=2, default=str))
        return
    mark = {"pass": "PASS", "fail": "FAIL", "insufficient": "  ..", "pending": "  --"}
    for g in rep["gates"]:
        val = "" if g["value"] is None else f"{g['value']:.0%}" if g["threshold"] <= 1 else f"{g['value']}"
        need = f"{g['op']} {g['threshold']:.0%}" if g["threshold"] <= 1 else f"{g['op']} {g['threshold']}"
        extra = f"n={g['n']}" + (f" (needs {g['min_n']})" if g["status"] == "insufficient" else "")
        tag = "info" if g.get("informational") else mark[g["status"]]
        iv = g.get("interval")
        bounds = f"[{iv[0]:.0%}-{iv[1]:.0%}]" if iv and g["threshold"] <= 1 else ""
        print(f"{tag:>4}  {g['id']:<28} {val:>6} {bounds:<11} {need:<7} {extra:<18} #{g['issue']} {g['note']}")
        if g.get("bound_note"):
            print(f"{'':>6}{'':<28} {g['bound_note']}")
    s, ex = rep["summary"], rep["exit"]
    print("\n[lo-hi]: exact bounds on the true rate, each one-sided at 95% (#271); gates still pass on the value")
    print(f"\n{s['pass']} pass · {s['fail']} fail · {s['insufficient']} need data · {s['pending']} not built"
          + (f" · {s['informational']} informational (not in the exit criteria)" if s.get("informational") else ""))
    print(f"exit: gates green two weeks running: {ex['gates_two_weeks']['met']} · "
          f"metrics not worse over 4 weeks: {ex['metrics_four_weeks']['met']} "
          f"({ex['metrics_four_weeks'].get('note') or ex['metrics_four_weeks'].get('worse')}) · epic done: {ex['met']}")


def _run_test_env(args) -> None:
    from auditor import test_env_readiness as ter

    out = _output_dir_default()
    kw = {"timeout_s": args.timeout} if args.timeout else {}
    rep = ter.load_report(out) if args.cached else ter.run(out, repos=args.repo or None, workers=args.workers, **kw)
    if rep is None:
        raise SystemExit("No test-env report yet; run `ai-audit test-env` first.")
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
        return
    print(f"python {rep.get('python')} · node {rep.get('node') or '—'} · {rep.get('generated_at', '')[:16]}")
    for name, r in rep["repos"].items():
        if r.get("error"):
            print(f"{name:22} ERROR  {r['error'][:120]}")
        for p in r.get("projects") or []:
            detail = (", ".join(p.get("missing") or []) or ((p.get("error") or "").strip().splitlines() or [""])[-1]
                      or (f"{p['tests']} tests" if "tests" in p else ", ".join(p.get("checks") or [])))
            print(f"{name:22} {p['kind']:6} {p['project']:28} {p['status']:14} {detail[:110]}")
    print(f"\n{rep['summary']['by_status']}")


def _run_agent_box(args) -> None:
    from auditor import agent_box

    cfg = agent_box.load_config()
    if args.action == "probe":
        from auditor import agent_box_probe

        report = agent_box_probe.run_probe(cfg)
        agent_box_probe.write(report, _output_dir_default())
        print(json.dumps(report, indent=1) if args.json else agent_box_probe.render(report))
        sys.exit(0 if report["status"] == "pass" else 1)
    got: dict = {"enabled": agent_box.wanted(cfg)}
    try:
        hosts = agent_box.egress_hosts(cfg)
        agent_box.ensure_infra(cfg, hosts)
        got["egress"] = hosts
        if args.action == "check":
            got["smoke"] = agent_box.smoke(cfg, hosts)
            settings = agent_box.app_settings()
            if args.repo:
                from auditor.merge_trust import github_slug

                slug = github_slug(args.repo) or args.repo
                got["identity"] = " ".join(agent_box.bot_identity(slug, settings))
                agent_box.push_token(slug, settings)
                got["token"] = f"minted for {slug}"
            else:
                from auditor import merge_app

                try:
                    got["identity"] = merge_app.tokens_for(settings).identity()
                except merge_app.MintError as exc:
                    raise agent_box.BoxRefused(f"couldn't read the agent App's identity: {exc}") from None
    except agent_box.BoxRefused as exc:
        got["refused"] = str(exc)
    ok = "refused" not in got and (args.action == "setup" or got.get("smoke", {}).get("ok"))
    got["ok"] = bool(ok)
    print(json.dumps(got, indent=1) if args.json else "\n".join(f"{k}: {v}" for k, v in got.items()))
    if not ok:
        sys.exit(1)


def _run_agent_user(args) -> None:
    from auditor import agent_user

    try:
        results = agent_user.check(args.owner, args.repo)
    except agent_user.NotTheAgentUser as exc:
        sys.exit(str(exc))
    except KeyError:
        sys.exit(f"no user {args.owner!r} on this host")
    print(json.dumps([asdict(r) for r in results], indent=1) if args.json else agent_user.render(results))
    sys.exit(0 if all(r.ok for r in results) else 1)


@contextlib.contextmanager
def stop_on_interrupt():
    """Within it, a first SIGINT only asks for a stop: yields whether one came. A second one interrupts as usual.

    Only the main thread can set a signal handler: elsewhere no handler is installed and the flag stays unset.
    A handler that Python did not install reads back as None, so it is restored as the default one.
    """
    import signal
    import threading

    asked = threading.Event()
    if threading.current_thread() is not threading.main_thread():
        yield asked.is_set
        return

    def ask(_sig, _frame) -> None:
        if asked.is_set():
            raise KeyboardInterrupt
        asked.set()

    before = signal.signal(signal.SIGINT, ask)
    try:
        yield asked.is_set
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL if before is None else before)


def _assignment(value: str) -> tuple[str, str]:
    """``--assign``'s ``<model>=<pack id>``, as (pack id, model)."""
    model, sep, pack = value.rpartition("=")
    if not (sep and model.strip() and pack.strip()):
        raise argparse.ArgumentTypeError(f"{value!r} isn't <model>=<pack id>")
    return pack.strip(), model.strip()


def _assigned(args, budgets: dict[str, float | None]) -> dict[str, str]:
    """``pack-loop --assign``'s packs, each with its model, or an exit that says what is wrong: a run that starts
    works every pair it was given, so nothing that could be told beforehand is left to be passed over in it."""
    from auditor import limits, local_models
    from auditor.providers import LOCAL, is_free_variant, provider_of

    given = getattr(args, "assign", None) or []
    if not given:
        return {}
    if clash := [f for f, on in (("--model", args.model), ("--ids", args.ids), ("--nightly", args.nightly),
                                 ("--ci-only", args.ci_only), ("--claude-only", args.claude_only)) if on]:
        raise SystemExit(f"pack-loop: --assign goes with neither {' nor '.join(clash)}")
    assign = dict(given)
    if len(assign) < len(given):
        twice = sorted(p for p in assign if sum(p == q for q, _ in given) > 1)
        raise SystemExit(f"pack-loop: --assign names a pack twice: {', '.join(twice)} (one session a pack)")
    for model in dict.fromkeys(assign.values()):
        if is_free_variant(model):
            raise SystemExit(f"pack-loop: {model} is a :free variant whose host may keep prompts "
                             "(only model-taste runs :free variants, on public repos)")
        provider = provider_of(model)
        if provider == LOCAL:
            if why := local_models.unavailable():
                raise SystemExit(f"pack-loop: {model}: {why}")
        elif provider != "anthropic" and not budgets.get(provider):
            raise SystemExit(f"pack-loop: {model}: no night budget for {provider or 'its provider'} "
                             f"(spend.pack_loop_night_usd in {limits.spend_file()})")
    return assign


def _refuse_plain_http_base(command: str, base: str) -> None:
    """Exit before *command* starts anything when an agent's token would cross the network in the clear on its way to
    *base*: its sessions send theirs with their own tools, where no client of ours can refuse."""
    from auditor import http_credential

    if base and "://" not in base:
        base = f"http://{base}"  # curl reads a bare host:port as plain http, so judge it as that
    try:
        http_credential.check(base, what="an agent's token")
    except http_credential.CredentialRefused as exc:
        raise SystemExit(f"{command}: AI_AUDIT_PUBLIC_BASE_URL: {exc}") from None


def _run_pack_loop(args, out: str) -> None:
    """The run and, for the nightly one, its record as a run of the ``pack-loop`` standing agent (config/agents.yaml),
    which the watchdog misses when a night leaves none. Its spend is in the note, not counted against the job's cap:
    the loop isn't held to that job's cap, term or failure stop."""
    if getattr(args, "claim_night", False):
        _claim_night(out)
        return
    if not args.nightly or args.dry_run:
        _work_packs(args, out)
        return
    from auditor import standing_agents

    try:
        note = _work_packs(args, out)
    except BaseException as exc:  # a SystemExit too: a night refused at its checks worked no pack
        standing_agents.record_quietly("pack-loop", out, failed=type(exc).__name__)
        raise
    standing_agents.record_quietly("pack-loop", out, note=note)


def _work_packs(args, out: str) -> str:
    """One run of the pack loop; what it did, in one line that holds no error text (it is the run's public note)."""
    from dataclasses import asdict

    from auditor import pack_loop, pr_cap
    from conductor.publish import public_base_url

    if getattr(args, "box", None) is not None:
        os.environ["AI_AUDIT_AGENT_BOX"] = "1" if args.box else "0"
    if args.nightly:
        from auditor import comparison_sample, limits

        # `ai-audit compare run` (a comparison's fixed sample) shares tonight's budgets: take off what it spent
        night = comparison_sample.night_budgets(out, anthropic=args.budget_usd)
        if night.get("anthropic") is None:
            why = f"skipped: spend.pack_loop_night_usd.anthropic is null (set it in {limits.spend_file()})"
            print(f"pack-loop: {why}")
            return why
        if (ran := comparison_sample.spent_tonight(out)):
            print(f"pack-loop: tonight's compare runs spent {ran}: night budgets left {night}", file=sys.stderr)
        args.budget_usd = night["anthropic"]
        args.per_pack_usd = args.per_pack_usd or limits.number("spend.pack_loop_session_usd")
        per_severity = limits.night_packs_per_severity()
        hand_over_room = limits.hand_over_packs_per_severity()
        below_high = limits.usd("spend.pack_loop_below_high_night_usd") or 0.0
        provider_budgets = dict(night)  # anthropic: run takes budget_usd for it
    else:
        per_severity = None
        hand_over_room = 0
        below_high = 0.0
        provider_budgets = None
    if getattr(args, "claude_only", False):
        provider_budgets = {}  # the outside providers' picks wait for the night (pack_loop.run: no budget, no session)
    args.per_pack_usd = 5.0 if args.per_pack_usd is None else args.per_pack_usd
    if args.model and pack_loop.is_free_variant(args.model):
        raise SystemExit(f"pack-loop: {args.model} is a :free variant whose host may keep prompts "
                         "(only model-taste runs :free variants, on public repos)")
    from auditor import limits as _limits
    from auditor import local_models, providers

    if args.model and providers.provider_of(args.model) == providers.LOCAL and (why := local_models.unavailable()):
        raise SystemExit(f"pack-loop: {args.model}: {why}")
    assign = _assigned(args, _limits.pack_loop_night_usd())
    if not args.nightly and args.limit is None:
        args.limit = len(assign) or 3
    args.budget_usd = args.budget_usd or 0.0
    needs_usd = not args.nightly and providers.provider_of(args.model or "") != providers.LOCAL and (not assign or any(pack_loop.provider_of(m) == pack_loop.ANTHROPIC
                                                        for m in assign.values()))
    if not args.dry_run and args.budget_usd <= 0 and needs_usd:  # nightly: 0 left tonight runs no Claude session
        raise SystemExit("pack-loop: --budget-usd is required (run --dry-run first to see the picks)")
    deadline = None
    if args.until:
        from datetime import datetime

        from auditor.night_start import next_clock

        # 06:00 asked for in the evening is tomorrow morning, not earlier today
        deadline = next_clock(args.until, datetime.now())
    base = public_base_url()
    if not base and not args.dry_run:
        raise SystemExit("pack-loop: AI_AUDIT_PUBLIC_BASE_URL is unset; the sessions need the audit API")
    if not args.dry_run:
        _refuse_plain_http_base("pack-loop", base)
    from auditor.agent_tokens import job_token

    api = pack_loop.Api(base, job_token())  # the loop's own calls: the host jobs' token (#310), never a session's
    if not args.dry_run and (why := api.refused()):  # --ci-only too: its sessions send their agent token there
        raise SystemExit(f"pack-loop: AI_AUDIT_PUBLIC_BASE_URL: {why}")
    binary = args.claude or pack_loop.default_binary()
    if not args.dry_run:
        try:
            print(f"Claude Code: {pack_loop.preflight(binary)}")
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
    if args.nightly and not args.dry_run:
        from auditor import night_start

        night_start.mark_worked(out)  # past its checks: tonight's start holds the night (auditor/night_start.py)
    # the nightly loop has sessions running beside it: an interrupt lets them finish and ends the run as a success, so
    # the unit isn't reported as failed. --assign's run in threads too, where Ctrl-C can't reach them. One at a time by
    # hand, Ctrl-C reaches the session too, and stops both as before
    with stop_on_interrupt() if (args.nightly or assign) and not args.dry_run else contextlib.nullcontext() as stopping:
        rep = pack_loop.run(out, api=api, binary=binary, limit=args.limit, per_severity=per_severity,
                            hand_over_room=hand_over_room, below_high_usd=below_high,
                            below_high_session_usd=_limits.number("spend.pack_loop_below_high_session_usd"),
                            # --budget-usd is Claude's; these, the others' (tonight's compare runs taken off)
                            provider_budgets=provider_budgets if provider_budgets is not None else _limits.pack_loop_night_usd(),
                            budget_usd=args.budget_usd, per_pack_usd=args.per_pack_usd, deadline=deadline,
                            stale_days=args.stale_days, severities=args.severity or None, repos=args.repo or None,
                            ids=[i.strip() for i in args.ids.split(",") if i.strip()] or None, dry_run=args.dry_run,
                            ci_only=args.ci_only, model=args.model or None,
                            assign=assign or None,
                            parallel=_limits.count("pack_loop.night_sessions") if args.nightly or assign else 1,
                            per_provider=(_limits.count("pack_loop.night_sessions_per_provider") if args.nightly else
                                          _limits.count("pack_loop.night_sessions") if assign else 1),
                            stopping=stopping, pr_cap=functools.partial(pr_cap.for_loop, out))
    print(json.dumps({**asdict(rep), "spent": rep.spent}, indent=1, default=str) if args.json else pack_loop.render(rep, assign=assign))
    if not args.dry_run and (rep.outcomes or rep.ci):  # the API serves these files: show tonight's sessions
        from auditor.usage_store import refresh_quietly

        print(f"action record: {refresh_quietly(out)}", file=sys.stderr)
        from auditor.comparison_report import refresh_quietly as refresh_comparisons

        print(f"comparisons: {refresh_comparisons(out)}", file=sys.stderr)
    return f"{len(rep.outcomes)} pack session(s), ${rep.spent:.2f} with the CI passes"


def _positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _top_k(value: str) -> int:
    n = _positive_int(value)
    if n > 20:  # the most rag_client.search asks for
        raise argparse.ArgumentTypeError("must be at most 20")
    return n


def _run_pr_scanner(args, out: str) -> None:
    import logging
    import time
    from dataclasses import asdict

    from auditor import limits, pack_loop, pr_scanner
    from conductor.publish import public_base_url

    day = limits.usd("spend.pr_scanner_day_usd")
    if day is None:
        print(f"pr-scanner: skipped: spend.pr_scanner_day_usd is null (set it in {limits.spend_file()})")
        return
    if not args.dry_run and not public_base_url():
        raise SystemExit("pr-scanner: AI_AUDIT_PUBLIC_BASE_URL is unset; the sessions need the audit API")
    if not args.dry_run:
        _refuse_plain_http_base("pr-scanner", public_base_url())
    reps, failed, began = [], [], time.monotonic()
    for name in ([args.bot] if args.bot else pr_scanner.SESSION_BOTS):
        if time.monotonic() - began > pr_scanner.START_WITHIN_S:
            print(f"pr-scanner: {name} waits for the next pass: this one has run too long to start it", file=sys.stderr)
            continue
        try:
            reps.append(pr_scanner.scan(
                out, pr_scanner.bot(name), binary=args.claude or pack_loop.default_binary(), day_usd=day,
                per_session_usd=limits.number("spend.pack_loop_session_usd"), dry_run=args.dry_run))
        except Exception as exc:  # one bot's failure must not stop the others; the exit code says it
            if args.bot:
                raise
            logging.getLogger(__name__).exception("pr-scanner: %s failed", name)
            failed.append(f"{name}: {type(exc).__name__}: {exc}"[:300])
    print(json.dumps([{**asdict(r), "spent": r.spent} for r in reps], indent=1, default=str) if args.json
          else "\n".join(pr_scanner.render(r) for r in reps))
    if failed:
        raise SystemExit("pr-scanner: " + "; ".join(failed))


def _run_merge_bot(args, out: str) -> None:
    from auditor import merge_bot, pr_scanner
    from conductor.publish import public_base_url

    if not (base := public_base_url()):
        raise SystemExit("merge-bot: AI_AUDIT_PUBLIC_BASE_URL is unset; it asks the audit API")
    try:
        ask = merge_bot.api(base)
    except ValueError as exc:
        raise SystemExit(f"merge-bot: AI_AUDIT_PUBLIC_BASE_URL: {exc}") from exc
    rep = merge_bot.run(out, pr_scanner.bot(merge_bot.NAME), ask=ask, dry_run=args.dry_run)
    print(merge_bot.render(rep, dry_run=args.dry_run))


def _run_landing_queue(args) -> None:
    from auditor import landing_queue
    from conductor.publish import public_base_url

    if not (base := public_base_url()):
        raise SystemExit("landing-queue: AI_AUDIT_PUBLIC_BASE_URL is unset; it asks the audit API")
    got = landing_queue.ask_server(base, status=args.status)
    print(json.dumps(got, indent=2))
    if failed := [f"{r}: {a['failed']}" for r, a in got["repos"].items() if a.get("failed")]:
        raise SystemExit(f"landing-queue: the pass failed for {'; '.join(failed)} (the API's log says more)")


def _run_issues_audit(args, out: str) -> None:
    from auditor import issues_audit, pr_scanner
    from auditor.repo_paths import mirror_paths

    github, mirror = issues_audit.github(), mirror_paths().get(issues_audit.REPO)
    if github is None or mirror is None:
        raise SystemExit(f"issues-audit: {issues_audit.REPO} has no GitHub mirror in the mirrors config, or no GitHub token")
    rep = issues_audit.run(out, pr_scanner.bot(issues_audit.NAME), issues_audit.settings(), slug=github[0],
                           call=github[1], dev=issues_audit.Dev(mirror), dry_run=args.dry_run, list_only=args.list_only)
    print(issues_audit.render(rep, dry_run=args.dry_run))
    if rep.failed:
        raise SystemExit(f"issues-audit: {rep.failed}")


def _claim_night(out: str) -> None:
    """ExecCondition: 0 runs the unit, 1-254 skips it (not a failure), 255 fails it. An error here fails the unit
    rather than skipping it, so a broken check shows on /ui/timers and in the watchdog instead of a quiet night."""
    try:
        from auditor import night_start

        first, row = night_start.claim(out)
    except Exception as exc:  # noqa: BLE001 — reported, and the unit fails (255) rather than skipping
        print(f"pack-loop --claim-night: can't tell whether the loop started tonight: {exc}", file=sys.stderr)
        sys.exit(255)
    if first:
        print(f"pack-loop: the night's first start ({row['at']})")
        return
    print(f"pack-loop: skipped: the nightly loop already started tonight at {row['at']} "
          f"(one run a night: auditor/night_start.py)")
    sys.exit(1)


def _run_watchdog(args, out: str) -> None:
    from dataclasses import asdict

    from auditor import watchdog

    only = [c.strip() for c in args.only.split(",") if c.strip()] or list(watchdog.CHECKS)
    unknown = sorted(set(only) - set(watchdog.CHECKS))
    if unknown:
        raise SystemExit(f"unknown check(s): {', '.join(unknown)} (have: {', '.join(watchdog.CHECKS)})")
    container = "" if args.no_container else watchdog.container_name()
    if not args.no_alert:
        import logging

        from auditor import timers

        # First, so the forecast check reads this hour's next runs. The hourly timer also keeps /ui/timers fresh;
        # a failure here must not hide the checks.
        try:
            timers.write(out)
        except Exception:
            logging.getLogger(__name__).warning("watchdog: timers snapshot not written", exc_info=True)
    checks = watchdog.run_checks(only, container=container)
    if not args.no_alert:
        watchdog.write_report(checks, out, partial=set(only) != set(watchdog.CHECKS))
        watchdog.alert(checks, out)
    print(json.dumps({"checks": [asdict(c) for c in checks]}, indent=1) if args.json else watchdog.render(checks))
    if any(c.status == "fail" for c in checks):
        raise SystemExit(1)


def _run_memory_audit(args) -> None:
    from auditor import memory_audit, profile
    try:
        print(memory_audit.render(memory_audit.audit(args.dir or memory_audit.default_dir(), profile.REPO_ROOT)))
    except ValueError as exc:
        raise SystemExit(f"memory-audit: {exc}") from exc


def _run_triage_prescan(args, out: str) -> None:
    from auditor import triage_prescan

    if args.still_open is not None:
        kept = triage_prescan.still_open(out, args.still_open)
        print(f"kept {len(kept)} of {len(set(args.still_open))} as still open")
        if missing := sorted(set(args.still_open) - set(kept)):
            raise SystemExit(f"triage-prescan: no pack, or no mirror to read: {', '.join(missing)}")
        return
    looks = triage_prescan.scan(out, repo=args.repo)
    print(json.dumps(triage_prescan.as_json(looks), indent=1) if args.json else triage_prescan.render(looks))


def _run_standing_agent(args, out: str) -> None:
    from auditor import standing_agents

    try:
        if args.action == "list":
            rows = standing_agents.overview(out)
            print(json.dumps(rows, indent=1) if args.json else "\n".join(
                f"{r['status']:8} {r['id']:28} until {r['until']}  last {r['last_run'][:16] or '—':16} {r['why']}"
                for r in rows) or "no standing agents")
            return
        if not args.id:
            raise SystemExit(f"standing-agent {args.action}: name the job")
        if args.action == "prompt":
            agent = standing_agents.get(args.id)
            print(standing_agents.prompt(agent, standing_agents.state(agent, out)))
            return
        if not args.outcome:
            raise SystemExit("standing-agent record: --outcome is required")
        st = standing_agents.record(args.id, out, outcome=args.outcome, note=args.note, cost_usd=args.cost_usd)
        print(f"recorded {args.outcome} for {args.id}; now {st.status}" + (f": {st.why}" if st.why else ""))
    except (KeyError, ValueError) as exc:
        raise SystemExit(f"standing-agent: {exc.args[0]}") from exc


def _run_stranded(args, out: str) -> None:
    from dataclasses import asdict

    from auditor import stranded

    repos = ([(Path(p).expanduser().resolve().name, Path(p).expanduser().resolve()) for p in args.path]
             or stranded.suite_checkouts())
    rep = stranded.sweep(repos, prune=args.prune)
    path = stranded.write_report(rep, out)
    print(json.dumps(asdict(rep), indent=1) if args.json else stranded.render(rep))
    if not args.json:
        print(f"Report: {path}")


def _print_doc_refs(args) -> None:
    from auditor import doc_refs

    try:
        got = doc_refs.run(repos=args.repo or None)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if args.json:
        print(json.dumps(got, indent=2, default=str))
        return
    for name, r in got.items():
        if r.get("error"):
            print(f"{name:22} unknown: {r['error']}")
            continue
        print(f"{name:22} {len(r['dead'])} dead of {r['judged']} references in {len(r['docs'])} doc(s)")
        for d in r["dead"]:
            print(f"    {d['doc']}:{d['line']}  {d['kind']:7} {d['text']}")
        for u in r["unread"]:
            print(f"    unread: {u[:160]}")


def _run_readiness(args) -> None:
    from auditor import repo_readiness as rr

    if args.doc_refs:
        _print_doc_refs(args)
        return
    if args.dry_run and not args.packs:  # before the scan, which writes its report
        raise SystemExit("--dry-run goes with --packs.")
    out = _output_dir_default()
    try:
        rep = rr.load_report(out) if args.cached else rr.run(out, repos=args.repo or None)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if rep is None:
        raise SystemExit("No readiness report yet; run `ai-audit readiness` first.")
    packs = None
    if args.packs:
        from auditor.readiness_packs import sync_packs

        packs = sync_packs(out, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(rep if packs is None else {**rep, "packs": packs}, indent=2, default=str))
        return

    def rate(v: float | None, n: int) -> str:
        return f"{'-' if v is None else f'{v:.0%}'} of {n}"

    for name, r in rep["repos"].items():
        if args.repo and name not in args.repo:
            continue
        lv = f"{r['level']} {r['name']}" if r["level"] is not None else f"unknown (at least {r.get('at_least') or 0})"
        o = r.get("outcomes") or {}
        print(f"{name:22} {lv:24} waived {rate(o.get('waived_rate'), o.get('waived_n', 0)):12} "
              f"unverified {rate(o.get('unverified_rate'), o.get('unverified_n', 0))}")
        if r.get("reason"):
            print(f"    why unknown: {r['reason'][:160]}")
        for c in r.get("next_level") or []:
            print(f"    next level needs {c['id']}: {c['status']} - {c['detail'][:110]}")
    print(f"\nlevel vs. outcomes (rates under {rep['comparison']['min_sample']} judged packs are too few to read):")
    for g in rep["comparison"]["by_level"]:
        print(f"  {g['level']:>7} {g['name']:10} {len(g['repos']):3} repos  waived {rate(g['waived_rate'], g['waived_n']):12} "
              f"unverified {rate(g['unverified_rate'], g['unverified_n'])}")
    print("No gate or autonomy decision reads it (#164); its failed checks open readiness packs nightly (#545).")
    if packs is not None:
        print(f"readiness packs{' (dry run)' if args.dry_run else ''}: "
              + json.dumps({k: v for k, v in packs.items() if k != "would_open"}, default=str))
        for pid in packs.get("would_open") or []:
            print(f"    would open {pid}")


def _run_verification_targets(args) -> None:
    from auditor import verification_targets as vt
    from auditor.repo_paths import MirrorsUnreadable

    if getattr(args, "dry_run", False) and not getattr(args, "packs", False):
        raise SystemExit("--dry-run goes with --packs.")
    out = _output_dir_default()
    if args.top < 1:
        raise SystemExit("--top must be at least 1.")
    try:
        rep = vt.load_report(out) if args.cached else vt.run(out, repos=args.repo or None, top=args.top)
    except MirrorsUnreadable as exc:
        raise SystemExit(f"verification-targets: {exc}; the last report is kept") from exc
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if rep is None:
        raise SystemExit("No verification-targets report yet; run `ai-audit verification-targets` first.")
    pack_sync = None
    if getattr(args, "packs", False):
        from auditor import verification_packs as vp

        pack_sync = vp.sync_packs(out, rep, repos=args.repo or None, dry_run=bool(getattr(args, "dry_run", False)))
    if args.json:
        repos = rep.get("repos") or {}
        payload = {**rep, "repos": {n: r for n, r in repos.items() if not args.repo or n in args.repo}}
        if pack_sync is not None:
            payload["packs"] = pack_sync
        print(json.dumps(payload, indent=2, default=str))
        return
    print(vt.render(rep, args.repo))
    if pack_sync is not None:
        tag = " [dry-run]" if pack_sync["dry_run"] else ""
        print(
            f"verification packs{tag}: {len(pack_sync['opened'])} opened · {len(pack_sync['updated'])} updated · "
            f"{len(pack_sync['reopened'])} reopened · {len(pack_sync['obsoleted'])} obsoleted · "
            f"{len(pack_sync['kept_closed'])} kept closed"
        )


def _run_prose_rules(args) -> None:
    from auditor import prose_rules as pr

    out = _output_dir_default()
    if args.cached and (args.llm or args.dry_run):
        raise SystemExit("--cached shows the last report; it can't be combined with --llm or --dry-run.")
    try:
        rep = pr.load_report(out) if args.cached else pr.run(
            out, repos=args.repo or None, llm=args.llm, dry_run=args.dry_run, model=args.model or pr.DEFAULT_MODEL)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if rep is None:
        raise SystemExit("No prose-rules report yet; run `ai-audit prose-rules` first.")
    price = (rep.get("model_pass") or {}).get("price") or {}
    if args.dry_run:
        print(f"model pass: {price.get('requests', 0)} requests, {price.get('rules', 0)} rules with no check, "
              f"~{price.get('input_tokens', 0):,} input + ~{price.get('output_tokens', 0):,} output tokens "
              f"({price.get('estimate', '')})")
        for model, usd in (price.get("usd") or {}).items():
            print(f"  {model:20} ${usd['standard']:.4f} standard   ${usd['batch']:.4f} batch")
        print("Dry run: no model was called and nothing was written.")
        return
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
        return
    cols = pr.STATUSES
    print(f"{'repo':22} " + " ".join(f"{c[:9]:>9}" for c in cols))
    for name, r in rep["repos"].items():
        if args.repo and name not in args.repo:
            continue
        if r.get("status") == pr.UNKNOWN:
            print(f"{name:22} unknown: {r.get('reason', '')[:120]}")
            continue
        counts = r.get("counts") or {}
        print(f"{name:22} " + " ".join(f"{counts.get(c, 0):>9}" for c in cols)
              + (f"   ({r['reason']})" if r.get("reason") else ""))
    by = rep["summary"]["by_status"]
    print(f"\n{rep['summary']['rules']} rules: " + ", ".join(f"{by[c]} {c}" for c in cols if by.get(c))
          + f"; {rep['summary'].get(pr.STALE, 0)} cite a check that isn't on dev")
    mp = rep.get("model_pass") or {}
    if mp.get("ran"):
        print(f"model pass ({mp.get('model')}): {mp.get('requests', 0)} calls, {mp.get('cached', 0)} cached, "
              f"{mp.get('accepted', 0)} rules matched, {mp.get('partial', 0)} only partly (not counted), "
              f"${mp.get('cost_usd', 0):.4f}"
              + (f"; errors: {mp['errors'][:2]}" if mp.get("errors") else ""))
    elif price.get("rules"):
        print(f"{price['rules']} rules have no check; `--llm` asks a model about them "
              f"(`--dry-run` prices it: ~${(price.get('usd') or {}).get(pr.DEFAULT_MODEL, {}).get('standard', 0):.4f} "
              f"on {pr.DEFAULT_MODEL}).")
    print(f"Report-only, at {out}/{pr.REPORT_NAME}: no gate, autonomy or pack reads it (#59).")


def _run_guard_check(args) -> None:
    from auditor import guard_hook

    if args.summary:
        m = guard_hook.write_time_metric(guard_hook.output_dir())
        rate = f"{m['rate']:.0%}" if m["rate"] is not None else "n/a"
        print(f"write-time guard hits, last {m['window_days']} days: {m['handled']}/{m['n']} handled by the next check ({rate})")
        for rule, c in sorted(m["by_rule"].items()):
            print(f"  {rule:32} {c['handled']}/{c['shown']}")
        return
    if args.file:
        hits, row = guard_hook.check(args.file, os.getcwd(), record=False)
        print(guard_hook.render(hits, row.get("file", args.file)) if hits else
              f"no guard-rule hits on changed lines ({row.get('status', 'not checked: not a .py file')})")
        raise SystemExit(2 if hits else 0)
    raise SystemExit(guard_hook.main())


def _run_structure(args) -> None:
    from auditor import structure

    out = _output_dir_default()
    try:
        rep = structure.load_report(out) if args.cached else structure.run(out, repos=args.repo or None)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if rep is None:
        raise SystemExit("No structure report yet; run `ai-audit structure` first.")
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
        return
    for name, r in rep["repos"].items():
        if args.repo and name not in args.repo:
            continue
        if r.get("error"):
            print(f"{name:22} NOT READ  {r['error'][:120]}")
            continue
        blind = f" · {len(r['unparsed'])} file(s) not read: {', '.join(r['unparsed'][:3])}" if r["unparsed"] else ""
        print(f"{name:22} {r['modules']:4} modules · {len(r['cycles'])} cycle(s) · "
              f"{len(r['private_imports'])} private import(s){blind}")
        for c in r["cycles"]:
            print(f"    cycle of {c['size']}, {c['lazy_edges']}/{len(c['edges'])} edges lazy: {', '.join(c['members'][:6])}"
                  + (f" +{c['size'] - 6} more" if c["size"] > 6 else ""))
            # a report written before #154's cut sets has no "cuts"
            for n, cut in enumerate(c.get("cuts") or []):
                few = f"{len(c['cuts'])} edge(s)" + ("" if c.get("cuts_smallest") else ", maybe not the fewest")
                lead = f"hint, not a fix: {few} clear it:" if n == 0 else "and"
                print(f"      {lead} {cut['from']} -> {cut['to']} ({', '.join(cut['names'][:4])})")
    print(f"\n{rep['summary']}")


def _run_trust(*, as_json: bool, cached: bool, history: bool, github: bool) -> None:
    from auditor.trust_metrics import load_history, load_report, refresh

    if history:
        rows = load_history(_output_dir_default())
        if as_json:
            print(json.dumps(rows, indent=2))
            return
        if not rows:
            raise SystemExit("No trust history yet; run `ai-audit trust` first.")
        print(f"{'measured':16} {'lint-only':>9} {'reopen':>7} {'regress':>8} {'dispute':>8} {'persist':>8} {'revert':>7} {'open':>6}")
        for r in rows:
            print(f"{str(r.get('at'))[:16]:16} {_pct(r.get('false_resolve_rate')):>9} {_pct(r.get('reopen_rate')):>7} "
                  f"{_pct(r.get('recurrence_rate')):>8} {_pct(r.get('dispute_rate')):>8} "
                  f"{_pct(r.get('scan_persistence')):>8} {_pct(r.get('revert_rate')):>7} {r.get('open_finding_packs') or 0:>6}")
        return
    report = load_report(_output_dir_default()) if cached else refresh(_output_dir_default(), refresh_github=github)
    if report is None:
        raise SystemExit("No cached trust metrics; run `ai-audit trust` first.")
    if as_json:
        print(json.dumps(report, indent=2, default=str))
        return
    fr, ro, rc, sp = report["false_resolve"], report["reopen"], report["recurrence"], report["scan_persistence"]
    prs = report.get("agent_prs") or {}
    print(f"false-resolve   {_pct(fr['rate'])}  {fr['lint_only']} of {fr['validator']} validator resolutions ran no tests "
          f"({fr['manual']} manual)")
    for kind, c in (fr.get("tests_from") or {}).items():
        print(f"  {kind:<14}tests " + ", ".join(f"{k.replace('_', ' ')} {n}" for k, n in sorted(c.items())))
    print(f"reopen          {_pct(ro['rate'])}  {ro['reopened']} of {ro['ever_resolved']} resolved packs reopened")
    print(f"recurrence      {_pct(rc['rate'])}  {rc['regressed']} regressed, {rc['disputed']} disputed, of "
          f"{rc['observed']} observed ({rc['pending']} pending a rescan)")
    print(f"persistence     {_pct(sp['rate'])}  {sp['refound']} of {sp['findings']} findings re-reported by the next scan")
    if prs:
        print(f"agent PR revert {_pct(prs.get('rate'))}  {prs['reverted']} reverted, {prs['fixed_forward']} fixed forward, "
              f"of {prs['observed']} observed, at any time since merge ({prs['mature']} mature: "
              f"merged {prs.get('mature_days', prs.get('window_days'))}+ days ago)")
    else:
        print("agent PR revert   n/a  no PR list cached; run with --github")
    print(f"open finding packs {report['headline'].get('open_finding_packs')}")


def _output_dir_default() -> str:
    return os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"


def _run_replay(args: argparse.Namespace) -> None:
    from datetime import UTC, datetime, timedelta

    from auditor import history_replay as hr

    out = _output_dir_default()
    since = None
    if args.since:
        try:
            since = datetime.fromisoformat(args.since)
        except ValueError as exc:
            raise SystemExit(f"--since: not an ISO date: {args.since!r}") from exc
        since = since if since.tzinfo else since.replace(tzinfo=UTC)
    elif args.days:
        since = datetime.now(UTC) - timedelta(days=args.days)
    rep = hr.load_report(out) if args.cached else hr.run(out, since=since, landings=not args.no_landings)
    if rep is None:
        raise SystemExit("No replay report yet; run `ai-audit replay` first.")
    if args.json:
        print(json.dumps(rep, indent=2, default=str))
        return

    def pct(v: float | None) -> str:
        return "-" if v is None else f"{v:.1%}"

    i, rc, fs = rep["identity"], rep["recurrence"], rep["fixes_stuck"]
    print(f"{rep['runs']} runs, {rep['findings']} findings ({(rep.get('window') or ['?'])[0][:10]} on), "
          f"{rep['seeded_packs']} packs seeded from outside them, {rep.get('seconds')}s")
    if rep.get("runs_without_packs"):
        print(f"  left out (no packs of theirs in the real dir): {', '.join(rep['runs_without_packs'])}")
    print(f"identity: {i['same_id']} of {i['real']} real packs reproduced by id ({pct(i['rate'])}), "
          f"by id or match key {pct(i['rate_id_or_key'])}")
    print(f"  real only {i['real_only']}: {i['real_only_by_reason']}")
    print(f"  replay only {i['replay_only']}: {i['replay_only_by_reason']}")
    print(f"recurrence: {rc['packs_compared']} packs compared, agreement {pct(rc['agreement'])}; links real "
          f"{rc['linked_real']}, replay {rc['linked_replay']}, same {rc['same_link']}; GC reopens (not replayed) "
          f"{rc['gc_reopens_real']}")
    print(f"fixes that stuck (resolved {fs.get('window', ['?'])[0][:10]} on; landings "
          f"{'checked' if fs.get('landings_checked') else 'not checked'}):")
    for kind, c in [*fs["by_evidence"].items(), ("total", fs["total"])]:
        print(f"  {kind:10} stuck {c['stuck']:5} of {c['observed']:5} observed ({pct(c['stuck_rate'])}); "
              f"re-reported {c['rereported']}, pending {c['pending']}, blind only {c['blind_only']}, "
              f"unlanded {c['unlanded']}, blind later scans skipped {c.get('blind_scans_skipped', 0)}")
    for what, why in rep["not_replayed"].items():
        print(f"{what}: {why}")


def _run_release_stuck(args: argparse.Namespace) -> None:
    from auditor import release_stuck
    from auditor.config import load_ecosystem_config
    from conductor.publish import public_base_url

    rep = release_stuck.run(load_ecosystem_config().output_dir, dry_run=args.dry_run, public_base_url=public_base_url())
    if args.json or "skipped" in rep:
        print(json.dumps(rep, indent=2))
        return
    for c in rep["released"]:
        print(f"{c['pack_id']}  {c['repo']}  to {c['to']}  {c['status']} by {c['holder'] or 'unknown'} since {c['since'][:16]}"
              + (f"  feedback: {c['feedback']}" if c["feedback"] else "") + (f"  PR {c['pr_was']}" if c["pr_was"] else "") + (f"  fixed by {c['fix']}" if c["fix"] else ""))
    for k in rep["kept"]:
        print(f"kept {k['pack_id']}  {k['repo']}: {k['why']}")
    print(release_stuck.summary(rep))


def _run_awaiting_evidence(args: argparse.Namespace) -> None:
    from auditor import awaiting_evidence, pr_labeller

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    rep = awaiting_evidence.run(out, limit=args.limit, timeout_s=args.timeout, dry_run=args.dry_run,
                                held=pr_labeller.held_for)
    if args.json:
        print(json.dumps(rep, indent=2))
    elif rep.get("skipped"):
        print(f"awaiting-evidence skipped: {rep['skipped']}")
    if rep.get("skipped"):
        raise SystemExit(1)  # nothing was validated: a caller checking the exit code must see that
    if args.json:
        return
    print(f"{len(rep['outcomes'])} awaiting-evidence PRs: "
          + (", ".join(f"{n} {k}" for k, n in sorted(rep["counts"].items())) or "none"))
    for o in rep["outcomes"]:
        print(f"  {o['result']:9s} {o['url']}  {o['detail'][:140]}")


def _run_pr_labels(args: argparse.Namespace) -> None:
    from auditor import pr_labeller

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if bool(args.repo) != bool(args.pr):
        raise SystemExit("--repo and --pr go together")
    if args.repo:
        rep = {"prs": [{"url": f"{args.repo}#{args.pr}",
                        **pr_labeller.label_pr(args.repo, args.pr, out, dry_run=args.dry_run)}]}
    else:
        rep = pr_labeller.sweep(out, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    if rep.get("skipped"):
        print(f"pr-labels skipped: {rep['skipped']}")
        raise SystemExit(1)
    verb = "would add" if args.dry_run else "added"
    for r in rep["prs"]:
        if r.get("error"):
            print(f"  error  {r['url']}  {r['error'][:140]}")
        elif r.get("added") or r.get("removed") or r.get("ready"):
            ready = (" (would mark ready)" if args.dry_run else " (marked ready)") if r.get("ready") else ""
            print(f"  {r['url']}  {verb} {', '.join(r['added']) or '-'}; removed {', '.join(r['removed']) or '-'}{ready}")


def _run_pr_card(args: argparse.Namespace) -> None:
    from auditor import pr_card

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if bool(args.repo) != bool(args.pr):
        raise SystemExit("--repo and --pr go together")
    if args.repo:
        rep = {"prs": [{"url": f"{args.repo}#{args.pr}",
                        **pr_card.sync_pr(args.repo, args.pr, out, dry_run=args.dry_run)}]}
    else:
        rep = pr_card.sweep(out, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    if rep.get("skipped"):
        print(f"pr-card skipped: {rep['skipped']}")
        raise SystemExit(1)
    verb = "would change" if args.dry_run else "changed"
    for r in rep["prs"]:
        if r.get("error") or r.get("problem"):
            print(f"  left   {r['url']}  {(r.get('error') or r['problem'])[:140]}")
        elif r.get("changed"):
            print(f"  {verb}  {r['url']}")
    print(f"{sum(1 for r in rep['prs'] if r.get('changed'))} of {len(rep['prs'])} PR bodies {verb}")


def _run_stale_prs(args: argparse.Namespace) -> None:
    from auditor import stale_prs

    rep = stale_prs.run(os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", limit=args.limit, days=args.days,
                        dry_run=args.dry_run)
    print(json.dumps(rep, indent=2) if args.json else stale_prs.render(rep))
    if rep.get("skipped"):
        raise SystemExit(1)


def _run_pr_state(args: argparse.Namespace) -> None:
    from auditor import pr_state

    rep = pr_state.run(os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports", dry_run=args.dry_run)
    print(json.dumps(rep, indent=2) if args.json else pr_state.render(rep))
    if rep.get("skipped") or rep["errors"] and not rep["looked_at"]:  # GitHub couldn't be read at all
        raise SystemExit(1)


def _run_validate_circuit(args: argparse.Namespace) -> None:
    from auditor import validate_circuit

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if repo := args.clear.strip():  # the same test main()'s person-only gate makes (_person_only_action)
        cleared = validate_circuit.clear(out, repo, by="cli")
        print(json.dumps(cleared, indent=2) if args.json else f"cleared {len(cleared)} timeout circuit(s) for {repo}")
        return
    rows = validate_circuit.entries(out)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("no timed-out validate_patch runs counted")
    for e in rows:
        state = "OPEN    " if e.get("opened_at") else "counting"
        print(f"{state} {e['repo']}@{str(e['sha'])[:12]}  {e.get('timeouts')} timeout(s) at "
              f"{e.get('timeout_s')} s, last {e.get('last_at')}")


def _run_revalidate(args: argparse.Namespace) -> None:
    from auditor import revalidate

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    rep = revalidate.run(out, repo=args.repo, limit=args.limit, dry_run=args.dry_run,
                         refresh_prs=args.refresh_prs, timeout_s=args.timeout, ids=args.pack)
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    if rep["not_candidates"]:
        print("not re-checked, no such pack resolved on a waiver or unverified"
              f"{' in ' + args.repo if args.repo else ''}: {', '.join(rep['not_candidates'])}")
    print(f"{rep['candidates']} candidate packs: " + ", ".join(f"{n} {k}" for k, n in sorted(rep["counts"].items())))
    for o in rep["outcomes"]:
        print(f"  {o['result']:9s} {o['pack_id']}  {o['detail'][:140]}")


def _run_pr_audit(args: argparse.Namespace, output_dir: str) -> None:
    """``ai-audit pr-audit``: the pre-merge audit trial (``auditor/pr_audit.py``). ``run`` is by hand and outside the
    trial: it prints what it finds and records nothing."""
    from auditor import pr_audit

    if args.action == "report":
        got = pr_audit.report(output_dir)
        print(json.dumps(got, indent=2) if args.json else pr_audit.render(got))
        return
    if not args.repo or args.pr < 1:
        raise SystemExit("ai-audit pr-audit run: name the repo and the PR number")
    try:
        got = pr_audit.audit(output_dir, args.repo, args.pr, dry_run=args.dry_run)
    except RuntimeError as exc:
        raise SystemExit(f"ai-audit pr-audit run: {exc}") from exc
    if args.json:
        print(json.dumps(got, indent=2))
    elif args.dry_run:
        print(f"{args.repo}#{args.pr} at {got['head'][:12]}: {got['units']} units, {got['cached']} already reviewed, "
              f"about ${got['usd']:.3f} (lane {pr_audit.LANE})")
    else:
        print(f"{args.repo}#{args.pr} at {got['head'][:12]}: {got['units']} units, {len(got['findings'])} MEDIUM+ findings")
        for f in got["findings"]:
            print(f"  {f['severity']:<8} {f['file']}:{f['line']}  {f['title']}")


def _run_harm_council(args: argparse.Namespace, output_dir: str) -> None:
    """``ai-audit harm-council``: the council's side of the harm review (``auditor/harm_council.py``). It prints who
    sits, what a run costs and how the answers scored, never an answer for a candidate: the person at the terminal
    may be the one who labels."""
    from auditor import harm_council

    if args.action == "report":
        got = harm_council.score(output_dir)
        if args.json:
            print(json.dumps(got, indent=2))
            return
        print(f"prompt {got['prompt']}, {got['seats']} seats; {got['labelled']} candidates labelled by a person, "
              f"{got['waiting']} answered by the council and waiting for one")
        for row in [{"model": "council", **got["council"]}, *got["members"]]:
            print(f"  {row['model']:<24} agrees {row['agree']}/{row['n']}; harmful missed {row['harmful_missed']}, "
                  f"false harm {row['false_harm']}" + (f", split {row['split']}" if row["model"] == "council" else ""))
        return
    rows = harm_council.plan(output_dir, only=args.id, limit=args.limit)
    calls = sum(len(r["todo"]) for r in rows)
    usd = sum(sum(r["usd"].values()) for r in rows)
    if args.action == "seats" or args.dry_run:
        if args.json:
            print(json.dumps([{k: v for k, v in r.items() if k != "prompt"} for r in rows], indent=2))
            return
        for r in rows:
            if r["unread"]:
                print(f"{r['id']}\n  not asked: {r['unread']} can't be read")
                continue
            print(f"{r['id']}\n  seats: {', '.join(r['seats']) or 'none'}; to ask: {', '.join(r['todo'])}; "
                  f"~{r['input_tokens']} input tokens each")
            for model, why in r["left_out"].items():
                print(f"  left out: {model} ({why})")
        unread = sum(1 for r in rows if r["unread"])
        print(f"{len(rows) - unread} candidates with an empty seat, {calls} calls, about ${usd:.2f} "
              f"(lane {harm_council.LANE}; replies priced at {harm_council.OUTPUT_GUESS} tokens)"
              + (f"; {unread} not asked: a diff can't be read" if unread else ""))
        return
    got = harm_council.run(output_dir, only=args.id, limit=args.limit)
    if args.json:
        print(json.dumps(got, indent=2))
        return
    print(f"{got['answers']} answers for {got['candidates']} candidates, ${got['usd']:.2f}; "
          f"{got['unreadable']} unreadable, {got['failed']} failed"
          + (f", {got['unread']} candidates not asked (a diff can't be read)" if got["unread"] else "")
          + ". They show once a person has labelled the candidate.")
    if got["stopped"]:
        raise SystemExit(f"ai-audit harm-council run: stopped: {got['stopped']}")


def _run_harm_label(args: argparse.Namespace, output_dir: str) -> None:
    """``ai-audit harm-label``: the CLI side of the harm review (#546; the page is /ui/harm-labels). Only a person
    labels: main() refuses ``add`` in an agent session (``PERSON_ONLY``), and with auth on it needs an admin JWT."""
    import getpass

    from auditor import harm_context, harm_labels, untrusted

    if args.action == "add":
        if not args.id or not args.label:
            raise SystemExit("ai-audit harm-label add <id> <label>: both are needed (ids: ai-audit harm-label list)")
        try:
            got = harm_labels.add(args.id, args.label, by=f"cli:{getpass.getuser()}", note=args.note,
                                  fix=harm_context.full_fix(harm_labels.candidates(output_dir), args.id, args.fix,
                                                            output_dir),
                                  output_dir=output_dir)
        except ValueError as exc:  # LabelError, or a --fix that is not the PR's
            raise SystemExit(f"ai-audit harm-label add: {exc}") from exc
        print(f"{got['id']}: {got['label']} (by {got['by']}); the next ranks refresh reads it")
        return
    items = harm_labels.candidates(output_dir)
    if not args.all:
        items = [c for c in items if not c["label"]]
    if args.diff:
        for c in items[:harm_labels.DIFF_ITEMS]:
            c["diff"] = harm_labels.diff(str(c.get("repo") or ""), str(c.get("sha") or ""))
    if args.json:
        print(json.dumps(items, indent=2))
        return
    def _clean(val: object, *, multiline: bool = False) -> str:
        allowed = ("\n", "\t") if multiline else ()
        return "".join(ch if (ch in allowed or (ch.isprintable() and ord(ch) >= 32)) else " " for ch in str(val or ""))

    print(f"{sum(1 for c in items if not c['label'])} waiting for a label. {untrusted.NOTE}")
    for c in items:
        cid = _clean(c["id"])
        lbl = _clean(c["label"] or "none")
        meta = f"{_clean(c.get('agent'))} {_clean(c.get('tier'))} {_clean(c.get('attribution'))}".strip()
        subj = _clean(c.get("subject") or "", multiline=True)
        print(f"\n{cid}{'' if c['counts'] else ' (not verified: moves no rank)'}; label: {lbl}")
        print(untrusted.block(f"{meta}\n{subj}" if meta else subj))
        if c.get("diff"):
            print(untrusted.block(_clean(c["diff"], multiline=True)))


def _run_decide(args: argparse.Namespace, output_dir: str) -> None:
    """``ai-audit decide``: the CLI side of /ui/decisions. Only a person answers: main() refuses ``answer`` and ``undo``
    in an agent session (``PERSON_ONLY``), and with auth on they need an admin login."""
    import getpass

    from auditor import pack_decisions, untrusted
    from auditor.agent_pack import PackStatusConflict, load_pack, refresh_pack_rag
    from conductor.publish import public_base_url

    try:
        if args.action == "list":
            rows = pack_decisions.waiting(output_dir, args.repo)
            if args.json:
                print(json.dumps([untrusted.fields(r, "title", "path", "asked", "closed_note") for r in rows], indent=2))
                return
            print(f"{len(rows)} waiting for a decision. {untrusted.NOTE}")
            for r in rows:
                print(f"\n{r['id']} | {r['repo']} | {r['severity'] or 'n/a'} | waiting {r['days']} days | "
                      + (f"closed {r['closed']}, {r['who']} asks to reconsider (reopen, keep_closed)"
                         if r["kind"] == pack_decisions.RECONSIDER else f"refused as {', '.join(r['reported'])}")
                      + f" | version {r['version']}")
                print(untrusted.block(" | ".join(" ".join(r[k].split()) for k in ("path", "title", "closed_note", "asked") if k in r)))
            return
        if not args.id or (args.action == "answer" and not args.answer):
            raise SystemExit("ai-audit decide answer <id> <fix|not_a_defect|leave|reopen|keep_closed> --version <version> --note \"…\", or "
                             "decide undo <id> (ids and versions: ai-audit decide list)")
        if args.action == "answer" and not args.version:
            raise SystemExit("ai-audit decide answer: --version is missing. It is the pack's version as you read it "
                             "(ai-audit decide list shows it), so an answer never lands on a pack that changed since")
        by, base = f"cli:{getpass.getuser()}", public_base_url()
        if args.action == "undo":
            got = pack_decisions.undo(output_dir, args.id, by=by, public_base_url=base)
            print(f"{got['id']}: answer taken back; it is {got['status']} and waits for a decision again")
        else:
            got = pack_decisions.answer(output_dir, args.id, answer=args.answer, note=args.note, by=by,
                                        version=args.version, public_base_url=base)
            print(f"{got['id']}: {got['answer']} (by {got['by']}); it is {got['status']} now"
                  + (f". No agent will be offered it yet: {got['kept_off']}" if got["kept_off"] else ""))
    except (LookupError, ValueError, pack_decisions.NotWaiting, pack_decisions.Unreadable, PackStatusConflict) as exc:
        raise SystemExit(f"ai-audit decide {args.action}: {exc}") from exc
    except pack_decisions.HalfSaved as exc:
        raise SystemExit(f"ai-audit decide {args.action}: {exc}") from exc
    except OSError as exc:
        raise SystemExit(f"ai-audit decide {args.action}: nothing was saved, the reports folder can't be read or written "
                         f"({type(exc).__name__}: {exc})") from exc
    refresh_pack_rag(output_dir, load_pack(output_dir, args.id))


AGENT_SESSION_BY = "cli:agent-session"


def _suspended_by() -> str:
    """Who a CLI suspension is recorded as: ``cli`` for a person, ``cli:agent-session`` for an agent session
    (``AI_AUDIT_AGENT_TOKEN`` set), with ``:<agent>`` when the token resolves to an agent the store knows."""
    from auditor import agent_tokens

    token = os.getenv(agent_tokens.ENV_VAR, "").strip()
    if not token:
        return "cli"
    try:
        grant = agent_tokens.resolve(token)
    except (agent_tokens.TokenRefused, OSError, ValueError):
        grant = None
    return f"{AGENT_SESSION_BY}:{grant.agent}" if grant is not None else AGENT_SESSION_BY


def _run_autonomy_switch(args: argparse.Namespace, out: str) -> None:
    from auditor import suspension, trust_eval

    try:
        if args.action == "suspend":
            parts = [p.strip() for p in args.scope.split("/")]
            if len(parts) > 3 or not all(parts):
                raise ValueError(f"--scope {args.scope!r}: want repo/class/agent, * for any (the parts left off the "
                                 "end are any)")
            parts += ["*"] * (3 - len(parts))
            row = suspension.suspend(reason=args.reason, repo=parts[0], finding_class=parts[1], agent=parts[2],
                                     by=_suspended_by(), output_dir=out)
            print(f"{row['id']}: suspended {row['repo']}/{row['finding_class']}/{row['agent']}")
            return
        if args.action == "resume":
            # A fresh evaluation, not the last nightly one: resuming rests on the gates as they are now.
            row = suspension.resume(args.id, reason=args.reason, gates_report=trust_eval.evaluate(out, record=False),
                                    output_dir=out)
            print(f"{row['suspension']}: resumed")
            return
    except (ValueError, suspension.ResumeRefused) as exc:
        raise SystemExit(f"autonomy {args.action}: {exc}") from exc
    for s in suspension.active(out):
        print(f"{s['id']}  {s['repo']}/{s['finding_class']}/{s['agent']}  since {s['at']}  by {s['by']}: {s['reason']}")


def _run_agent_token(args: argparse.Namespace) -> None:
    from auditor import agent_tokens, trailers

    try:
        if args.at_command == "add":
            if args.scope == "admin" and not args.confirm_admin:
                raise ValueError("an admin token can decide and override: pass --confirm-admin")
            agent_tokens.check_listed(args.agent, args.scope)
            token = agent_tokens.add(args.agent, args.scope, expires_days=args.expires_days, note=args.note,
                                     label=args.label)
            agent = trailers.parse_agent(args.agent)
            print(f"{agent_tokens.suite_var(agent, args.scope)}={token}" if args.suite_line else token)
            print(f"token for {agent} ({args.scope}{', ' + args.label if args.label else ''}) saved as a hash in "
                  f"{agent_tokens.path()}; this is the only time it is shown", file=sys.stderr)
            return
        if args.at_command == "revoke":
            shas = agent_tokens.revoke_matching(agent=args.agent, sha_prefix=args.sha, label=args.label)
            print(f"revoked {len(shas)} token(s)" + (f": {', '.join(shas)}" if shas else ""))
            return
        if args.at_command == "rotate":
            token, new = agent_tokens.rotate(args.sha, grace_hours=args.grace_hours)
            print(f"{agent_tokens.suite_var(new['agent'], new['scope'])}={token}" if args.suite_line else token)
            print(f"replacement {new['sha256']} for {new['agent']} saved as a hash; {new['old_sha256']} stops "
                  f"working at {new['old_revoked_at']}. This is the only time the new token is shown", file=sys.stderr)
            return
        rows, old = agent_tokens.listing(), agent_tokens.unlisted_holders()
    except ValueError as exc:
        raise SystemExit(f"agent-token: {exc}") from exc
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for row in rows:
        print("  ".join(f"{k}={v}" for k, v in row.items()))
    if old:
        held = ", ".join(f"{agent} ({sha})" for agent, sha in old)
        print(f"warning: work tokens held by models not in LISTED_MODELS, which may not work packs: {held}. "
              "They still work; revoke one with `agent-token revoke --sha <sha256>`", file=sys.stderr)


def _run_compare(args: argparse.Namespace) -> None:
    """``ai-audit compare``: the hash-split comparisons (auditor/comparison_report.py). Read-only; spends nothing."""
    from auditor import comparison_report
    from auditor.comparisons import ComparisonsError

    out = load_ecosystem_config().output_dir
    try:
        if args.compare_cmd == "assign":
            try:
                got = comparison_report.assign(out, args.pack)
            except comparison_report.NotFound:
                sys.exit(f"ai-audit compare assign: no pack {args.pack!r} in the pack index")
            print(json.dumps(got, indent=2) if args.json else comparison_report.render_assign(got))
        elif args.compare_cmd == "report":
            rep = comparison_report.refresh(out)  # and the API serves what this wrote
            print(json.dumps(rep, indent=2) if args.json else comparison_report.render(rep))
        elif args.compare_cmd == "effort":
            from auditor import effort_report

            rep = effort_report.report(out)
            print(json.dumps(rep, indent=2) if args.json else effort_report.render(rep))
        elif args.compare_cmd in ("draw", "run"):
            _run_compare_sample(args, out)
        else:
            if args.per_arm < 1:
                sys.exit("ai-audit compare sample: --per-arm must be at least 1")
            try:
                got = comparison_report.sample(out, args.comparison, args.per_arm)
            except comparison_report.NotFound:
                sys.exit(f"ai-audit compare sample: no comparison {args.comparison!r} in config/comparisons.yaml")
            print(json.dumps(got, indent=2) if args.json else comparison_report.render_sample(got))
    except ComparisonsError as exc:
        sys.exit(f"ai-audit compare: {exc}")


def _run_mix(args: argparse.Namespace) -> None:
    """``ai-audit mix``: a job's model or mix, and where a unit falls (auditor/job_models.py). Read-only."""
    from auditor import job_models
    from auditor.chunker import extract_code_units
    from auditor.repo_resolver import resolve_scan_root

    if args.mix_cmd == "show":
        got = job_models.show()
        print(json.dumps(got, indent=2) if args.json else job_models.render_show(got))
        return
    if args.mix_cmd in ("report", "paired"):
        from auditor import finder_paired, finder_report

        cfg = load_ecosystem_config()
        try:
            if args.mix_cmd == "report":
                whole = args.mix == "finders" and not args.start and not args.end  # what the API serves
                rep = (finder_report.refresh if whole else finder_report.build)(
                    cfg.output_dir, mix=args.mix, start=args.start, end=args.end)
                print(json.dumps(rep, indent=2) if args.json else finder_report.render(rep))
            else:
                est = finder_paired.price(cfg.repos, mix=args.mix, units=args.units)
                print(json.dumps(est, indent=2) if args.json else finder_paired.render(est))
        except KeyError:
            sys.exit(f"ai-audit mix {args.mix_cmd}: no mix {args.mix!r} in config/models.yaml")
        return
    repo = next((r for r in load_ecosystem_config().repos if r.name == args.repo), None)
    if repo is None:
        sys.exit(f"ai-audit mix assign: no repo {args.repo!r} in the repo config")
    root = Path(resolve_scan_root(repo))
    path = Path(os.path.normpath(root / args.path))
    if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
        sys.exit(f"ai-audit mix assign: no file {args.path!r} in {args.repo}")
    units = extract_code_units(repo.name, path)
    try:
        rows = job_models.assign(args.mix, [u for u in units if args.symbol in ("", u.symbol)], root)
    except KeyError:
        sys.exit(f"ai-audit mix assign: no mix {args.mix!r} in config/models.yaml")
    print(json.dumps(rows, indent=2) if args.json else job_models.render_assign(rows))


def _batch_review_plan(args: argparse.Namespace):
    """What ``repo-run --batch`` reviews with (jobs.batch_review), also set as the scan's model for the steps that use
    one; None when the scan provider isn't Anthropic, where nothing is batched."""
    from auditor import job_models, model_scope
    from auditor.config import load_model_provider_config

    provider = load_model_provider_config().provider
    plan = job_models.plan("batch_review", model=args.model or None, effort=args.effort or None)
    refused = job_models.batch_refusal(plan, provider)
    if provider != "anthropic":
        print(f"ai-audit repo-run --batch: {refused}", file=sys.stderr)
        return None
    if refused:
        sys.exit(f"ai-audit repo-run --batch: {refused}")
    print(plan, file=sys.stderr)
    if os.getenv("AI_AUDIT_LLM_MODEL") and not args.model:
        print("  AI_AUDIT_LLM_MODEL doesn't set this job's model", file=sys.stderr)
    claude = next(m for m in plan.models if model_scope.provider_class(m) == model_scope.ANTHROPIC)
    os.environ["AI_AUDIT_LLM_MODEL"], os.environ["AI_AUDIT_LLM_EFFORT"] = claude, plan.effort
    return plan


def _compare_deadline(args: argparse.Namespace, now=None):
    """``compare run``'s deadline: the run's window from now (``--window-minutes``, or with ``--nightly``
    ``pack_loop.compare_window_minutes``), cut by ``--until``, the night's hard stop. None: no deadline."""
    from datetime import datetime

    from auditor import comparison_sample
    from auditor.night_start import next_clock

    now = now or datetime.now().astimezone()
    # the night's hard stop is the next 06:00, including one asked for before midnight
    until = next_clock(args.until, now) if args.until else None
    minutes = getattr(args, "window_minutes", None)
    if minutes is None and args.nightly:
        from auditor import limits

        minutes = limits.count("pack_loop.compare_window_minutes")
    return comparison_sample.window_deadline(now, minutes=minutes, until=until)


def _run_compare_sample(args: argparse.Namespace, out: str) -> None:
    """``ai-audit compare draw|run``: a comparison's fixed sample (auditor/comparison_sample.py)."""
    from auditor import comparison_report, comparison_sample, comparisons

    c = comparisons.by_name(args.comparison)
    if c is None:
        sys.exit(f"ai-audit compare {args.compare_cmd}: no comparison {args.comparison!r} in config/comparisons.yaml")
    if args.compare_cmd == "draw":
        try:
            doc = comparison_sample.draw(out, c.name, args.per_arm)
        except ValueError as exc:
            sys.exit(f"ai-audit compare draw: {exc}")
        path = ""
        if args.write is not None:
            dest = args.write or (str(comparison_sample.sample_path(c)) if c.sample
                                  else str(comparisons.config_file().parent / "samples" / f"{c.name}.json"))
            path = str(comparison_sample.write(doc, dest))
        print(json.dumps(doc, indent=2) if args.json else comparison_sample.render_draw(doc, path))
        if doc["short"]:
            sys.exit(1)
        return
    try:
        pl = comparison_sample.plan(out, c.name)
    except ValueError as exc:
        sys.exit(f"ai-audit compare run: {exc}")
    if args.dry_run:
        from auditor import limits

        price = comparison_report.sample(out, c.name, max(1, len(c.sample_ids)))
        night = comparison_sample.night_budgets(out, anthropic=None)
        claude = args.budget_usd
        if args.nightly and claude is None:
            claude = limits.usd("spend.compare_night_usd") or 0.0
        if claude is not None:  # as the run itself caps Claude's: by what Anthropic's night budget has left
            left = night.get("anthropic")
            night["anthropic"] = min(claude, left) if left is not None else 0.0
        by_lane = {k: v for k, v in comparison_sample.lanes(c, pl).items() if v["ids"]}
        stop = _compare_deadline(args)
        print(json.dumps({"plan": pl, "price": price, "night_budgets_left": night, "lanes": by_lane,
                          "deadline": stop.isoformat(timespec="minutes") if stop else None}, indent=2, default=str)
              if args.json else "\n".join([comparison_sample.render_plan(pl), comparison_report.render_sample(price),
                                           f"night budgets left for this run: {night}",
                                           comparison_sample.render_lanes(
                                               by_lane, night, deadline=stop.strftime("%H:%M") if stop else "",
                                               at_once=limits.count("pack_loop.night_sessions"))]))
        return
    if pl["complete"]:
        print(comparison_sample.render_plan({**pl, "stopped": "the sample is done: nothing to run"}))
        return
    if args.nightly and args.budget_usd is None:
        from auditor import limits

        args.budget_usd = limits.usd("spend.compare_night_usd") or 0.0  # 0: outside arms only
    elif args.budget_usd is None or args.budget_usd <= 0:
        sys.exit("ai-audit compare run: --budget-usd is required (run --dry-run first to see the plan and price)")
    deadline = _compare_deadline(args)
    if deadline is not None:
        print(f"compare run: no new session after {deadline.isoformat(timespec='minutes')}")
    from auditor import agent_tokens, pack_loop
    from conductor.publish import public_base_url

    base = public_base_url()
    if not base:
        sys.exit("ai-audit compare run: AI_AUDIT_PUBLIC_BASE_URL is unset; the sessions need the audit API")
    _refuse_plain_http_base("ai-audit compare run", base)
    api = pack_loop.Api(base, agent_tokens.job_token())
    if why := api.refused():
        sys.exit(f"ai-audit compare run: AI_AUDIT_PUBLIC_BASE_URL: {why}")
    binary = pack_loop.default_binary()
    try:
        print(f"Claude Code: {pack_loop.preflight(binary)}")
    except RuntimeError as exc:
        sys.exit(str(exc))
    got = comparison_sample.run(out, c.name, budget_usd=args.budget_usd, deadline=deadline,
                                api=api, binary=binary)
    print(json.dumps(got, indent=2, default=str) if args.json else comparison_sample.render_plan(got))
    if got.get("sessions"):
        print(f"comparisons: {comparison_report.refresh_quietly(out)}", file=sys.stderr)


def _refuse_agent_session(what: str) -> None:
    """A person-only action (``PERSON_ONLY``) in an agent session is refused (``agent_tokens.refuse_agent_session``).
    With auth off the admin JWT check passes without one, so this is the only check there."""
    from auditor import agent_tokens

    agent_tokens.refuse_agent_session(what)


# Person-only actions, each (command, the args attribute naming its action or None, the actions only a person takes
# or None, a flag that makes it a person's or None). main() refuses them in an agent session before the command runs
# and, with auth on, asks for an admin login, as the API's person-only routes refuse every agent token
# (api_core.PERSON_ROUTES). The rest of each command (list, show, decide) stays open. `autonomy suspend` is left
# open on purpose: stopping autonomous work is the safe direction, and lifting a suspension (resume) is a person's.
PERSON_ONLY: tuple[tuple[str, str | None, frozenset[str] | None, str | None], ...] = (
    ("merge-grant", "mg_command", frozenset({"add", "revoke"}), None),
    ("tag-grant", "tg_command", frozenset({"add", "revoke"}), None),
    ("agent-token", "at_command", frozenset({"add", "revoke", "rotate"}), None),
    ("harm-label", "action", frozenset({"add"}), None),
    ("decide", "action", frozenset({"answer", "undo"}), None),  # a refused pack's answer
    ("autonomy", "action", frozenset({"resume"}), None),
    ("validate-circuit", None, None, "clear"),  # reopening validation a repo's tests timed out
    ("credit", "credit_command", frozenset({"set"}), None),  # a person's reading of a provider balance
    ("approve-extraction", None, None, None),  # approve or dismiss: the Approve button's decision
    ("prompt-gate", None, None, "waive"),  # accepting a MEDIUM+ loss is a reviewer's
    ("wiki", "wiki_command", frozenset({"refresh"}), "ignore_pause"),  # spending through a pause
    ("chancellor", "chancellor_command", frozenset({"reject", "reopen"}), None),  # an eval-bot routing proposal
)


def _person_only_names() -> list[str]:
    """Every person-only action by the name its refusal gives (``"merge-grant add"``, ``"wiki refresh --ignore-pause"``)."""
    names = []
    for cmd, attr, values, flag in PERSON_ONLY:
        suffix = f" --{flag.replace('_', '-')}" if flag else ""
        names += [f"{cmd} {v}{suffix}" for v in sorted(values or ())] if attr else [cmd + suffix]
    return names


def _person_only_action(args: argparse.Namespace) -> str:
    """The person-only action *args* asks for, by its name in ``_person_only_names``, or ""."""
    for cmd, attr, values, flag in PERSON_ONLY:
        if getattr(args, "command", "") != cmd:
            continue
        name = cmd
        if attr:
            value = getattr(args, attr, None)
            if value not in (values or ()):
                continue
            name += f" {value}"
        if flag:
            set_ = getattr(args, flag, None)
            if not (set_.strip() if isinstance(set_, str) else set_):
                continue
            name += f" --{flag.replace('_', '-')}"
        return name
    return ""


def _run_merge_grant(args: argparse.Namespace) -> None:
    from datetime import UTC, datetime, timedelta

    from auditor import merge_grants

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    try:
        if args.mg_command == "add":
            now = datetime.now(UTC)
            row = merge_grants.add(agent=args.agent, repos=args.repo, reason=args.reason, by=args.by,
                                   expires=now + timedelta(days=args.expires_days), tier_ceiling=args.tier_ceiling,
                                   output_dir=out, now=now, recorded_by="cli")
            print(f"{row['id']}: {row['agent']} may be merged by the route in {', '.join(row['repos'])}"
                  f"{' up to ' + row['tier_ceiling'] if row['tier_ceiling'] else ''} until {row['expires']}")
            return
        if args.mg_command == "revoke":
            row = merge_grants.revoke(args.id, reason=args.reason, by=args.by, output_dir=out, recorded_by="cli")
            print(f"{row['grant']}: revoked")
            return
    except merge_grants.GrantError as exc:
        raise SystemExit(f"merge-grant {args.mg_command}: {exc}") from exc
    rows = merge_grants.live(out)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for g in rows:
        print(f"{g['id']}  {g['agent']}  {','.join(g['repos'])}  tier<={g.get('tier_ceiling') or 'any'}  "
              f"until {g['expires']}  by {g['by']}: {g['reason']}")
    if not rows:
        print("no live merge grants")


def _run_tag_grant(args: argparse.Namespace) -> None:
    from datetime import UTC, datetime, timedelta

    from auditor import tag_grants

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    try:
        if args.tg_command == "add":
            now = datetime.now(UTC)
            row = tag_grants.add(repo=args.repo, level=args.level, reason=args.reason, by=args.by,
                                 expires=now + timedelta(days=args.expires_days), output_dir=out, now=now,
                                 recorded_by="cli")
            print(f"{row['id']}: the tag route may tag {row['repo']} up to {row['level']} until {row['expires']}")
            return
        if args.tg_command == "revoke":
            row = tag_grants.revoke(args.id, reason=args.reason, by=args.by, output_dir=out, recorded_by="cli")
            print(f"{row['grant']}: revoked")
            return
    except tag_grants.GrantError as exc:
        raise SystemExit(f"tag-grant {args.tg_command}: {exc}") from exc
    rows = tag_grants.live(out)
    if args.json:
        print(json.dumps(rows, indent=1))
        return
    for g in rows:
        print(f"{g['id']}  {g['repo']}  up to {g['level']}  until {g['expires']}  by {g['by']}: {g['reason']}")
    if not rows:
        print("no live tag grants")


def _run_tag(args: argparse.Namespace) -> None:
    from auditor import server_tag

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if args.action == "nightly":
        rep = server_tag.nightly(out, dry_run=args.dry_run, repos=args.repo)
        if args.json:
            print(json.dumps(rep, indent=1))
        else:
            print(f"tag nightly {rep['date']} (UTC){' --dry-run' if rep['dry_run'] else ''}: "
                  + (rep["note"] or f"{len(rep['repos'])} repo(s), "
                     + ", ".join(f"{n} {k}" for k, n in rep["counts"].items())))
            for r in rep["calls"]:
                codes = f" [{', '.join(r['codes'])}]" if r["codes"] else ""
                print(f"  {r['repo']} {r['level']}: {r['outcome']}{codes}: {r['text']}")
        if rep["failed"]:
            raise SystemExit(1)  # a tag call errored (its tag may or may not exist): a refusal never fails the step
        return
    if not args.repo or len(args.repo) != 1 or not args.level:
        raise SystemExit(f"ai-audit tag {args.action}: --repo (one) and --level are required")
    args.repo = args.repo[0]
    if args.action == "decide" or args.dry_run:
        got = server_tag.decide(args.repo, args.level, output_dir=out)
        print(json.dumps(got, indent=1) if args.json else got["text"])
        return
    o = server_tag.tag(args.repo, args.level, caller="cli", output_dir=out)
    print(json.dumps(o.as_dict(), indent=1) if args.json else
          f"tagged {o.repo} {o.tag} on {o.sha}" if o.tagged else server_tag.text(o))
    if not o.tagged:
        raise SystemExit(1)


def _run_merge_enforcement(args: argparse.Namespace) -> None:
    from auditor import merge_enforcement as me

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    if args.action == "check":
        rep = me.check(args.repo, output_dir=out, all_tags=args.all_tags)
        if args.json:
            print(json.dumps(rep, indent=1))
            return
        print(f"dev on {len(rep['repos'])} repo(s): " + ", ".join(f"{n} {k}" for k, n in sorted(rep["counts"].items())))
        if rep.get("app"):
            app = rep["app"]
            print(f"merge credential: GitHub App {app['identity'] or '(identity unread)'}"
                  + (f": {app['problem']}" if app.get("problem") else ""))
        for r in rep["repos"]:
            bypass = r.get("bypass")
            who = (f"\n      may bypass: {'; '.join(a['text'] for a in bypass)}" if bypass
                   else f"  who: {', '.join(r['who'])}" if r.get("who") else "")
            app_bits = ""
            if "app_installed" in r:
                yes = {True: "yes", False: "NO", None: "unknown"}
                app_bits = (f"\n      app installed: {yes[r['app_installed']]}, on dev's bypass list: "
                            f"{yes[r['app_bypass']]}")
                if r["app_bypass"] is not None and r.get("classic_read") is False:
                    app_bits += " (from the rulesets; classic protection wasn't read)"
            warn = f"\n      WARNING: {r['warning']}" if r.get("warning") else ""
            print(f"  {r['status']:10s} {r['repo']}: {r['detail']}{who}{app_bits}{warn}")
            t = r.get("tags")
            if t:
                yes = {True: "yes", False: "NO", None: "unknown"}
                tb = t.get("bypass")
                print(f"      tags {t['status']}: {t['detail']}"
                      + (f"\n      may bypass: {'; '.join(a['text'] for a in tb)}" if tb else "")
                      + (f"\n      app on the tag rulesets' bypass list: {yes[t['app_bypass']]}" if "app_bypass" in t
                         else "")
                      + (f"\n      WARNING: {t['warning']}" if t.get("warning") else ""))
        print("tags (nightly-*, v*) checked on " + rep["tags_for"] + ": "
              + (", ".join(f"{n} {k}" for k, n in sorted(rep["tag_counts"].items())) or "none"))
        return
    if args.action == "credential":
        rep = me.credential(args.repo)
        if args.json:
            print(json.dumps(rep, indent=1))
        else:
            c = rep["credential"]
            print(f"merge credential: {c['kind']}" + (f" ({', '.join(c['settings'])})" if c["settings"] else ""))
            for key in ("note", "warning", "exposure"):
                if rep.get(key):
                    print(f"  {key}: {rep[key]}")
            if rep.get("identity"):
                print(f"  merges as: {rep['identity']}")
            if rep.get("permissions"):
                print("  token scope: " + ", ".join(f"{k} {v}" for k, v in rep["permissions"].items()))
            for r in rep["repos"]:
                print(f"  {'ok' if r['ok'] else 'FAILED':6s} {r['repo']}: {r['detail']}")
            print("OK" if rep["ok"] else "NOT OK")
        if not rep["ok"]:
            raise SystemExit(1)
        return
    rep = me.reconcile(out, repos=args.repo, days=args.days)
    if args.json:
        print(json.dumps(rep, indent=1))
        return
    share = "n/a" if rep["share_by_route"] is None else f"{rep['share_by_route'] * 100:.0f}%"
    print(f"{rep['merged']} merge(s) into dev in {rep['days']} days, {rep['by_route']} by the merge route ({share}); "
          + ", ".join(f"{n} {k}" for k, n in rep["counts"].items() if n))
    for name, r in sorted(rep["repos"].items()):
        for u in r["outside_route"]:
            flag = " !" if u["category"] in me.ALERTS and rep["merge_identity"] else ""
            print(f"  {u['category']:22s}{flag} {name}#{u['pr']}  {u['merge_sha'][:12]}  by {u['merged_by'] or '?'}  "
                  f"{u['url']}")
        if r["error"]:
            print(f"  {name}: {r['error']}")
    if unproven := me.unproven(rep):
        print(f"{len(unproven)} merge(s) with an errored route call: "
              + ", ".join(f"{u['repo']}#{u['pr']}" for u in unproven)
              + f"\n  For each, {me.UNPROVEN_WHY}.\n  {me.UNPROVEN_FIX}.")
    elif rep["unproven"] is None:
        print("The merge GitHub App's login couldn't be read, so a merge whose route call errored wasn't settled: "
              "the next reconciliation tries again.")


def _run_embeddings(args: argparse.Namespace) -> None:
    from datetime import datetime

    from auditor import finding_embeddings as fe
    from auditor.db import engine

    if args.emb_command == "init":
        with engine.begin() as conn:
            res = fe.ensure_schema(conn)
        print(json.dumps(res))
        sys.exit(0 if res.get("available") else 1)
    if args.emb_command == "status":
        print(json.dumps(fe.status(), indent=2))
        return
    if args.emb_command == "backfill":
        res = fe.backfill(_output_dir_default(), limit=args.limit, recheck=args.recheck, dry_run=args.dry_run,
                          log=print)
        print(json.dumps(res, indent=2, default=str))
        if args.dry_run and res.get("available"):
            print(f"dry run: {res['to_embed']} packs to embed with {res['embedder']} (~{res['est_tokens']} tokens, "
                  f"${res['est_cost_usd'] or 0:.2f}: a local model), {res['metadata_updates']} status refreshes")
        sys.exit(0 if res.get("available") and not res.get("stopped") else 1)
    if args.emb_command == "judge":
        from auditor import recurrence_judge as rj
        from auditor import recurrence_labels as rl

        models = args.model or [rj.DEFAULT_MODEL]
        bad = [m for m in models if not rj.is_outside(m) and m not in rj.MODELS]
        if bad:
            sys.exit(f"unknown model {bad[0]!r}: one of {', '.join(rj.MODELS)} or <provider>/<model>")
        labels = rl.load_labels()
        out_dir = _output_dir_default()
        runs = [rj.judge_outside(out_dir, model=m, dry_run=args.dry_run, labels=labels) if rj.is_outside(m)
                else rj.judge(out_dir, model=m, effort=args.effort, mode=args.mode, dry_run=args.dry_run,
                              labels=labels) for m in models]
        if any(r.get("status") == "no_queue" for r in runs):
            sys.exit("no #334 queue: run `ai-audit embeddings pairs` first")
        if args.dry_run:
            print(json.dumps([{k: v for k, v in r.items() if k != "scope"} for r in runs], indent=2))
            print(f"dry run: {sum(r['requests'] for r in runs)} requests, est ${sum(r['est_usd'] for r in runs):.2f} "
                  f"({args.mode} for Claude models; the {rj.LANE} lane)")
            return
        for r in runs:
            rj.save_preds(out_dir, r)
        hide = ("preds", "reasons", "scope")
        out = [{k: v for k, v in r.items() if k not in hide} | {"report": rj.report(r["preds"], labels)}
               for r in runs]
        if len(runs) > 1:
            out.append({"model": "consensus", "report": rj.report(rj.consensus([r["preds"] for r in runs]), labels)})
        # An outside model sees public repos only: score every model on that subset as well, like for like.
        for o in (r for r in runs if r.get("scope") is not None):
            sub = {pid: labels[pid] for pid in o["scope"] if pid in labels}
            out.append({"subset": f"public pairs sent to {o['model']}", "n": len(sub),
                        "by_model": {r["model"]: rj.report(r["preds"], sub) for r in runs}})
        print(json.dumps(out, indent=2, default=str))
        return
    if args.emb_command == "class-review":
        from auditor import class_review as cr

        try:
            res = cr.run(_output_dir_default(), threshold=args.threshold, repo=args.repo)
        except (ValueError, RuntimeError) as exc:
            sys.exit(str(exc))
        if args.json:
            print(json.dumps(res, indent=2))
        elif args.summary:
            a = res["agreement"]
            print(f"{res['packs']} active packs ({res['classed']} classed), {res['pairs']} close pairs at "
                  f"{res['threshold']}; neighbour vote {a['right']}/{a['predicted']} right (precision {a['precision']}, "
                  f"coverage {a['coverage']}); suggestions {len(res['suggestions'])}, new-class groups "
                  f"{len(res['new_class'])}, split candidates {len(res['split'])}, boundary class pairs "
                  f"{len(res['boundary'])}")
        else:
            print(cr.markdown(res))
        return
    if args.emb_command == "area":
        from auditor import area_recurrence as ar

        out_dir = _output_dir_default()
        t = ar.THRESHOLD if args.max_distance is None else args.max_distance
        if args.outcome:
            from datetime import datetime

            since = datetime.fromisoformat(args.since) if args.since else None
            if since and since.tzinfo is None:
                from datetime import UTC
                since = since.replace(tzinfo=UTC)
            print(json.dumps(ar.outcome(threshold=t, since=since), indent=2))
            return
        g, cv = ar.gate(out_dir, threshold=t), ar.curve(out_dir)
        res = {} if args.gate else ar.scan(repo=args.repo, threshold=t)
        if args.json:
            print(json.dumps(res | {"gate": g, "curve": cv}, indent=2, default=str))
            return
        print(f"gate at {t}: {g['hits']}/{g['n']} labelled same-file pairs were same issue or same area "
              f"(precision {g['precision']}, 95% CI {g['precision_ci95']}): {'PASS' if g['passes'] else 'not passing'};"
              f" loosest passing threshold {g['loosest_passing']}")
        for row in cv:
            print(f"  <= {row['threshold']:.2f}: {row['hits']:>3}/{row['n']:<3} {row['precision']}")
        if args.gate:
            return
        if not res.get("available"):
            sys.exit("finding embeddings unavailable here (needs Postgres with pgvector)")
        print(f"\n{res['packs']} active packs with a close, earlier-resolved finding in the same file:")
        for p in res["pairs"]:
            print(f"  {p['distance']:.3f}  {p['repo']}  {p['file_path']}\n    now:    {p['pack_id']}  {p['title']}"
                  f"\n    before: {p['resolved_pack_id']}  {p['resolved_title']}")
        return
    if args.emb_command == "matched":
        from auditor import recurrence_labels as rl

        out_dir = _output_dir_default()
        if args.report:
            print(json.dumps(rl.matched_report(out_dir), indent=2))
            return
        if rl.load_queue(out_dir, "matched") and not args.rebuild:
            sys.exit("a matched round exists: --report to score it, --rebuild to pick again (its labels stay)")
        if refusal := rl.fresh_round_refusal(out_dir, args.seed):
            sys.exit(refusal)
        mq = rl.build_matched(out_dir, sample=args.sample, controls=args.controls, seed=args.seed)
        n = sum(1 for it in mq["items"] if it["matched"])
        print(f"{len(mq['items'])} pairs ({n} counted of {mq['matched_pool']}, {len(mq['items']) - n} unlinked, "
              "shuffled): label them at /ui/recurrence-labels?round=matched")
        return
    if args.emb_command == "recheck":
        from auditor import recurrence_judge as rj

        out_dir = _output_dir_default()
        if args.report:
            print(json.dumps(rj.recheck_report(out_dir), indent=2))
            return
        if rj.load_recheck(out_dir) and not args.rebuild:
            sys.exit("a recheck round exists: --report to score it, --rebuild to pick again (its labels stay)")
        try:
            rc = rj.build_recheck(out_dir, controls=args.controls)
        except ValueError as exc:
            sys.exit(str(exc))
        print(f"{len(rc['pairs'])} pairs ({len(rc['disputed'])} disputed, {len(rc['controls'])} controls, shuffled): "
              "label them at /ui/recurrence-labels?round=recheck")
        return
    if args.emb_command in ("pairs", "labels"):
        from auditor import recurrence_labels as rl

        if args.emb_command == "pairs":
            q = rl.build_queue(_output_dir_default(), sample=args.sample, seed=args.seed,
                               max_distance=args.max_distance)
            print(f"{len(q['items'])} pairs from {len(q['sampled'])} sampled resolved packs (of {q['pool']}); "
                  "label them at /ui/recurrence-labels")
            return
        res = rl.report(_output_dir_default())
        if args.what_if:
            res["what_if"] = rl.what_if(_output_dir_default())
        print(json.dumps(res, indent=2, default=str))
        return
    if args.emb_command == "similar":
        def when(s: str) -> datetime | None:
            return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None

        res = fe.similar(args.pack_id, query_text=args.text, repo=args.repo,
                         statuses=[s.strip() for s in args.status.split(",") if s.strip()],
                         before=when(args.before), after=when(args.after),
                         max_distance=fe.DEFAULT_MAX_DISTANCE if args.max_distance is None else args.max_distance,
                         k=args.k)
        if args.json or not res.get("matches"):
            print(json.dumps(res, indent=2, default=str))
            return
        for m in res["matches"]:
            where = "same file" if m["same_file"] else m["file_path"] or "-"
            print(f"{m['distance']:.3f}  {m['pack_id']:28} {m['status']:9} {m['detected_at'][:10]}  {m['title'][:70]}"
                  f"  [{where}]")


def _run_harness_change(args: argparse.Namespace) -> None:
    from auditor import harness_changes as hc
    from auditor import harness_metrics

    out = os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports"
    try:
        if args.hc_command == "add":
            row = hc.add(out, component=args.component, change=args.change, rationale=args.why, metric=args.metric,
                         expect=args.expect, problem=args.problem, judge_days=args.judge_days, better=args.better,
                         before={"value": args.before, "n": args.n, "min_n": args.min_n},
                         spend_lanes=[ln for ln in args.spend_lane.split(",") if ln.strip()],
                         spend_note_prefix=args.spend_note_prefix, spend_since=args.spend_since,
                         spend_until=args.spend_until, spend_usd=args.spend_usd,
                         expected_effect=args.expected_effect, expected_value=args.expected_value, gulf=args.gulf)
            cost = hc.spend_of({**row, "spend_lines": []})
            print(f"{row['id']}: {row['metric']} expected {row['expect']}, judged after {row['judge_after'][:10]}; "
                  f"spend {_usd_or_unknown(cost['usd'])}")
            if why := hc.unjudgeable(row, harness_metrics.Logs(Path(out))):
                print(f"warning: {row['id']} can never get a verdict: {why}. Add it again with a usable baseline.",
                      file=sys.stderr)
            return
        if args.hc_command == "spend":
            row = hc.add_spend(out, args.id, usd=args.usd, note=args.note)
            print(f"{args.id}: +${row['usd']:.2f} ({row['note']})")
            return
        if args.hc_command == "observe":
            # a manual metric may be observed with only its sample: no value reads as insufficient
            manual = any(v is not None for v in (args.value, args.n, args.min_n))
            row = hc.observe(out, args.id, after={"value": args.value, "n": args.n, "min_n": args.min_n} if manual else None)
            print(f"{args.id}: {row['verdict']} ({row['after']})")
            return
    except hc.HarnessChangeError as exc:
        raise SystemExit(f"harness-change: {exc}") from exc
    rep = hc.report(out)
    if args.due:
        rep["changes"] = [c for c in rep["changes"] if c["due"] and c["state"] == "waiting"]
    if args.json:
        print(json.dumps(rep, indent=2))
        return
    if args.due:
        logs = harness_metrics.Logs(Path(out))
        for c in rep["changes"]:
            why = c["unjudgeable"] or ("waits for its gate" if c["window"] != "manual" else
                                       "observe it by hand" if hc.computed_baseline(c, logs) is None else
                                       "the nightly judges it from the logs once there are enough")
            print(f"  {c['judge_after'][:10]} {c['id']}  {c['metric']}  {why}")
        print(f"{len(rep['changes'])} due with no verdict")
        return
    print(", ".join(f"{n} {k}" for k, n in rep["counts"].items()))
    for gulf, states in rep["by_gulf"].items():
        print(f"  {gulf}: " + ", ".join(f"{n} {k}" for k, n in states.items() if n))
    for c in rep["changes"]:
        per = f"  ${c['usd_per_unit']:.2f}/unit" if c.get("usd_per_unit") is not None else ""
        print(f"  {c['state']:12s} {c['id']}  {c['component']:12s} {c.get('gulf') or '-':14s} {c['metric']}  "
              f"spend {_usd_or_unknown(c['spend']['usd'])}{per}  {c['change'][:80]}")


def _usd_or_unknown(usd: float | None) -> str:
    return "unknown" if usd is None else f"${usd:.2f}"


def _run_shared_helpers(args: argparse.Namespace) -> None:
    from auditor.shared_helpers import report, write_report

    data = report(args.repo)
    if args.repo:
        seen = {r["repo"] for entry in data["rules"].values() for r in entry["repos"]}
        for name in sorted(set(args.repo) - seen):
            print(f"warning: {name}: no Python mirror by that name", file=sys.stderr)
    # only a full run replaces the suite-wide report
    path = None if args.repo else write_report(data, os.getenv("AI_AUDIT_OUTPUT_DIR") or "reports")
    if args.json:
        print(json.dumps(data, indent=2))
        return
    for rule, entry in data["rules"].items():
        s = entry["summary"]
        print(f"{rule}: done in {s['done']}/{s['repos']} repos, {s['copies']} copies left, {s['exempt']} exempt; "
              f"rule doesn't reach {len(s['not_reached'])}" + (f"; not scanned: {', '.join(s['not_scanned'])}"
                                                               if s["not_scanned"] else ""))
        for r in entry["repos"]:
            if not r["done"]:
                why = "not reached" if not r["reaches"] else "not scanned" if not r["scanned"] else ""
                print(f"  {r['repo']:22} {len(r['copies']):>3} copies  pin {r['pin'] or '-':14.14} {why}")
    if path:
        print(f"report: {path}")


def _run_pack_savings(*, as_json: bool, cached: bool, history: bool) -> None:
    from auditor.pack_savings import load_history, load_report, refresh

    if history:
        rows = load_history()
        if as_json:
            print(json.dumps(rows, indent=2))
            return
        if not rows:
            raise SystemExit("No pack savings history yet; run `ai-audit pack-savings` first.")
        print(f"{'measured':16} {'packs':>6} {'bundle':>7} {'session':>8} {'median':>7} {'file/brief':>10}")
        for r in rows:
            ratio = r.get("median_file_to_brief")
            print(
                f"{r['generated_at'][:16]:16} {r.get('pack_count') or 0:>6} {r['bundle_tokens']:>7} "
                f"{_pct(r.get('session_saving')):>8} {_pct(r.get('median_saving_vs_targeted')):>7} "
                f"{(f'{ratio:.1f}x' if ratio else 'n/a'):>10}"
            )
        return
    report = load_report() if cached else refresh()
    if report is None:
        raise SystemExit("No cached pack savings; run `ai-audit pack-savings` first.")
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(f"{'repo':20} {'source':>9} {'orient':>7} {'bundle':>7} {'in/cand':>8} {'targeted':>9} {'vs tgt':>7} {'vs src':>7}")
    for r in report["repos"]:
        print(
            f"{r['repo']:20} {r['source_tokens']:>9} {r['orientation_tokens']:>7} {r['bundle_tokens']:>7} "
            f"{r['specialists_in_bundle']:>3}/{r['specialist_candidates']:<4} {r['targeted_tokens']:>9} "
            f"{_pct(r['saving_vs_targeted']):>7} {_pct(r['saving_vs_source']):>7}"
        )
    s, p = report["summary"], report["per_pack"]
    print(
        f"\nmedian saving vs targeted crawl {_pct(s['median_saving_vs_targeted']).strip()} · "
        f"session (incl. orientation) {_pct(s['session_saving']).strip()} · "
        f"vs source crawl {_pct(s['saving_vs_source']).strip()}"
    )
    if p.get("packs"):
        print(
            f"per pack (n={p['packs']}): brief {p['median_brief_tokens']} vs cited file "
            f"{p['median_cited_file_tokens']} tokens, {p['median_file_to_brief']}x "
            f"(p25 {p['p25_file_to_brief']}x, p75 {p['p75_file_to_brief']}x)"
        )
    if s["repos_with_broken_imports"]:
        print("CLAUDE.md imports that don't resolve: " + ", ".join(
            f"{r['repo']} ({', '.join(r['broken_imports'])})" for r in report["repos"] if r["broken_imports"]
        ))
    print(f"({report['method']} estimate, {report['generated_at'][:16]}Z)")


def _run_bombadil(args: argparse.Namespace, cfg) -> None:
    from auditor.bombadil import ingest, mirrors_from_config

    result = ingest(
        mirrors_from_config(repos=args.repo), output_dir=cfg.output_dir, dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result["findings"]:
            print(f"{row['severity']:6}  {row['repo']:20}  {row['title']}  {row['file']}")
        if result["cleared"]:
            print(f"green, findings cleared: {', '.join(result['cleared'])}")
        for row in result["skipped"]:
            print(f"skip  {row['repo']}: {row['reason']}")
        for row in result["held"]:
            print(f"held  {row['repo']}: no new pack for {row['title']}, {row['reason']}")
        for row in result["errors"]:
            print(f"error {row['repo']}: {row['error']}")
        if result["packs"]:
            print(f"packs: {', '.join(result['packs'])}")
        elif not result["findings"] and not result["errors"]:
            print("no nightly Bombadil violations")
    if result["errors"]:
        raise SystemExit(1)


def _run_pr_intel(*, as_json: bool, cached: bool, label_p0: bool = False, dry_run: bool = False) -> None:
    from auditor.pr_intel import load_report, refresh

    if cached:
        if label_p0:
            raise SystemExit("--label-p0 needs a fresh scan; drop --cached.")
        report = load_report()
        if report is None:
            raise SystemExit("No cached PR intel; run `ai-audit pr-intel` first.")
    else:
        try:
            report = refresh(label=True if label_p0 else None, label_dry_run=dry_run)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
    if as_json:
        print(json.dumps(report, indent=2))
        return
    c = report["counts"]
    print(
        f"{c['open']} open · {c['blocked']} blocked · {c['waiting']} waiting · "
        f"{c['ready']} ready · {c['draft']} draft   ({report['generated_at'][:16]}Z)"
    )
    for cy in report.get("cycles") or []:
        print(f"  CYCLE  {' → '.join(cy['loop'])}")
        print(f"         cut: {cy['cut']['suggestion']}")
    for lp in report.get("linchpins") or []:
        if "cycle" in lp["reasons"] and "cross_repo" not in lp["reasons"]:
            continue
        print(f"  P0     {lp['ref']:26s} ({lp['kind']}) holds {', '.join(lp['repos_held'])} → {lp['next_action']}")
        for chain in lp["chains"]:
            print(f"         {' → '.join(chain)}")
    lab = report.get("labels")
    if lab:
        verb = "would " if lab["dry_run"] else ""
        print(
            f"  label {lab['label']}: {verb}add {', '.join(lab['added']) or 'none'}; "
            f"{verb}remove {', '.join(lab['removed']) or 'none'}"
        )
        for e in lab["errors"]:
            print(f"  ! label {e['ref']}: {e['error']}")
    for p in report["prs"]:
        if p["state"] in ("blocked", "waiting", "pending"):
            kinds = ", ".join(b["kind"] for b in p["blockers"] if b["kind"] != "review_required")
            print(f"  {p['state']:8s} {p['ref']:26s} [{kinds}] → {p['next_action']}")
    print("\nResolution path:")
    merges: list[str] = []
    for s in report["plan"]:
        plain = s["action"] == "Merge" and not (s["release"] or s["unblocks"] or s["after"] or s.get("p0"))
        if plain:
            merges.append(s["ref"])
            continue
        if merges:
            print(f"  · merge {len(merges)} ready: {', '.join(merges)}")
            merges = []
        note = f"  (unblocks {', '.join(s['unblocks'])})" if s["unblocks"] else ""
        if s["release"]:
            note = "  (release)" + note
        if s.get("p0"):
            note = "  [P0]" + note
        print(f"  {s['step']:>2}. {s['ref']}: {s['action']}{note}")
    if merges:
        print(f"  · merge {len(merges)} ready: {', '.join(merges)}")
    if report.get("spoken"):
        print(f"\nBriefing: {report['spoken']}")
    for e in report.get("errors") or []:
        print(f"  ! {e['repo']}: {e['error']}")



def _enforce_cli_role(cfg, token: str, role: str, action: str) -> None:
    """Role-check ``action`` against the ai-audit JWT.

    With auth_mode off (the host default: timers and agents run the CLI locally) the JWT is an
    optional narrowing check, so a missing one passes. With auth_mode on, a missing JWT must not
    pass where a low-privilege one is refused.
    """
    if token:
        enforce_role(token, role, action)
    elif cfg.auth_mode:
        raise PermissionError(f"{action} needs an {role} JWT (--auth-token or "
                              "AI_AUDIT_AUTH_TOKEN) when auth_mode is on")

def _run_ask(
    query: str,
    as_json: bool = False,
    deep: bool = False,
    iterations: int = 3,
    context_profile: str = "balanced",
    max_context_tokens: int = 2200,
    disable_compaction: bool = False,
    disable_notes: bool = False,
    enable_subagents: bool = False,
    agent_brief: bool = False,
    notes_path: str = "memory/context_notes.md",
    auth_code: str = "",
    auth_token: str = "",
) -> None:
    cfg = load_ecosystem_config()
    provided_auth = auth_code or os.getenv("AI_AUDIT_AUTH_CODE_INPUT", "")
    require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=provided_auth)
    token = auth_token or os.getenv("AI_AUDIT_AUTH_TOKEN", "")
    _enforce_cli_role(cfg, token, "analyst", "cli:ask")
    index = EmbeddingIndex(cfg.embedding_index_path)
    search = SemanticSearch(index)
    if not search.enabled:
        print("note: code search is off: the embedder is local-hash (no meaning). Configure one in "
              "config/embedder.yaml and rebuild the index to search code by meaning.", file=sys.stderr)
    engine = CopilotEngine(search=search)
    if deep:
        deep_result = engine.deep_research(query, max_iterations=max(iterations, 1))
        if as_json:
            print(json.dumps(deep_result, indent=2))
        else:
            print("Research Plan:")
            print(deep_result["plan"])
            print("\nUpdates:")
            for step in deep_result["updates"]:
                print(f"- Iteration {step['iteration']}: {step['insight']}")
            print("\nConclusion:")
            print(deep_result["conclusion"])
            if deep_result["citations"]:
                print("\nCitations:")
                for cite in deep_result["citations"][:10]:
                    print(f"- {cite}")
        return
    response = engine.ask(
        query,
        context_profile=context_profile,
        max_context_tokens=max_context_tokens,
        enable_compaction=not disable_compaction,
        enable_notes=not disable_notes,
        enable_subagents=enable_subagents,
        external_agent_brief=agent_brief,
        notes_path=notes_path,
    )

    if as_json:
        print(json.dumps(asdict(response), indent=2))
        return

    print(response.answer)
    if response.citations:
        print("\nCitations:")
        for cite in response.citations:
            print(f"- {cite}")


def _repair_gate_fields(pk: dict) -> tuple[str, str, str, str, str]:
    """The pack fields the repair autonomy gate judges: repo, finding class, severity, file and title."""
    cls = ((pk.get("governance") or {}).get("finding_class") or {})
    return (str((pk.get("repo") or {}).get("name") or ""),
            str(cls.get("id") or "") if isinstance(cls, dict) else "",
            str((pk.get("priority") or {}).get("severity") or ""),
            str((pk.get("location") or {}).get("file_path") or ""),
            str((pk.get("narrative") or {}).get("title") or ""))


def _fetch_remote_pack(audit_api_base: str, pack_id: str) -> dict:
    """The pack as rag-chat will fetch it from *audit_api_base*; refuses when it can't be read."""
    from urllib.parse import quote

    import requests as _req

    url = f"{audit_api_base.rstrip('/')}/audit/packs/{quote(pack_id, safe='')}"
    try:
        r = _req.get(url, timeout=30)
        r.raise_for_status()
        data = r.json()
    except Exception as exc:  # any failure means the gate can't compare the two copies
        raise SystemExit(f"Can't read pack {pack_id} from {audit_api_base} ({exc}): the autonomy gate can't "
                         "confirm rag-chat would run the pack it judged.") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"Pack {pack_id} from {audit_api_base} is not a JSON object.")
    return data


def _run_repair(
    repo_name: str,
    repair_diff_file: str = "",
    repair_stdin: bool = False,
    repair_compare_branch: str = "",
    mode: str = "review",
    fix_model: str = "",
    critique_model: str = "",
    adversarial_model: str = "",
    max_iterations: int = 3,
    apply: bool = False,
    validate_tests: bool = True,
    commit: bool = False,
    push: bool = False,
    base_branch: str = "",
    remote: str = "origin",
    author_name: str = "ai-code-auditor",
    author_email: str = "noreply@ai-audit.local",
    repair_api_url: str = "",
    auth_code: str = "",
    auth_token: str = "",
    pack_id: str = "",
    audit_api_base: str = "",
    rag_chat_api_key: str = "",
    override_autonomy: str = "",
    agent: str = "",
) -> None:
    """Forward a repair request to the rag-chat repair API and stream SSE output.

    Two separate credentials:
    - the ai-audit JWT (``--auth-token`` / ``AI_AUDIT_AUTH_TOKEN``) is checked locally with
      ``enforce_role`` and never leaves this process;
    - the rag-chat API key (``--rag-chat-api-key`` / ``RAG_CHAT_API_KEY``) is sent to rag-chat as
      ``Authorization: Bearer``. rag-chat requires it for write runs (``apply`` or ``git_ops``);
      read-only review/suggest runs work without it.
    """
    import sys
    import requests as _req

    cfg = load_ecosystem_config()
    provided_auth = auth_code or os.getenv("AI_AUDIT_AUTH_CODE_INPUT", "")
    require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=provided_auth)

    if not (repair_diff_file or repair_stdin or repair_compare_branch or pack_id):
        raise SystemExit("Provide one of --diff, --stdin, --compare-branch, or --pack-id.")
    if not (repo_name or pack_id):
        raise SystemExit("Provide --repo (or --pack-id to take the repo from the pack).")

    # --commit / --push only make sense when --apply is also set; without it the
    # repair API has no patch to commit and would either no-op or commit empty.
    if (commit or push) and not apply:
        raise SystemExit("--commit / --push require --apply (no patch would be written).")
    if push and not commit:
        commit = True  # documented behavior: --push implies --commit

    # Repair can apply patches, create branches, commit, and push — gate it the
    # same way as the other write-capable commands.  ``analyst`` is sufficient
    # for read-only review/suggest; write paths require ``admin``.
    write_ops = bool(apply or commit or push)
    token = auth_token or os.getenv("AI_AUDIT_AUTH_TOKEN", "")
    _enforce_cli_role(cfg, token, "admin" if write_ops else "analyst", "cli:repair")

    from auditor.rag_client import chat_url

    base_url = repair_api_url or chat_url()
    rag_key = (rag_chat_api_key or os.getenv("RAG_CHAT_API_KEY", "")).strip()
    if write_ops and not rag_key:
        raise SystemExit(
            "--apply / --commit / --push need a rag-chat API key (rag-chat rejects unauthenticated "
            "write runs with 401). Set RAG_CHAT_API_KEY in .env or pass --rag-chat-api-key. "
            f"Create a key at {base_url}/ui/api-keys (or POST {base_url}/api-keys). "
            "Read-only runs (--mode review / suggest without --apply) need no key."
        )

    pk: dict = {}
    if pack_id:
        from auditor.agent_pack import load_pack

        pk = load_pack(cfg.output_dir, pack_id) or {}
        if not pk and push:
            # rag-chat can fetch a pack this host doesn't hold (--audit-api-base), but the autonomy gate below
            # judges the pack's own class, file and title: on a missing pack it would judge blanks
            raise SystemExit(f"Pack {pack_id} not found in {cfg.output_dir}: the autonomy gate can't judge "
                             "a --push without it.")
        pack_repo = str((pk.get("repo") or {}).get("name") or "")
        if repo_name and pack_repo and repo_name != pack_repo:
            # the autonomy gate and the repair run must judge the pack's own repo
            raise SystemExit(f"--repo {repo_name} does not match {pack_id}'s repo ({pack_repo}).")
        repo_name = repo_name or pack_repo
        if push and not repo_name:
            raise SystemExit(f"Pack {pack_id} names no repo: pass --repo, so the autonomy gate judges the right one.")

    if push:
        # Trust-gated autonomy (#61): a pushed repair branch is a step towards a PR, with a pack or without
        # one (then the repo's scope with no class: pack-ai-code-auditor-cb2e33c6af).
        from auditor.autonomy import decide

        fields = _repair_gate_fields(pk)
        if pack_id and audit_api_base:
            # rag-chat fetches the pack from --audit-api-base, not from this host: the gate below judges the
            # local copy, so the pushed run must be on the same pack (pack-ai-code-auditor-0a9bba0ff5)
            remote_pack = _fetch_remote_pack(audit_api_base, pack_id)
            if _repair_gate_fields(remote_pack) != fields:
                raise SystemExit(f"Pack {pack_id} at {audit_api_base} differs from {cfg.output_dir}'s copy "
                                 "(repo, class, severity, file or title): the autonomy gate judged the local "
                                 "one, so not pushing a run on the other.")
        _, cls_id, severity, path, title = fields
        gate = decide(repo_name, cls_id, agent=agent, severity=severity,
                      paths=[path] if path else [], title=title, pack_titles=[title], output_dir=cfg.output_dir)
        if not gate.may_open_pr:
            if not override_autonomy.strip():
                raise SystemExit(f"{gate.unit} is at `report` ({gate.reason}): not pushing. "
                                 "Pass --override-autonomy REASON to push anyway.")
            print(f"autonomy override for {pack_id or repo_name} ({gate.scope}, {gate.reason}): "
                  f"{override_autonomy.strip()}", file=sys.stderr)
        if pack_id and not audit_api_base:
            # Without it rag-chat runs its own audit API's copy of the pack, which nothing here compared to the
            # one just judged.
            raise SystemExit(f"--push with --pack-id needs --audit-api-base: without it rag-chat would run its own "
                             f"copy of {pack_id}, not one checked against the copy the autonomy gate judged.")

    # Acquire diff text
    if repair_compare_branch:
        diff_text = ""  # the repair API will generate this from compare_branch
    elif repair_diff_file:
        diff_text = Path(repair_diff_file).read_text(encoding="utf-8")
    elif repair_stdin:
        diff_text = sys.stdin.read()
    else:
        diff_text = ""  # pack-only: rag-chat works from the pack's context

    git_ops = None
    if commit or push:
        git_ops = {
            "enabled": True,
            "commit": True,
            "push": push,
            "base_branch": base_branch,
            "remote": remote,
            "author_name": author_name,
            "author_email": author_email,
        }

    payload = {
        "repo": repo_name,
        "diff": diff_text,
        "compare_branch": repair_compare_branch,
        "mode": mode,
        "fix_model": fix_model,
        "critique_model": critique_model,
        "adversarial_model": adversarial_model,
        "max_iterations": max_iterations,
        "apply": apply,
        "validate_tests": validate_tests,
        **({"git_ops": git_ops} if git_ops else {}),
        **({"pack_id": pack_id} if pack_id else {}),
        **({"audit_api_base": audit_api_base} if pack_id and audit_api_base else {}),
    }

    # Only the rag-chat key goes over the wire; the ai-audit JWT is not a rag-chat credential.
    from auditor import http_credential

    try:
        headers = http_credential.with_bearer(f"{base_url}/api/repair/run", rag_key, what="RAG_CHAT_API_KEY")
    except http_credential.CredentialRefused as exc:
        raise SystemExit(f"repair not run: {exc}") from exc
    # A run that fails after the stream opened only says so in its events, so the exit status is read from them
    failures: list[str] = []
    finished = False
    try:
        with _req.post(
            f"{base_url}/api/repair/run",
            json=payload,
            headers=headers,
            stream=True,
            # connect timeout only: a repair iteration (fix, critique, adversarial, tests) can go
            # silent on the stream for longer than any fixed read timeout
            timeout=(30, None),
        ) as resp:
            if resp.status_code in (401, 403):
                detail = ""
                try:
                    detail = str(resp.json().get("detail", ""))
                except ValueError:
                    pass
                hint = (
                    "check that RAG_CHAT_API_KEY / --rag-chat-api-key is a valid rag-chat API key"
                    if rag_key else
                    "this run needs a rag-chat API key: set RAG_CHAT_API_KEY or pass --rag-chat-api-key"
                )
                raise SystemExit(
                    f"rag-chat refused the repair run ({resp.status_code}"
                    f"{': ' + detail if detail else ''}); {hint}."
                )
            if resp.status_code == 422:
                detail = ""
                try:
                    detail = str(resp.json().get("detail", ""))
                except ValueError:
                    pass
                hint = (
                    " Drop --audit-api-base to use rag-chat's configured audit API, or add that "
                    "host:port to AUDIT_API_ALLOWED_HOSTS in rag-chat's .env."
                    if "audit_api" in detail else ""
                )
                raise SystemExit(f"rag-chat rejected the repair request (422: {detail or 'invalid request'}).{hint}")
            resp.raise_for_status()
            event_name = ""
            for line in resp.iter_lines(decode_unicode=True):
                if not line:
                    event_name = ""  # a blank line ends the SSE event; its name doesn't carry over
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                    print(f"\n[{event_name}]")
                elif line.startswith("data:"):
                    try:
                        data = json.loads(line[5:].strip())
                        if not isinstance(data, dict):
                            print(line)
                            continue
                        if event_name == "pack_loaded":
                            print(f"  Pack:          {data.get('pack_id')} — {data.get('title')}")
                            print(f"  Repo:          {data.get('repo')}")
                        elif event_name == "warning":
                            print(f"  Warning: {data.get('message')}")
                        elif "fixer_response" in data:
                            it = data.get("iteration", "?")
                            print(f"  Iteration {it} — patch extracted: {bool(data.get('patch'))}")
                            v = data.get("validation_passed")
                            if v is not None:
                                print(f"  Static audit:  {'PASS' if v else 'FAIL'}")
                                if not v and data.get("validation_errors"):
                                    for e in data["validation_errors"][:5]:
                                        print(f"    {e}")
                            tv = data.get("test_validation_passed")
                            if tv is not None:
                                print(f"  Test suite:    {'PASS' if tv else 'FAIL'}")
                                if not tv and data.get("test_validation_errors"):
                                    for e in data["test_validation_errors"][:10]:
                                        print(f"    {e}")
                        elif "final_patch" in data:
                            finished = True
                            if apply and not data.get("applied"):
                                failures.append("the patch was not applied")
                            elif commit and not data.get("commit_sha"):
                                failures.append("nothing was committed")
                            if data.get("git_error"):
                                failures.append(str(data["git_error"]))
                            if data.get("error"):
                                print(f"  Error:         {data['error']}")
                                failures.append(str(data["error"]))
                            print(f"  Applied:       {data.get('applied')}")
                            if data.get("branch"):
                                print(f"  Branch:        {data['branch']}")
                            if data.get("commit_sha"):
                                print(f"  Commit:        {data['commit_sha'][:12]}")
                            if data.get("push_url"):
                                print(f"  Pushed to:     {data['push_url']}")
                            if data.get("git_error"):
                                print(f"  Git warning:   {data['git_error']}")
                            if data.get("final_patch"):
                                print("\n--- Final patch ---")
                                print(data["final_patch"][:4000])
                        elif "message" in data:
                            print(f"  Error: {data['message']}")
                            failures.append(str(data["message"]))
                    except json.JSONDecodeError:
                        print(line)
    except _req.exceptions.ConnectionError as exc:
        raise SystemExit(f"Could not connect to repair API at {base_url}. Is rag-chat running?") from exc
    except _req.exceptions.RequestException as exc:
        raise SystemExit(f"The repair stream from {base_url} broke off ({type(exc).__name__}: {exc}). "
                         "The remote run may still be in progress: check rag-chat before retrying.") from exc
    if not finished:
        failures.append("the stream ended without a final result (check rag-chat before retrying)")
    if failures:
        raise SystemExit(f"Repair failed: {'; '.join(failures)}")


def _run_diff_audit(
    repo_name: str,
    diff_file: str = "",
    use_stdin: bool = False,
    compare_branch: str = "",
    as_json: bool = False,
    auth_code: str = "",
    auth_token: str = "",
) -> None:
    import sys

    from auditor.diff_auditor import get_diff_from_branch, run_diff_audit
    from auditor.repo_resolver import resolve_repo_path

    cfg = load_ecosystem_config()
    provided_auth = auth_code or os.getenv("AI_AUDIT_AUTH_CODE_INPUT", "")
    require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=provided_auth)
    token = auth_token or os.getenv("AI_AUDIT_AUTH_TOKEN", "")
    _enforce_cli_role(cfg, token, "analyst", "cli:diff-audit")

    repo = next((r for r in cfg.repos if r.name == repo_name), None)
    if repo is None:
        raise SystemExit(f"Repo {repo_name!r} not found in ecosystem config.")

    if compare_branch:
        repo_path = resolve_repo_path(repo)
        diff_text = get_diff_from_branch(repo_path, compare_branch)
    elif diff_file:
        diff_text = Path(diff_file).read_text(encoding="utf-8")
    elif use_stdin:
        diff_text = sys.stdin.read()
    else:
        raise SystemExit("Provide one of --diff, --stdin or --compare-branch.")

    if not diff_text.strip():
        print("No diff content — nothing to audit.")
        return

    result = run_diff_audit(repo, diff_text)

    if as_json:
        print(json.dumps({
            "repo": result.repo,
            "files_changed": len(result.impact.directly_changed),
            "files_affected": len(result.impact.transitively_affected),
            "units_analyzed": len(result.units_analyzed),
            "findings": [asdict(f) for f in result.findings],
            "generated_at": result.generated_at,
        }, indent=2))
        return

    print(f"Repo:                    {result.repo}")
    print(f"Files changed:           {len(result.impact.directly_changed)}")
    print(f"Files transitively hit:  {len(result.impact.transitively_affected)}")
    print(f"Units analyzed:          {len(result.units_analyzed)}")
    print(f"Findings:                {len(result.findings)}")
    if result.findings:
        print()
        for f in result.findings:
            print(f"  [{f.severity}] {f.file_path}:{f.line}  {f.title}")
            if f.description:
                print(f"    {f.description[:120]}")


def _post_merge_refresh(api_base: str, payload: dict, *, job: bool = False, auth_code: str = "",
                        auth_token: str = "") -> dict:
    """POST a merge-refresh request to the audit API ``/audit/merge`` endpoint, with the host jobs' token when
    *job* (merge-poll's timer, #310), else the shared one (a person's ``merge-refresh``).

    *auth_code* and *auth_token* are the auth code and admin JWT the CLI accepted: the API checks auth again, and
    takes them where neither token is set or it doesn't know the one sent.

    Raises ``urllib.error.HTTPError`` / ``URLError`` on failure.
    """
    base = (
        api_base
        or os.getenv("AI_AUDIT_PUBLIC_BASE_URL")
        or "http://127.0.0.1:8765"
    ).rstrip("/")
    from auditor import action_log
    from auditor.agent_tokens import job_token

    headers = {"Content-Type": "application/json", **action_log.origin_headers("cli")}
    # merge-poll's timer: the host jobs' token (#310); a person's merge-refresh: the shared one, as before
    tok = job_token() if job else os.getenv("AI_AUDIT_API_TOKEN", "").strip()
    from auditor import http_credential, http_open

    # Each goes to the API only (https, this machine or a listed host), and on a redirect only to the same origin.
    req = http_credential.request(
        f"{base}/audit/merge",
        credentials=(("X-API-Token", tok), ("X-Auth-Code", auth_code)),
        bearer=auth_token,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
        what="the audit API token",
    )

    # the base comes from a flag or the environment: http_open refuses file:/ftp:/data: URLs
    max_bytes = 10 * 1024 * 1024
    with http_open.urlopen(req, timeout=30) as resp:
        raw = resp.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"/audit/merge response exceeded {max_bytes} bytes")
    return json.loads(raw.decode("utf-8"))


def _budget(args: argparse.Namespace) -> None:
    from auditor.spend_ledger import get_ledger

    ledger = get_ledger()
    if args.record is not None:
        ledger.record_manual(args.lane, args.record, args.note)
    from auditor import provider_credit, provider_spend

    summary = ledger.summary()
    accounts = provider_credit.accounts(ledger)
    by_provider = provider_spend.provider_spend(ledger)
    if args.json:
        print(json.dumps({**summary, "accounts": accounts, "spend_by_provider": by_provider}, indent=2))
        return
    from auditor import limits

    print(f"Caps from {limits.source()}")
    cap = summary["total_cap"]
    print(f"Budget month from {summary['month_start']}: ${summary['total_spent']:.2f} spent"
          + (f" of ${cap:.2f} (${cap - summary['total_spent']:.2f} left)" if cap is not None else ""))
    for lane, info in summary["lanes"].items():
        lane_cap = f"${info['cap']:.2f}" if info["cap"] is not None else "no cap"
        left = f"${info['remaining']:.2f}" if info["remaining"] is not None else "unlimited"
        print(f"  {lane:12s} ${info['spent']:8.2f}  cap {lane_cap:>8s}  left {left}")
    if "profile_cap" in summary:
        pc = summary["profile_cap"]
        print(f"Profile {summary['profile']}: ${pc['spent']:.2f} of ${pc['cap']:.2f} (${pc['remaining']:.2f} left); "
              "lanes below are this profile's")
    others = {k: v for k, v in summary.get("by_profile", {}).items() if k != "default"}
    if others:
        print("By profile: " + ", ".join(f"{k} ${v:.2f}" for k, v in sorted(summary["by_profile"].items())))
    print("Providers (credit = the latest reading, ai-audit credit set, minus spend recorded since):")
    for a in accounts:
        print(provider_credit.line(a))
    for line in provider_spend.lines(by_provider):
        print(line)
    if summary["by_model"]:
        print("By lane/model:")
        for r in summary["by_model"]:
            print(f"  {r['lane']:12s} {r['model']:20s} {r['calls']:6d} calls  "
                  f"{r['input_tokens'] or 0:>11,} in  {r['output_tokens'] or 0:>10,} out  "
                  f"{r['cache_write'] or 0:>11,} cache-w  {r['cache_read'] or 0:>12,} cache-r  "
                  f"hit {_pct(r['cache_hit_rate'])}  ${r['cost']:.2f}")


def _credit(args: argparse.Namespace) -> None:
    from auditor import provider_credit

    if args.credit_command == "set":
        try:
            a = provider_credit.record(args.provider, args.usd, args.note)
        except ValueError as exc:
            raise SystemExit(f"credit set: {exc}") from exc
        print(provider_credit.line(a).strip())
        return
    for a in provider_credit.accounts():
        print(provider_credit.line(a))


def _provider_usage(args: argparse.Namespace) -> None:
    from argus_cortex.wire import VersionError

    from auditor import tally_client

    if args.provider_usage_command == "show":
        rep = tally_client.google_usage()
        print(json.dumps(rep, indent=2) if args.json else "\n".join(tally_client.google_lines(rep)))
        return
    if args.provider_usage_command == "reading":
        try:
            rep = tally_client.record_window_reading(
                args.provider, args.window, args.used_pct, args.resets_at,
                group=args.group, note=args.note,
            )
        except (ValueError, TypeError, OSError, VersionError) as exc:
            raise SystemExit(f"provider-usage reading: {exc}") from exc
        print(json.dumps(rep, indent=2) if getattr(args, "json", False) else "\n".join(tally_client.window_lines(rep)))
        return
    if args.provider_usage_command == "windows":
        rep = tally_client.plan_windows()
        print(json.dumps(rep, indent=2) if args.json else "\n".join(tally_client.window_lines(rep)))
        return
    try:
        done = tally_client.sync(args.source, force=args.force)
    except (ValueError, TypeError, OSError, VersionError) as exc:
        raise SystemExit(f"provider-usage sync: {exc}") from exc
    for source, r in done.items():
        print(f"{source}: {r['status'].replace('_', ' ')}" + (f" ({r['detail']})" if r["detail"] else ""))
    if any(r["status"] == "error" for r in done.values()):
        raise SystemExit(1)


def _session_usage(args: argparse.Namespace, output_dir: str) -> None:
    from auditor import session_usage

    try:
        rep = session_usage.collect(output_dir, dry_run=args.dry_run)
    except session_usage.CollectError as exc:
        raise SystemExit(f"session-usage collect: {exc}") from exc
    print(json.dumps(rep, indent=2) if args.json else "\n".join(session_usage.lines(rep)))
    if not rep["ok"]:
        raise SystemExit(1)


def _pct(rate: float | None) -> str:
    return "   -" if rate is None else f"{rate:4.0%}"


def _run_profile(args: argparse.Namespace) -> None:
    from auditor import profile

    if args.profile_command == "schedule":
        clashes = profile.schedule_conflicts(args.at)
        for c in clashes:
            print(f"overlaps {c}")
        if clashes:
            raise SystemExit(1)
        print(f"{args.at} is clear of every busy window (a run is assumed to take {profile.PROFILE_RUN_MIN} min)")
        return
    p = profile.active()
    if p is None:
        raise SystemExit("no profile selected: ai-audit --profile <name|dir> profile show")
    print(json.dumps(profile.describe(p), indent=2))


def _person_here() -> str:
    """Who runs this command, as a person's close or reopening names them: "" in an agent's session."""
    import getpass

    if os.getenv("AI_AUDIT_AGENT_TOKEN"):
        return ""
    try:
        return f"cli:{getpass.getuser()}"
    except (OSError, KeyError, ImportError):  # a container's user with no account entry
        return "cli:unknown"


def _run_approve_extraction(args: argparse.Namespace, cfg) -> None:
    from auditor import extraction
    from auditor.repo_resolver import resolve_repo_path
    from conductor.publish import public_base_url

    out = extraction.decide(cfg.output_dir, args.candidate_id, "dismissed" if args.dismiss else "approved",
                            target_repo=args.target_repo, target_module=args.target_module, units=args.unit,
                            note=args.note, repo_paths={r.name: resolve_repo_path(r) for r in cfg.repos},
                            public_base_url=public_base_url(), person=_person_here())
    if out is None:
        raise SystemExit(f"Candidate id not found: {args.candidate_id}")
    print(json.dumps(out, indent=2))


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    if action := _person_only_action(args):
        _refuse_agent_session(action)
    if args.profile:
        from auditor import profile

        # select_from_argv already set it, before the imports above; anything else is a flag argparse moved
        if os.environ.get(profile.PROFILE_ENV) != str(profile.resolve_dir(args.profile)):
            raise SystemExit("--profile must come before the command (ai-audit --profile NAME repo-run)")
    if args.command == "profile":
        _run_profile(args)
        return
    from auditor import profile as _profile
    from auditor.db import normalized_database_url

    _profile.check_db_bound(normalized_database_url)
    if args.command in {"ecosystem-run", "wiki", "shared-helpers"}:
        _profile.refuse(f"ai-audit {args.command}")
    cfg = load_ecosystem_config()
    provided_auth = getattr(args, "auth_code", "") or os.getenv("AI_AUDIT_AUTH_CODE_INPUT", "")
    require_auth(cfg.auth_mode, cfg.auth_code_env, provided_code=provided_auth)
    token = getattr(args, "auth_token", "") or os.getenv("AI_AUDIT_AUTH_TOKEN", "")
    # Every person-only action (PERSON_ONLY) needs the admin login, as its API route refuses every agent token.
    # merge-refresh / merge-poll fetch dev, move dev-tip baselines and force re-audits, and
    # `autonomy --refresh` (and `trust recompute`, which runs it) rewrites the autonomy state and `autonomy suspend`
    # flips the kill switch: the same admin gate as the runs (listing suspensions only reads)
    if _person_only_action(args) or args.command in {
            "repo-run", "ecosystem-run", "rest-run", "hunt-weekly", "merge-refresh", "merge-poll",
            "bombadil"} or (
            args.command == "autonomy" and (getattr(args, "refresh", False)
                                            or getattr(args, "action", None) == "suspend")) or (
            args.command == "trust" and getattr(args, "view", None) == "recompute") or (
            args.command == "tag" and getattr(args, "action", None) in {"run", "nightly"}
            and not getattr(args, "dry_run", False)):
        _enforce_cli_role(cfg, token, "admin", f"cli:{args.command}")
    if args.command == "budget":
        _budget(args)
        return
    if args.command == "credit":
        _credit(args)
        return
    if args.command == "provider-usage":
        _provider_usage(args)
        return
    if args.command == "session-usage":
        _session_usage(args, cfg.output_dir)
        return
    if args.command in {"repo-run", "ecosystem-run"}:
        # The pipeline re-checks auth from the env: hand it the code and JWT accepted above (flags included)
        if provided_auth:
            os.environ["AI_AUDIT_AUTH_CODE_INPUT"] = provided_auth
        if token:
            os.environ["AI_AUDIT_AUTH_TOKEN"] = token
    if args.command == "repo-run":
        review_plan = _batch_review_plan(args) if args.batch or args.estimate else None
        if args.model:
            os.environ["AI_AUDIT_LLM_MODEL"] = args.model
        if args.effort:
            os.environ["AI_AUDIT_LLM_EFFORT"] = args.effort
        if args.batch:
            os.environ["AI_AUDIT_LLM_BATCH"] = "1"
            os.environ["AI_AUDIT_SPEND_LANE"] = "audit_batch"
        if args.estimate:
            from auditor.batch_review import prefetch_reviews

            stats = prefetch_reviews(cfg.repos, dry_run=True, plan=review_plan)
            print(json.dumps({"runs": str(review_plan or ""), **stats.__dict__}, indent=2, default=str))
            return
        if args.sync_mirrors:
            from conductor.mirrors import sync_mirrors

            for r in sync_mirrors():
                print(f"mirror {r.name}: {'ok' if r.ok else 'FAILED'} {r.action} {r.branch or ''} {r.error}".rstrip())
        run_repo_audit(**({"review_plan": review_plan} if review_plan else {}))
    elif args.command == "ecosystem-run":
        run_ecosystem_audit()
    elif args.command == "rest-run":
        from pipelines.rest_session import run as run_rest

        result = run_rest(
            dry_run=bool(args.dry_run),
            force=bool(args.force),
            no_webhook=bool(args.no_webhook),
            no_rag=bool(args.no_rag),
            draft_prs=bool(args.draft_prs),
            no_pr_review=bool(args.no_pr_review),
        )
        print(json.dumps({
            "run_id": (result.get("status") or {}).get("run_id"),
            "event_id": (result.get("status") or {}).get("event_id"),
            "severity": (result.get("status") or {}).get("severity"),
            "requires_ack": (result.get("status") or {}).get("requires_ack"),
            "latest_url": (result.get("status") or {}).get("latest_url"),
            "webhook": result.get("webhook"),
            "webhooks": result.get("webhooks"),
            "agent_packs": result.get("agent_packs"),
        }, indent=2))
    elif args.command == "hunt-weekly":
        from conductor.weekly_hunt import run_weekly

        print(json.dumps(run_weekly(dry_run=bool(args.dry_run), repos=args.repos, days=args.days), indent=2))
    elif args.command == "packs":
        from auditor.agent_pack import index_path, list_packs, load_pack, rebuild_index
        from conductor.publish import public_base_url

        cfg = load_ecosystem_config()
        out = cfg.output_dir
        # Reads (bundle, brief, list) and dry runs need no role; anything that writes packs is admin.
        if args.guard or args.exempt or args.set_status or args.reindex or (
                (args.classes or args.class_recheck or args.classify or args.gc or args.dedupe) and not args.dry_run) or (
                args.link_duplicates and args.apply):
            _enforce_cli_role(cfg, token, "admin", "cli:packs")
        if args.bundle:
            from auditor import agent_tokens, clear_packs, pack_feedback, pr_cap, untrusted
            from auditor.agent_pack import BUNDLE_STATUSES, build_pack_bundle
            from conductor.publish import agent_api_base

            if not args.repo:
                raise SystemExit("--bundle requires --repo NAME (exact repo name)")
            try:
                grant = agent_tokens.resolve(os.getenv(agent_tokens.ENV_VAR, ""))
            except agent_tokens.TokenRefused:  # as the route's: it changes only what the answer offers
                grant = None
            gate, capped = pr_cap.for_bundle(out, args.repo.strip(), grant.agent if grant else "")
            bundle = build_pack_bundle(
                out,
                repo=args.repo,
                token_budget=args.token_budget,
                q=args.q,
                limit_specialists=args.limit_specialists,
                status=args.status or ",".join(BUNDLE_STATUSES),
                public_base_url=public_base_url(),
                refused=lambda pid: pack_feedback.refused(out, pid) is not None,
                reserved=lambda ids: clear_packs.reserved_reasons(out, ids),
                capped=capped,
            )
            bundle = pr_cap.lead_bundle(gate, bundle, agent_api_base())
            if args.json:
                print(json.dumps(untrusted.bundle(bundle), indent=2))
            else:
                print(bundle["briefs_markdown"])
                print(
                    f"\n--- bundle repo={bundle['repo']} specialists={len(bundle['specialists'])} "
                    f"~{bundle['approx_tokens']}/{bundle['token_budget']} tokens "
                    f"truncated={bundle['truncated']} refused={bundle['refused']} — GET {bundle['discovery']['bundle']}"
                )
        elif args.guard:
            from auditor import class_packs

            if not (args.pack_id and args.repo):
                raise SystemExit("--guard needs --id <class pack> and --repo")
            rec = class_packs.record_guard(out, args.pack_id, repo=args.repo, commit=args.commit,
                                           proof_test=args.proof_test, fixtures=args.fixture,
                                           public_base_url=public_base_url(), rule=args.rule)
            print(json.dumps(rec, indent=2))
        elif args.exempt:
            from auditor import class_packs

            if not (args.pack_id and args.repo and args.note.strip()):
                raise SystemExit("--exempt needs --id <class pack>, --repo and --note <reason>")
            cov = class_packs.record_exemption(out, args.pack_id, repo=args.repo, reason=args.note,
                                               public_base_url=public_base_url())
            print(json.dumps(cov, indent=2) if args.json else class_packs.coverage_line(cov))
        elif args.class_recheck:
            from auditor import class_packs

            rep = class_packs.recheck_resolved(out, dry_run=args.dry_run, public_base_url=public_base_url())
            if args.json:
                print(json.dumps(rep, indent=2))
            else:
                verb = "would reopen" if args.dry_run else "reopened"
                for r in rep["reopen"]:
                    print(f"{verb} {r['pack']}: {r['covered']} of {r['total']} repos covered, {r['open_findings']} open "
                          f"findings; remaining: {', '.join(r['remaining']) or '-'}{' (' + r['skipped'] + ')' if r.get('skipped') else ''}")
                for r in rep["kept_override"]:
                    print(f"kept {r['pack']} (a person's override): {r['covered']} of {r['total']} repos covered")
                print(f"{len(rep['reopen'])} {verb}, {len(rep['kept_override'])} kept by override, "
                      f"{len(rep['covered'])} covered")
        elif args.classes:
            from auditor import class_packs

            rep = class_packs.run(out, dry_run=args.dry_run, public_base_url=public_base_url())
            if args.json:
                print(json.dumps(rep, indent=2))
            else:
                if rep.get("emit"):
                    e = rep["emit"]
                    print(f"class packs: {', '.join(e['class_packs']) or 'none'} "
                          f"({e['linked']} children linked, {e['unlinked']} unlinked)")
                for p in rep["proofs"]:
                    print(f"proof {p['pack']} {p['repo']}: {p['status']} ({p['note']})")
                verb = "would close" if args.dry_run else "closed"
                for c in rep["closed"]:
                    print(f"{verb} {c['pack']} ({c['repo']}): {c['reason']}")
                for c in rep["exceptions"]:
                    print(f"exception {c['pack']} ({c['repo']}): {c['reason']}")
                print(f"{len(rep['closed'])} {verb}, {len(rep['exceptions'])} exceptions, {rep['waiting']} waiting")
        elif args.classify:
            from auditor import pack_classes

            rep = pack_classes.run(out, dry_run=args.dry_run, public_base_url=public_base_url())
            if args.json or "skipped" in rep:
                print(json.dumps(rep, indent=2))
            elif args.dry_run:
                print(f"{rep['to_classify']} of {rep['packs']} finding packs to classify, estimated ${rep['est_usd']:.2f}")
            else:
                print(f"classified {rep['classified_now']} packs for ${rep['cost_usd']:.4f}; {rep['with_class']} of "
                      f"{rep['packs']} carry a class ({rep['written']} written, {rep['removed']} removed)")
                for cls, n in sorted(rep["by_class"].items(), key=lambda kv: -kv[1]):
                    print(f"  {cls:<24} {n}")
        elif args.gc:
            from auditor import pack_gc

            rep = pack_gc.run(out, dry_run=args.dry_run, force=args.force, repo=args.repo or "",
                              public_base_url=public_base_url())
            if args.json:
                print(json.dumps(rep, indent=2))
            else:
                for c in rep["closures"]:
                    print(f"{c['pack_id']}  {c['rule']:<20} {c['repo']}:{c['path']}  {c['title'][:70]}\n    {c['reason']}")
                for r, why in {**rep["skipped"], **rep["held"]}.items():
                    print(f"held {r}: {why}")
                verb = "would close" if args.dry_run else "closed"
                rules = ", ".join(f"{k} {v}" for k, v in sorted(rep["by_rule"].items()))
                print(f"{verb} {rep['planned'] if args.dry_run else rep['closed']} of {rep['open_considered']} open and "
                      f"{rep['wontfix_considered']} wontfix finding packs as obsolete ({rules or 'none'})")
        elif args.link_duplicates:
            from auditor.agent_pack import link_duplicate_notes

            rep = link_duplicate_notes(out, apply=args.apply, public_base_url=public_base_url())
            if args.json:
                print(json.dumps(rep, indent=2))
            else:
                for reason, rows in rep["skipped_detail"].items():
                    for r in rows:
                        print(f"skip {r['id']} ({reason}): {r['why']}")
                statuses = ", ".join(f"{k} {v}" for k, v in rep["keeper_status"].items()) or "none"
                verb = "linked" if args.apply else "would link"
                print(f"{verb} {rep['linked'] if args.apply else rep['planned']} wontfix pack(s) to their keeper "
                      f"(keepers: {statuses}); {rep['keeper_closed']} have a resolved or obsolete keeper, which "
                      f"pack GC's keeper_closed then closes; skipped {sum(rep['skipped'].values())}")
        elif args.dedupe:
            from auditor.agent_pack import dedupe_packs

            dupes = dedupe_packs(out, dry_run=args.dry_run, public_base_url=public_base_url())
            if args.json:
                print(json.dumps({"dry_run": args.dry_run, "duplicates": dupes}, indent=2))
            else:
                for d in dupes:
                    print(f"{d['id']} → duplicate of {d['duplicate_of']} ({d['keeper_status']}): {d['title']}")
                verb = "would close" if args.dry_run else "closed"
                print(f"{verb} {len(dupes)} duplicate pack(s) as wontfix")
        elif args.set_status:
            from auditor.agent_pack import refresh_pack_rag
            from auditor.proposal_approval import NotApproved, set_status

            if not args.pack_id:
                raise SystemExit("--set-status requires --id PACK_ID")
            from auditor.agent_pack import (
                BulkWontfixRefused,
                DirectResolveRefused,
                DuplicateKeeperRefused,
                PersonClosed,
            )

            try:
                updated = set_status(
                    out,
                    args.pack_id,
                    args.set_status,
                    args.note,
                    public_base_url=public_base_url(),
                    override_reason=args.override_reason,
                    person=_person_here(),
                )
            except (PersonClosed, NotApproved, DirectResolveRefused, BulkWontfixRefused, DuplicateKeeperRefused) as exc:
                raise SystemExit(str(exc)) from exc
            if updated is None:
                raise SystemExit(f"Pack not found: {args.pack_id}")
            refresh_pack_rag(out, updated)
            print(json.dumps({"id": args.pack_id, "status": updated["status"]}, indent=2))
        elif args.pack_id:
            data = load_pack(out, args.pack_id)
            if data is None:
                raise SystemExit(f"Pack not found: {args.pack_id}")
            if args.brief:
                from auditor.agent_pack import AgentCodingPack

                pack = AgentCodingPack.from_dict(data, fallback_id=args.pack_id)
                print(pack.to_brief_md())
            elif args.json:
                print(json.dumps(data, indent=2))
            else:
                print(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        else:
            # The index is kept in step by every write; list_packs rebuilds a missing or unreadable one. Re-reading
            # every pack here cost 30 s a listing at 19,500 packs, so that is --reindex's, for files edited by hand.
            if args.reindex or not index_path(out).exists():
                rebuild_index(out, public_base_url=public_base_url())
            entries = list_packs(
                out,
                repo=args.repo,
                severity=args.severity,
                kind=args.kind,
                layer=getattr(args, "layer", "") or "",
                q=args.q,
                run_id=args.run_id,
                status=args.status,
                limit=args.limit,
            )
            payload = {
                "count": len(entries),
                "packs": entries,
                "list_url": f"{public_base_url()}/audit/packs",
                "bundle_url": f"{public_base_url()}/audit/packs/bundle?repo=<name>",
                "world_model_url": f"{public_base_url()}/audit/packs?kind=world_model",
            }
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                for e in entries:
                    print(
                        f"{e.get('layer', '?'):11} {e.get('kind', '?'):14} "
                        f"{e.get('severity', '?'):8}  {e.get('repo', ''):20}  "
                        f"{e.get('id', '')}  {e.get('title', '')[:50]}"
                    )
                print(f"\n{len(entries)} packs — GET {payload['list_url']}")
                print(f"World model — GET {payload['world_model_url']}")
    elif args.command == "ask":
        _run_ask(
            args.query,
            as_json=args.json,
            deep=args.deep,
            iterations=args.iterations,
            context_profile=args.context_profile,
            max_context_tokens=args.max_context_tokens,
            disable_compaction=args.disable_compaction,
            disable_notes=args.disable_notes,
            enable_subagents=args.enable_subagents,
            agent_brief=args.agent_brief,
            notes_path=args.notes_path or os.getenv("AI_AUDIT_CONTEXT_NOTES_PATH") or "memory/context_notes.md",
            auth_code=args.auth_code,
            auth_token=args.auth_token,
        )
    elif args.command == "search":
        _run_search(args)
    elif args.command == "qa-benchmark":
        _enforce_cli_role(cfg, token, "analyst", "cli:qa-benchmark")
        result = run_benchmark(args.dataset)
        if args.json:
            print(json.dumps(asdict(result), indent=2))
        else:
            print(f"Precision: {result.precision:.3f}")
            print(f"Recall: {result.recall:.3f}")
            print(f"Total queries: {result.total_queries}")
    elif args.command == "repair":
        _run_repair(
            repo_name=args.repo,
            repair_diff_file=args.repair_diff_file or "",
            repair_stdin=args.repair_stdin,
            repair_compare_branch=args.repair_compare_branch or "",
            mode=args.mode,
            fix_model=args.fix_model,
            critique_model=args.critique_model,
            adversarial_model=args.adversarial_model,
            max_iterations=args.max_iterations,
            apply=args.apply,
            validate_tests=args.validate_tests,
            commit=args.commit,
            push=args.push,
            base_branch=args.base_branch,
            remote=args.remote,
            author_name=args.author_name,
            author_email=args.author_email,
            repair_api_url=args.repair_api_url,
            auth_code=args.auth_code,
            auth_token=args.auth_token,
            pack_id=args.repair_pack_id,
            audit_api_base=args.repair_audit_api_base,
            rag_chat_api_key=args.rag_chat_api_key,
            override_autonomy=args.override_autonomy,
            agent=args.agent,
        )
    elif args.command == "merge-refresh":
        from auditor.merge_hook import MergeEvent, get_scheduler, refresh_and_record

        if args.schedule and args.now:
            raise SystemExit("Use only one of --schedule or --now")
        if args.schedule:
            import urllib.error

            from auditor import http_credential

            try:
                body = _post_merge_refresh(
                    args.api_base,
                    {
                        "repo": args.repo,
                        "before": args.before,
                        "after": args.after,
                        "force": False,
                        "sync_mirror": not args.no_sync,
                    },
                    auth_code=provided_auth,
                    auth_token=token,
                )
            except urllib.error.HTTPError as exc:
                raise SystemExit(f"schedule failed: {exc.code} {exc.read().decode('utf-8', 'replace')}") from exc
            except urllib.error.URLError as exc:
                raise SystemExit(f"schedule failed: audit API unreachable ({exc.reason})") from exc
            except http_credential.CredentialRefused as exc:  # a plain-http base: nothing was sent
                raise SystemExit(f"schedule failed: {exc}") from exc
            print(json.dumps(body) if args.json else json.dumps(body, indent=2))
        elif args.now:
            from auditor import pack_gc

            # Through the retry state (#288): starts at the last audited merge, and a failure stays pending.
            result = refresh_and_record(
                MergeEvent(
                    repo=args.repo,
                    before=args.before,
                    after=args.after,
                    source="cli",
                    force=True,
                ),
                sync_mirror=not args.no_sync,
                ingest_rag=False if args.no_rag else None,
                after_audit=pack_gc.after_merge,
            )
            print(json.dumps(result, indent=2))
        else:
            # Default: enqueue into this process's debounced scheduler and wait for
            # it to drain — its timer/worker are daemon threads that die on exit.
            from auditor import pack_gc

            sched = get_scheduler()
            sched.after_audit = pack_gc.after_merge
            queued = sched.enqueue(
                MergeEvent(
                    repo=args.repo,
                    before=args.before,
                    after=args.after,
                    source="cli",
                    force=False,
                    sync_mirror=not args.no_sync,
                )
            )
            print(json.dumps(queued, indent=2))
            if queued.get("accepted"):
                sched.wait_idle()
                print(json.dumps(sched.status().get("recent") or [], indent=2))
    elif args.command == "merge-poll":
        from auditor.merge_hook import get_scheduler
        from auditor.merge_poll import poll_dev_tips

        if args.schedule and args.local:
            raise SystemExit("Use only one of --schedule or --local")
        # --schedule: detect changes here, POST each into audit-api worker.
        # --local / default: enqueue into this process and wait for it to drain.
        dispatch = None
        if not args.schedule:  # this process's worker closes the packs a merge made obsolete, as the API's does
            from auditor import pack_gc

            get_scheduler().after_audit = pack_gc.after_merge
        else:
            def dispatch(event):  # closure over args.api_base and the accepted login
                return _post_merge_refresh(
                    args.api_base,
                    {
                        "repo": event.repo,
                        "before": event.before,
                        "after": event.after,
                        "force": True,
                        "sync_mirror": True,
                    },
                    job=True,
                    auth_code=provided_auth,
                    auth_token=token,
                )

        polled = poll_dev_tips(
            enqueue=not args.baseline_only,
            baseline_only=bool(args.baseline_only),
            force_queue=True,
            dispatch=dispatch,
        )
        # Retries of unaudited merges run in this process's worker too: a daemon thread that dies with it.
        if not args.schedule and (polled.queued or polled.retried):
            get_scheduler().wait_idle()
        out = polled.to_dict()
        if not args.no_pr_intel:
            out["pr_intel"] = _refresh_pr_intel_quietly()
        print(json.dumps(out, indent=2))
        if polled.refused:
            repos = ", ".join(r["repo"] for r in polled.refused)
            why = f"{len(polled.refused)} merge refresh(es) not sent ({repos}): {polled.refused[0]['error']}"
            if not (polled.queued or polled.retried):  # exit 1: the timer's job reads as failed, not as a quiet hour
                raise SystemExit(f"merge-poll: {why}")
            print(f"merge-poll: {why}", file=sys.stderr)
    elif args.command == "pr-intel":
        _run_pr_intel(as_json=args.json, cached=args.cached, label_p0=args.label_p0, dry_run=args.dry_run)
    elif args.command == "bombadil":
        _run_bombadil(args, cfg)
    elif args.command == "eval":
        _run_eval_classes(args) if args.eval_command == "classes" else _run_eval_trust(args)
    elif args.command in {"rankings", "eval-bot", "chancellor"}:
        from auditor import governance_surfaces

        governance_surfaces.run_cli(args, cfg.output_dir)
    elif args.command == "pr-summary":
        from auditor import trailers

        ids = list(args.pack)
        if args.rev_range:
            ids += trailers.range_pack_ids(args.repo_path, args.rev_range)
        if args.title:
            try:  # the ids as the API route checks them: well formed, and in the pack store
                trailers.render(_output_dir_default(), ids)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
            missing = [i for i in dict.fromkeys(ids) if not trailers.pack_found(_output_dir_default(), i)]
            if not ids or missing:
                raise SystemExit(f"no pack store entry for: {', '.join(missing)}" if missing else "name a --pack")
            print(trailers.pack_pr_title(_output_dir_default(), ids))
        elif args.trailers:
            try:
                print(trailers.render(_output_dir_default(), ids, evidence=args.evidence, waiver=args.waiver,
                                      agent=args.agent))
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        else:
            print(trailers.summary_markdown(_output_dir_default(), ids))
    elif args.command == "pr-body":
        from auditor import github_schema, trailers

        try:
            valid_packs = trailers.validate_pack_ids(list(args.pack)) if args.pack else []
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        packs_md = trailers.summary_markdown(_output_dir_default(), valid_packs) if valid_packs else ""
        doc = github_schema.PrDocument(
            summary=args.summary,
            kind=args.kind,
            draft=bool(args.draft),
            draft_reasons=tuple(args.draft_reason),
            waiting_on=tuple(args.waiting_on),
            waiting_detail=args.waiting_detail,
            sensitive=tuple(args.sensitive),
            evidence=args.evidence,
            dependencies=tuple(args.dep),
            adr=args.adr,
            origin=args.origin,
            verification=args.verification,
            audit_packs_markdown=packs_md,
            risks=args.risks,
        )
        md = github_schema.render_pr_body(doc)
        if args.json:
            derived = list(github_schema.derive_labels(doc))
            val = github_schema.validate_pr_body(md, is_draft=doc.draft, labels=derived)
            print(json.dumps({"markdown": md, "labels": derived,
                              "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)}},
                             indent=2))
        else:
            print(md)
    elif args.command == "issue-body":
        from auditor import github_schema

        doc = github_schema.IssueDocument(
            problem=args.problem,
            type=args.type,
            priority=args.priority,
            areas=tuple(args.area),
            status=args.status,
            blocked_by=tuple(args.blocked_by),
            linked=tuple(args.linked),
            acceptance_criteria=tuple(args.criterion),
            references=tuple(args.ref),
        )
        md = github_schema.render_issue_body(doc)
        if args.json:
            val = github_schema.validate_issue_body(md)
            print(json.dumps({"markdown": md,
                              "validation": {"ok": val.ok, "errors": list(val.errors), "warnings": list(val.warnings)}},
                             indent=2))
        else:
            print(md)
    elif args.command == "trust" and args.view == "status":
        from auditor import trust_status

        try:
            doc = trust_status.build(cfg.output_dir, agent=args.agent, tier=args.tier)
        except ValueError as exc:
            raise SystemExit(f"ai-audit trust status: {exc}") from exc
        if args.json:
            print(json.dumps(doc, indent=2))
        else:
            # what the next tag would do reads GitHub, per granted repo and level: only where a tag grant is live
            forecast = trust_status.tag_forecast(cfg.output_dir) if doc["tagging"]["grants"] else None
            print("\n".join(trust_status.text(doc, only_history=not args.all, forecast=forecast)))
    elif args.command == "trust" and args.view == "fixes":
        from auditor import fix_records

        fixes = fix_records.load(cfg.output_dir)
        print(json.dumps(fixes, indent=2) if args.json else fix_records.render(fixes))
    elif args.command == "trust" and args.view == "recompute":
        from auditor import trust_metrics, trust_recompute

        rep = trust_recompute.run(cfg.output_dir)
        if args.json:
            print(json.dumps(rep, indent=2, default=str))
        else:
            for name, got in rep["steps"].items():
                if name in rep["failed"] and got.get("error"):  # whole: a refusal ends with the way out of it
                    print(f"{name:16} FAILED {str(got['error'])[:trust_metrics.ERROR_CHARS]}")
                else:
                    print(f"{name:16} {'FAILED ' if name in rep['failed'] else ''}{json.dumps(got, default=str)[:300]}")
        other = [s for s in rep["failed"] if s not in rep["blocking"]]
        if other:  # read by no tag and no rank: said, and the tags go on
            print(f"ai-audit trust recompute: failed, not blocking the tags: {', '.join(other)}", file=sys.stderr)
        if rep["blocking"] or not rep["ok"]:
            raise SystemExit(f"ai-audit trust recompute: failed: {', '.join(rep['blocking'])} (this stops the tags)")
    elif args.command == "trust":
        _run_trust(as_json=args.json, cached=args.cached, history=args.history, github=args.github)
    elif args.command == "harm-label":
        _run_harm_label(args, cfg.output_dir)
    elif args.command == "decide":
        _run_decide(args, cfg.output_dir)
    elif args.command == "pr-audit":
        _run_pr_audit(args, cfg.output_dir)
    elif args.command == "harm-council":
        _run_harm_council(args, cfg.output_dir)
    elif args.command == "autonomy" and args.action:
        _run_autonomy_switch(args, cfg.output_dir)
    elif args.command == "autonomy":
        from auditor import autonomy

        state = autonomy.refresh(cfg.output_dir) if args.refresh else autonomy.load_state(cfg.output_dir)
        # A unit is (agent, tier); --repo keeps the units with a PR in that repo (repos gate nothing, #546).
        units = {k: v for k, v in (state.get("units") or {}).items()
                 if not args.repo or args.repo in (v.get("by_repo") or {})}
        if args.json:
            print(json.dumps({**state, "units": units}, indent=2))
        else:
            ac = autonomy.load_config()
            print(f"default {ac.default}, ceiling {ac.ceiling}; merge needs a harm run of "
                  + ", ".join(f"{t} {n}" for t, n in ac.earn.items())
                  + f" mature verified PRs (mature after {ac.mature_days} days) and an effectiveness verdict below "
                  f"(95% upper bound of the {ac.effectiveness_signal} rate over the last {ac.effectiveness_window} "
                  f"packs under the tolerance, {ac.effectiveness_min_sample}+ packs)")
            for k, v in sorted(units.items()):
                extra = (f" (eligible for {v['eligible_for']})" if v.get("eligible_for") else "") + \
                        (" provisional" if v.get("provisional") else "")
                e = v.get("effectiveness") or {}
                eff = (f"effectiveness {e.get('verdict')} {e.get('came_back')}/{e.get('packs')}"
                       f" [{e.get('lower', 0):.1%}-{e.get('upper', 1):.1%} vs {e.get('tolerance', 0):.0%}]") if e else ""
                print(f"  {k:44} {v['rank']:6} harm run {v.get('run')}/{v['n']} harms {v.get('harms', 0)} "
                      f"waiting {len(v.get('candidates') or [])}  {eff}{extra}")
                print(f"      {v['reason']}")
                if (v.get("prior") or {}).get("text"):
                    print(f"      {v['prior']['text']}")
            if not units:
                print("  no measured unit yet: every agent is at the default")
    elif args.command == "revalidate":
        _run_revalidate(args)
    elif args.command == "awaiting-evidence":
        _run_awaiting_evidence(args)
    elif args.command == "release-stuck":
        _run_release_stuck(args)
    elif args.command == "pr-labels":
        _run_pr_labels(args)
    elif args.command == "pr-card":
        _run_pr_card(args)
    elif args.command == "stale-prs":
        _run_stale_prs(args)
    elif args.command == "pr-state":
        _run_pr_state(args)
    elif args.command == "validate-circuit":
        _run_validate_circuit(args)
    elif args.command == "prompt-gate":
        from auditor import prompt_gate

        sys.exit(prompt_gate.main([args.eval_dir, *(x for w in args.waive for x in ("--waive", w))]))
    elif args.command == "harness-change":
        _run_harness_change(args)
    elif args.command == "embeddings":
        _run_embeddings(args)
    elif args.command == "agent-token":
        _run_agent_token(args)
    elif args.command == "merge-grant":
        _run_merge_grant(args)
    elif args.command == "tag-grant":
        _run_tag_grant(args)
    elif args.command == "tag":
        _run_tag(args)
    elif args.command == "merge-enforcement":
        _run_merge_enforcement(args)
    elif args.command == "agents":
        from auditor import agent_usage

        report = agent_usage.usage(load_ecosystem_config().output_dir)
        print(json.dumps(report, indent=2) if args.json else agent_usage.render(report))
    elif args.command == "cost-efficiency":
        from auditor import cost_efficiency

        try:
            rep = cost_efficiency.report(load_ecosystem_config().output_dir,
                                         since=cost_efficiency.parse_when(args.since),
                                         until=cost_efficiency.parse_when(args.until, end=True))
        except ValueError as exc:
            sys.exit(f"ai-audit cost-efficiency: {exc}")
        print(json.dumps(rep, indent=2) if args.json else cost_efficiency.render(rep))
    elif args.command == "pr-usage":
        from auditor import cost_efficiency, pr_usage

        out = load_ecosystem_config().output_dir
        if args.refresh:
            pr_usage.refresh_facts(out)
        try:
            rep = pr_usage.report(out, since=cost_efficiency.parse_when(args.since),
                                  until=cost_efficiency.parse_when(args.until, end=True), all_repos=args.all_repos)
        except ValueError as exc:
            sys.exit(f"ai-audit pr-usage: {exc}")
        print(json.dumps(rep, indent=2) if args.json else "\n".join(pr_usage.lines(rep, args.top)))
    elif args.command == "pr-sizes":
        from auditor import pr_sizes

        out = load_ecosystem_config().output_dir
        print(json.dumps(pr_sizes.refresh(out, **({"limit": args.limit} if args.limit else {})), indent=2))
    elif args.command == "model-taste":
        from auditor import model_taste

        out = load_ecosystem_config().output_dir
        if args.report:
            print(json.dumps(model_taste.report(out), indent=2))
            return
        if not args.model:
            sys.exit("ai-audit model-taste: name at least one --model")
        picked = model_taste.pick(args.packs, **({"max_added": args.max_added} if args.max_added else {}))
        if args.dry_run:
            print(json.dumps(model_taste.dry_run(args.model, picked), indent=2))
            return
        print(json.dumps(model_taste.run(args.model, picked, output_dir=out, mirror=model_taste.mirror), indent=2))
    elif args.command == "compare":
        _run_compare(args)
    elif args.command == "mix":
        _run_mix(args)
    elif args.command == "actions":
        from auditor import action_record

        try:
            rep = action_record.query(load_ecosystem_config().output_dir, since=args.since, until=args.until,
                                      group_by=args.group_by, limit=args.limit, offset=args.offset, agent=args.agent,
                                      model=args.model, tier=args.tier, action_type=args.action_type, repo=args.repo)
        except ValueError as exc:
            sys.exit(f"ai-audit actions: {exc}")
        print(json.dumps(rep, indent=2) if args.json else action_record.render(rep))
    elif args.command == "shared-helpers":
        _run_shared_helpers(args)
    elif args.command == "pack-savings":
        _run_pack_savings(as_json=args.json, cached=args.cached, history=args.history)
    elif args.command == "test-env":
        _run_test_env(args)
    elif args.command == "structure":
        _run_structure(args)
    elif args.command == "replay":
        _run_replay(args)
    elif args.command == "readiness":
        _run_readiness(args)
    elif args.command == "pack-loop":
        _run_pack_loop(args, _output_dir_default())
    elif args.command == "merge-bot":
        _run_merge_bot(args, _output_dir_default())
    elif args.command == "landing-queue":
        _run_landing_queue(args)
    elif args.command == "error-signatures":
        from datetime import UTC, datetime

        from auditor import error_signatures

        print(error_signatures.render(_output_dir_default(), args.night or datetime.now(UTC).date().isoformat()))
    elif args.command == "issues-audit":
        _run_issues_audit(args, _output_dir_default())
    elif args.command == "pr-scanner":
        _run_pr_scanner(args, _output_dir_default())
    elif args.command == "feedback-patterns":
        from auditor import pack_feedback

        got = pack_feedback.patterns(_output_dir_default())
        print(json.dumps(got, indent=1) if args.json else pack_feedback.render_patterns(got))
    elif args.command == "stranded":
        _run_stranded(args, _output_dir_default())
    elif args.command == "timers":
        from auditor import timers

        snap = timers.write(_output_dir_default())
        print(json.dumps(snap, indent=1) if args.json else timers.render(snap))
    elif args.command == "memory-audit":
        _run_memory_audit(args)
    elif args.command == "triage-prescan":
        _run_triage_prescan(args, _output_dir_default())
    elif args.command == "standing-agent":
        _run_standing_agent(args, _output_dir_default())
    elif args.command == "watchdog":
        _run_watchdog(args, _output_dir_default())
    elif args.command == "agent-box":
        _run_agent_box(args)
    elif args.command == "agent-user":
        _run_agent_user(args)
    elif args.command == "prose-rules":
        _run_prose_rules(args)
    elif args.command == "verification-targets":
        _run_verification_targets(args)
    elif args.command == "guard-check":
        _run_guard_check(args)
    elif args.command == "wiki":
        _run_wiki(args)
    elif args.command == "diff-audit":
        _run_diff_audit(
            repo_name=args.repo,
            diff_file=args.diff_file or "",
            use_stdin=args.stdin,
            compare_branch=args.compare_branch or "",
            as_json=args.json,
            auth_code=args.auth_code,
            auth_token=args.auth_token,
        )
    elif args.command == "approve-extraction":  # a person-only action: main() checked the admin login above
        _run_approve_extraction(args, cfg)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
