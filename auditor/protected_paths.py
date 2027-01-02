"""The files an agent may not change on its own say, in one place, and which gate holds each group.

Three gates read these, and they do different things, so a file belongs to the group whose hold it needs:

=====================  ==============================================================================================
``MERGE_POLICY``       The rules that decide whether an agent may merge.
``JUDGES``             The code and labels that measure whether a change, a model or a guard was any good. An agent that
                       could merge a change here could move its own score.
``AGENT_TEXT``         What steers the agents: prompts, instructions, and the labels a person reads.
``LOOP_CONTROLS``      What the pack loop runs on: models, billing, spend caps, risk tiers, prompts and seeds.
=====================  ==============================================================================================

- ``autonomy.POLICY_PATHS`` is ``MERGE_POLICY`` + ``JUDGES``: the server never merges a PR that touches one, under any
  grant, and the PR needs a pre-merge review.
- ``pr_labeller`` puts ``touches-harness`` and ``needs-human`` on a PR touching those or ``AGENT_TEXT``.
- ``person_packs.HARNESS_PATHS`` is ``LOOP_CONTROLS``: the pack loop takes no pack on one, and the fix loop can't write
  one. The loop may still take a pack on a judge; its PR then waits for a person. A PR that touches a loop control
  which is in no other group is not held by its path.

A module ``MERGE_POLICY`` imports is in a group too, or on the reviewed list of modules that decide nothing in
``tests/test_protected_paths.py``, with the reason.

A leaf module that holds globs and reads nothing. Globs are matched on lowercased repo-relative paths.
"""
from __future__ import annotations

MERGE_POLICY: tuple[str, ...] = (
    "autonomy.yaml", "*/autonomy.yaml", "guard_seeds.yaml", "*/guard_seeds.yaml",
    "auditor/autonomy.py", "auditor/protected_paths.py", "auditor/evidence.py", "auditor/reland.py",
    "auditor/suspension.py", "auditor/house_rules.md", "auditor/merge_trust.py",
    # what merge trust reads: who gets a merged PR's credit, the PR as GitHub has it, the trailers' agent ids, the
    # token's agent
    "auditor/trust_metrics.py", "auditor/awaiting_evidence.py", "auditor/trailers.py", "auditor/action_log.py",
    "auditor/diff_parser.py",  # split_lines: the lines merge_trust reads a diff by
    # the server-side merge (#546 task 5): the route's gate and the grants it honours
    "auditor/server_merge.py", "auditor/merge_grants.py", "auditor/authority_log.py",
    # the landing queue (#2660): it merges what a person labelled, and its config says whose label counts
    "auditor/landing_queue.py", "auditor/landing_entries.py", "auditor/landing_submissions.py",
    "config/landing_queue.yaml",
    "auditor/fsutil.py",  # append_line: every row of the suspension and grant logs is written by it
    # the server-side tags (#608): the tag route's gate and the tag grants it honours
    "auditor/server_tag.py", "auditor/tag_grants.py",
    # the recompute the nightly tags wait on (#641): which of its steps stop the tags, and what it reads dev from
    "auditor/trust_recompute.py",
    # and what feeds that gate: the merge signal, the token scopes, the merge credential, the forge reconciliation
    "auditor/repo_readiness.py", "auditor/agent_tokens.py", "auditor/github_auth.py", "auditor/merge_app.py",
    "auditor/merge_enforcement.py",
    # whether CI is green on a head, and the one check in that rollup this repo decides itself, with how it counts a PR's
    # size (the floor it compares with is in config/limits.yaml, held below)
    "auditor/check_runs.py", "auditor/pre_merge_review.py", "auditor/diff_size.py",
    "auditor/review_carry.py",  # when a review of an earlier commit still counts for that check
    # which host the merge credential is sent to, first and after a redirect; pr_intel's github_graphql sends it to read
    # the CI rollup and a person's holds
    "auditor/http_credential.py", "auditor/http_open.py", "auditor/pr_intel.py",
    # what a patch's tests can read while they run: never the merge App's key file (merge_app.exposed_reason), nor a
    # token in the host's env (proc.child_env); the decoys that fail a run that goes looking; and which link netns lets a
    # run read through (is_cache_modules)
    "auditor/netns.py", "auditor/proc.py", "auditor/tripwire.py", "auditor/validate_cache.py",
    # who is a person on the routes that record a grant: the JWT check and the secret it accepts, and whether an auth
    # code counts and which env var holds it (auth_mode, auth_code_env); and which file's value of a variable wins
    "auditor/auth.py", "auditor/settings.py", "auditor/config.py", "config/ecosystem.yaml", "auditor/env_loader.py",
    # what the API that merges and tags runs with: its image, its settings and its mounts. Every name compose reads
    # without being told to; "dockerfile" in lower case, as every path is matched. Held in every repo, since these paths
    # are matched without one
    "dockerfile",
    "docker-compose.yml", "docker-compose.yaml", "docker-compose.override.yml", "docker-compose.override.yaml",
    "compose.yaml", "compose.yml", "compose.override.yaml", "compose.override.yml",
    # the files those two take the container's syscall rules, its dependency install and its semgrep from
    "docker/seccomp-userns.json", "docker/semgrep.sh", "docker/semgrep-requirements.txt", "scripts/install_locked.sh",
    # what the images are built from: the API's locked dependencies and geo tools, the web image and the proxy rules it
    # sends requests to the API by, the agent box and its egress proxy. "uv.lock" is each repo's own, at its root
    "uv.lock", "docker/geo/geo-linux-64.lock", "docker/geo/proj-grids.sha256", "docker/geo/wrap.sh",
    "web/dockerfile", "web/nginx.conf", "web/nginx-headers.conf", "web/nginx-proxy.conf",
    "docker/agent-box/dockerfile", "docker/agent-box/proxy.dockerfile",
    # what the web image's build runs and makes nginx's routes from, and what decides the hosts a boxed session reaches
    "web/package.json", "web/package-lock.json", "web/routes.mjs", "web/scripts/nginx-routes.mjs", "web/scripts/csp.mjs",
    "docker/agent-box/proxy-entry.sh", "config/agent_box.yaml", "auditor/agent_box.py",
    # next build runs the first of these it finds, before the build scripts
    "web/next.config.js", "web/next.config.mjs", "web/next.config.ts", "web/next.config.mts",
    # the live check that the box still holds, and the tests that the loop starts a session no way but the box module's
    "auditor/agent_box_probe.py", "auditor/agent_box_probe_inner.py",
    "tests/test_agent_box_boundary.py", "tests/test_agent_launcher_guard.py", "tests/repo_files.py",
    # which GitHub repo a merge or a tag acts on, from the name its grant covers (merge_trust.github_slug)
    "auditor/merge_poll.py", "conductor/mirrors.py", "config/repo_mirrors.yaml",
    # which directory reverts and readiness are read from, and which commit in it says that CI runs the tests
    "auditor/repo_paths.py", "auditor/repo_tree.py",
    # whose token the evidence sweep validates other agents' PRs with, and so who is credited
    "auditor/validate_client.py",
    # which file the policy, the agents and the auth settings are read from, and that nothing tags inside a profile
    "auditor/profile.py",
    # says itself whether dev was fetched just now, which trust_recompute takes its word for
    "auditor/validate_base.py",
    # which model an agent id names (trailers.canonical_model), and so whose rank and grants a PR is judged by
    "auditor/providers.py",
    # what evidence.py and trust_metrics.py judge by: which changed files are code, and whether a finding came back
    "auditor/change_kinds.py", "auditor/finding_match.py",
    # the models that may work packs (agent_tokens.LISTED_MODELS, #1599) and the loader that checks them
    "config/models.yaml", "auditor/model_registry.py",
    # which model gets which packs, and so whose record they count in: an agent could deal itself more work
    "config/comparisons.yaml",
    # the highest token scope each model may hold (tokens.max_scope_by_model). A host's spend caps are not in it
    "config/limits.yaml",
    # centralized agent registry & germline routing policy (#2265, Weismann Barrier) and its loader
    "agents.yaml", "*/agents.yaml", "routing.yaml", "*/routing.yaml", "auditor/agents_config.py",
    # a person's harm labels move ranks (#546): the module and its store
    "auditor/harm_labels.py", "harm_labels.jsonl", "*/harm_labels.jsonl",
    # the security classes and tiers decide reads (SECURITY_CLASSES is the sensitive floor no config can drop)
    "auditor/risk.py",
    # the API: who a request is and what it may call, refusing agent tokens a person's grants and labels (PERSON_ROUTES,
    # WORK_ROUTES' enforcement); the file that puts every route on the app; and the routes that merge, tag, grant, issue
    # tokens, label harm, resolve or take a pack, or check their caller themselves. The ordinary routes (audit_api.py) are
    # not held: the test below fails when one is served without its auth or in another's place, or reaches a decider
    "auditor/api_core.py", "auditor/api_app.py", "auditor/api_merge.py", "auditor/api_tokens.py", "auditor/api_harm.py",
    "auditor/api_evidence.py", "auditor/api_packs.py", "auditor/api_prs.py", "auditor/api_hooks.py",
    "tests/test_api_authority.py",
    # whether a patch's run is evidence. The runners that say its tests passed, and the two stores a run may be answered
    # from instead; the two checks that say a structure or shared-helper pack's defect is gone, which resolves it
    "auditor/validator.py", "auditor/validate_node.py", "auditor/validate_base_cache.py", "auditor/validate_result_cache.py",
    "auditor/structure.py", "auditor/shared_helpers.py",
)

JUDGES: tuple[str, ...] = (
    # whether a harness change did what it claimed
    "auditor/harness_changes.py", "auditor/harness_metrics.py",
    # which model gets the work, and what eval-bot proposes from that
    "auditor/rankings.py", "auditor/accuracy_bar.py", "auditor/lifecycle_cost.py", "auditor/eval_bot.py",
    # whether a prompt replaces the one in use, and the script that runs both and holds the judge's prompt
    "auditor/prompt_gate.py", "auditor/prompt_retention.py", "scripts/model_eval.py",
    # the trust gates, the seeded evals they read, whether a guard is proven, and the classes findings are counted by
    "auditor/trust_eval.py", "auditor/gate_reports.py", "auditor/eval_seeded.py", "auditor/guard_seeded.py",
    "auditor/class_packs.py", "auditor/finding_class.py", "config/finding_classes.yaml",
    "auditor/binomial.py",  # the intervals the gates and rankings are read with
    # the rule proofs behind the `arch.contracts` and `rules.fixtures` gates, which suspend merging when one fails
    "ecosystem/arch_contracts.py", "auditor/suite_rules.py",
    "config/architecture_rules.yaml",  # the rules `arch.contracts` proves: one taken out can't fail
)

# In a suite repo that is its CLAUDE.md, AGENTS.md and rules files.
AGENT_TEXT: tuple[str, ...] = (
    "auditor/llm_client.py", "config/prompts.yaml", "*agents.yaml", "*routing.yaml",
    "config/agent_box.yaml",
    "auditor/pack_awareness.py", "auditor/pr_labels.py", "auditor/pr_labeller.py", "auditor/pr_card.py",
    "auditor/pr_state.py",  # applies them to every open PR whose state changed
    "auditor/validation_progress.py",  # makes a PR a draft while a validation runs, and ready again
    "claude.md", "*/claude.md", "agents.md", "*/agents.md",
    ".claude/*", ".cursor/rules/*", "suite.md", "*/suite.md",
)

LOOP_CONTROLS: tuple[str, ...] = (
    "config/prompts.yaml", "config/guard_seeds.yaml", "config/autonomy.yaml", "config/limits.yaml",
    "config/comparisons.yaml", "config/models.yaml", "config/agents.yaml", "config/routing.yaml",
    "auditor/llm_client.py", "auditor/evidence.py", "auditor/eval_seeded.py", "auditor/guard_seeded.py",
    "auditor/prompt_gate.py", "auditor/pack_loop.py", "auditor/loop_handoff.py", "auditor/person_packs.py", "auditor/fix_loop.py",
    "auditor/providers.py", "auditor/provider_spend.py", "auditor/provider_credit.py", "auditor/spend_ledger.py",
    "auditor/limits.py", "auditor/risk.py", "auditor/model_registry.py", "auditor/agents_config.py",
    "auditor/protected_paths.py",  # this list, which the loop reads its own limits from
)
