# CLAUDE.md

Guidance for coding agents in this repo. It holds the rules and the facts the code doesn't make obvious. For how a
subsystem works, read its module docstring (named below); for the pack consuming flow, read [AGENTS.md](AGENTS.md).

## Must never happen

Each line names what enforces it. An **UNENFORCED** line is a known gap: rely on review, and close it with a check
rather than more prose. When a fix you hand over is rejected, or something slips through, add the missing check
here and in code. Don't add a rule to remember.

| Never | Enforced by |
|---|---|
| Write to a repo mirror or a configured scan path (validation, scans and the API only read them; draft PRs are built in a throwaway clone) | `:ro` mounts in `docker-compose.yml`; `test_validate_base::test_fetches_code_merged_after_the_nightly_sync_without_touching_the_mirror`; `git_ops.refuse_scan_source` in every branch/commit/push helper (`test_draft_pr_packs::test_git_writes_refuse_a_scan_source`, `::test_every_configured_mirror_and_repo_path_is_a_scan_source`, `::test_draft_pr_never_writes_the_source_checkout`); `test_guard_seeded::test_the_mirror_is_never_written`; `test_pack_awareness::test_a_scan_mirror_is_never_written` (the agent-awareness install); `test_merge_hook_batch5::test_a_merge_is_audited_from_the_cache_and_the_mirror_is_never_written` (the merge refresh) |
| Scan a working checkout (a repo whose scan path isn't `~/mirrors/<name>`), including through an ecosystem image built before the config said so | `test_repo_sets::test_every_repo_is_scanned_from_its_mirror_never_a_working_checkout`; one `~/mirrors:ro` mount in `docker-compose.yml`; every ecosystem run builds its image first (`test_ecosystem_run_builds::test_every_ecosystem_run_builds_the_image_first`) |
| Mirror sync discarding a unique local commit | `test_mirror_sync::test_unique_local_commit_is_never_reset` |
| Resolve a pack without evidence (lint-only, or a bug/security fix with no test that fails on `dev` and passes patched, or one that fails on `dev` only for lack of a name the patch adds, or tests that were all skipped), or set `resolved` outside `validate_patch` (status route, CLI, MCP) without a person's override reason, or an override the trust metrics don't count | `agent_pack.update_pack_status` refuses it for every caller (`test_direct_resolve::test_the_writer_refuses_a_resolve_without_evidence_or_a_reason_and_writes_nothing`, `::test_the_status_route_refuses_a_direct_resolve_and_says_how_to_prove_it`, `::test_overrides_are_counted_from_the_refusal_on_and_only_in_the_window`; the `evidence.direct_resolve` gate); `test_evidence::test_decide`, `::test_a_test_reaching_new_code_from_its_body_proves_nothing`, `::test_a_missing_name_dev_already_uses_is_still_a_repro`, `::test_a_common_keyword_the_patch_adds_to_its_function_is_new_api`, `::test_a_vitest_test_calling_what_the_patch_adds_proves_nothing`, `::test_a_vitest_missing_name_dev_already_uses_is_still_a_repro`, `test_evidence_skips::test_a_run_where_nothing_passed_is_unverified`; the seeded-defect eval's control gate, cosmetic and new-API probe (`auditor/eval_seeded.py`; `test_trust_eval::test_seeded_run_end_to_end`) |
| A pack resolved on another pack's test in a `validate_patch`, alone or with others, or a pack citing a test file resolved on anything but a change to that file | `test_evidence::test_a_pack_never_resolves_on_another_packs_test`, `::test_for_pack_keeps_only_the_tests_naming_the_packs_module`, `::test_a_pack_about_a_test_is_proven_by_changing_that_test` |
| Evict a cached validate env (venv or node_modules) that a run is building or using, including one reused after the eviction listed it or used for over an hour | `test_validate_cache::test_an_entry_in_use_or_used_this_hour_is_never_removed`, `::test_an_entry_reused_after_the_listing_is_never_removed`, `::test_every_test_process_restamps_the_env_it_runs_from`, `::test_a_stamp_that_fails_is_logged_not_silent`, `::test_an_env_eviction_already_took_never_starts_a_test_process`, `test_validate_cache_batch4::test_a_waiter_on_the_lock_still_excludes_a_later_evictor` |
| Report a TS/JS change as passed when no check ran on it | `test_validate_node::test_missing_npm_skips_instead_of_passing`, `::test_failed_install_skips_instead_of_passing` |
| Publish a wiki page that failed the opsec gate, redact one instead of refusing it, or export without the deny-list | `test_wiki_public::test_gate_refuses`, `::test_export_refuses_to_run_without_denylist`, `::test_publish_refuses_tampered_or_leaky_bundles` |
| A private repo, violation, test-only or self-matching evidence, or a commit that isn't on `origin/dev` in the public topology, or one written after the opsec gate refused it | `test_topology_public::test_private_repos_and_ops_hosts_never_appear`, `::test_evidence_skips_tests_fixtures_and_our_own_catalogue`, `::test_a_mirror_off_origin_dev_stops_the_export`, `::test_gate_refusal_writes_nothing` |
| "Notable findings" or internal INDEX data in the public bundle | `test_wiki_public::test_export_bundle` |
| Keep a wiki claim whose citation is missing, out of range, or names nothing in the cited lines | `test_wiki::test_drop_failed_claims` |
| Commit the opsec deny-list, the classes gold set, or anything quoting real findings | Location only: they live under `~/.config/ai-code-auditor/`, and `reports/_classes/` is gitignored. **UNENFORCED** for a copy placed elsewhere |
| An extraction pack without an approval, a decision moving a pack an agent holds, or one resolved on a first passing PR or while a copy can't be read | `test_extraction::test_sync_closes_unapproved_open_packs_and_refreshes_approved_ones`, `::test_a_decision_never_moves_a_pack_an_agent_holds`, `::test_sync_resolves_a_pack_once_every_copy_is_gone_and_never_on_unknown`; `test_evidence::test_a_passing_patch_leaves_an_extraction_pack_in_progress` |
| Pack GC closing a claimed, in-progress or unverified pack, a wontfix pack whose cited code is still there, a live pack because its path can't be anchored to the repo, or a mass close without `--force` | `test_pack_gc::test_only_open_finding_packs_are_considered`, `::test_a_path_that_cannot_be_anchored_is_not_a_deleted_file`, `::test_wontfix_is_kept_while_its_code_is_there`, `::test_mass_closure_is_held_unless_forced`, `::test_broken_latest_scan_skips_the_repo_but_not_file_gone`, `test_pack_write_integrity::test_gc_never_overwrites_a_claim_that_lands_mid_apply`; for architecture packs `test_architecture_packs::test_only_open_architecture_packs_are_closed`, `::test_a_pack_claimed_after_planning_is_left_alone`, `::test_mass_architecture_closure_is_held_unless_forced`, `::test_a_repo_with_an_unread_file_closes_nothing_as_not_reported`, `test_unread_files::test_every_file_a_detector_goes_blind_on_is_listed` |
| A module-cycle pack without an approval that says what to move, a cycle decision moving a pack an agent holds, or a scan that failed or couldn't read the repo closing one, or a cycle staying hidden under a resolved approval that doesn't cover it | `test_structure_packs::test_approval_needs_a_note_and_a_reported_cycle`, `::test_a_decision_never_moves_a_held_pack`, `::test_sync_closes_unapproved_and_gone_packs_but_never_on_unknown`, `::test_nightly_sync_needs_a_scan_that_finished`, `::test_a_cycle_back_after_its_fix_merged_needs_a_fresh_approval`, `::test_a_bigger_cycle_than_a_resolved_approval_is_a_new_proposal` |
| An agent's cycle proposal approving anything, filling the approval note when it is stale or less than high confidence, or being stored when the cycle survives its claimed change | `test_structure_proposals::test_a_proposal_decides_nothing`, `::test_only_a_fresh_confident_fix_is_offered`, `::test_a_proposal_that_leaves_a_circle_is_refused` |
| A merge refresh that couldn't fetch, find, place or diff its merge, or read where the nightly audit stopped, or with a changed file the model couldn't review, or none of what it affects, reported as a clean `findings=0` instead of not audited, or an old tip audited as the merge (#285, #289); the same blind diff from `POST /audit/diff` read as clean | `test_audit_api_packs::test_a_diff_the_model_could_not_review_is_not_audited`, `test_merge_hook_batch4::test_an_unreadable_mirror_tip_is_not_audited`, `test_merge_hook_batch5::test_a_merge_that_cannot_be_reached_is_not_audited`, `::test_no_merge_commit_named_fetches_the_tip_now`, `::test_no_merge_commit_named_and_no_fetch_is_not_audited`, `::test_a_merge_the_model_reviewed_none_of_is_not_audited`, `::test_a_reviewed_importer_does_not_hide_an_unreviewed_change`, `::test_an_ancestry_check_git_cannot_answer_is_not_audited`, `::test_a_merge_with_no_parent_to_start_from_is_not_audited`, `test_merge_hook_batch4::test_failed_diff_is_reported_not_recorded_as_clean`, `::test_the_scheduler_logs_an_unaudited_merge_as_not_audited` |
| A pack on a vendored copy in the repo that carries it (an unedited file a `.dh-shared.json` manifest pins, or third-party code under `vendor/` or `third_party/`; the source is fixed and scanned on its own, #303), or the skip hiding a copy that was edited | `auditor/vendored.py` in the scan, the diff audit and pack GC (`test_vendored::test_an_unedited_pinned_copy_and_third_party_vendor_code_are_not_scanned`, `::test_an_edited_copy_is_the_repos_own_code_and_is_scanned`, `::test_a_diff_audit_reviews_the_repos_own_change_and_not_the_vendored_copy`, `::test_gc_closes_open_packs_on_an_unedited_vendored_copy_and_keeps_wontfix`) |
| A merge the refresh couldn't audit (or that raised) dropped rather than kept pending and retried (`attempts < AI_AUDIT_MERGE_RETRY_MAX`: MAX−1 retries), a later refresh clearing a pending range it didn't audit or replacing its start, a pending entry with no merge commit, a SHA-less range starting at the nightly tip when a later merge was already audited, or the shared state file written without its lock (#288) | `auditor/merge_state.py`; `test_merge_retry::test_a_later_refresh_covers_the_pending_range_before_clearing_it`, `::test_a_failed_later_refresh_keeps_the_pending_start`, `::test_a_pending_range_that_does_not_lead_to_the_merge_stays_pending`, `::test_a_pending_entry_recorded_meanwhile_is_not_cleared`, `::test_a_failed_shaless_refresh_records_the_start_it_computed`, `::test_a_refresh_that_raises_leaves_its_merge_pending`, `::test_merge_poll_local_waits_for_retries_alone`, `::test_a_shaless_start_is_the_last_audited_merge_when_it_is_later`, `::test_a_pending_merge_gets_max_minus_one_retries`, `::test_a_failure_that_never_learned_its_merge_commit_records_nothing`, `::test_a_poll_never_undoes_what_the_worker_recorded_meanwhile`, `::test_concurrent_writers_lose_no_entry_and_leave_no_temp_file` |
| A candidate the scan drops (an unreadable reply, a non-object item, a suite hit that isn't a finding, a repeat) leaving no record, or the record (#166) becoming a findings row, changing a finding, or being read by scan coverage, GC or the trust metrics; or kept past 14 runs or committed (it quotes titles) | `test_dropped_findings::test_a_fixture_scan_accounts_for_every_candidate`, `::test_outside_a_run_nothing_is_recorded_and_the_findings_are_the_same`, `::test_nothing_that_counts_closes_or_measures_reads_the_record`, `::test_records_are_bounded_and_kept_out_of_git` |
| Read a scan's silence about a file it couldn't review (cache-only miss, over budget, backend down) as the issue being gone: no GC closure, no "gone" or "not refound" in the trust metrics | `test_blind_scans::test_blind_scans_never_close_a_pack_as_not_rescanned`, `::test_blind_scans_dont_confirm_code_changed`, `::test_metrics_ignore_findings_a_blind_scan_could_not_see`, `test_nightly_repo_audit_packs::test_batch_mode_restores_cache_only_after_the_repo_pass` |
| An architecture rule naming a role or repo that doesn't resolve, or one that can match nothing (a silent no-op, including the old extraction approvals' unevaluated `required_imports`/`forbidden_patterns`), or a checked-in rule without a seeded violation it fires on; an `exempt` entry with no reason, covering a whole repo, or waiving a pair the rule doesn't forbid | `config.load_architecture_rules` validates (`ecosystem/arch_contracts.py`); `test_arch_contracts::test_a_rule_that_cannot_resolve_or_match_is_a_load_error`, `::test_every_checked_in_rule_has_a_seeded_fixture`, `test_approved_rules::test_a_checked_in_rule_with_only_unevaluated_keys_is_a_load_error`, `::test_an_old_extraction_approval_is_dropped_not_loaded`, `test_arch_contracts::test_an_exemption_waives_only_its_pair_in_its_paths`; the `arch.contracts` gate |
| A conductor PR above its (repo, class, agent) autonomy level, a change to auth, secrets, migrations or data deletion opened above `draft_pr`, a scope promoted without a full clean window of evidenced agent PRs and 30 days at its level, one agent's record moving another agent's level, or PRs that name no agent earning autonomy | `test_autonomy::test_irreversible_changes_never_go_above_draft_pr`, `::test_promotion_needs_a_full_clean_window_evidence_and_a_month`, `::test_any_breach_demotes_one_level`, `::test_one_agents_record_never_moves_another_agents_level`, `::test_prs_that_name_no_agent_earn_no_autonomy`; `test_session_packs::test_a_scope_at_report_gets_no_pr_and_says_why`, `::test_a_promoted_scope_opens_its_pr_ready_for_review`, `::test_the_conductors_scope_is_its_own_and_follows_its_model` |
| A suspended autonomy scope opening a PR or starting a mission, or an agent token writing in it; a zero-tolerance gate failing without suspending and notifying; a resume while any gate is red or the gate that suspended it hasn't passed on a fresh run; a line of `autonomy_suspensions.jsonl` rewritten (#273) | `auditor/suspension.py` in `autonomy.decide`, the conductor's repo loop, `_check_mutating_auth` and validate_patch; `test_autonomy_suspension::test_a_suspended_scope_opens_no_pr_and_others_are_untouched`, `::test_the_conductor_starts_no_missions_in_a_suspended_repo`, `::test_a_suspended_agent_writes_nothing_but_reads_and_a_person_still_work`, `::test_a_zero_tolerance_breach_suspends_everything_and_notifies_once`, `::test_resume_is_refused_while_the_gates_are_red`, `::test_the_record_is_append_only` |
| A scan prompt promoted by the eval's average alone, a prompt verdict below 20 known MEDIUM+ issues (with the retention set, below 20 the incumbent retains) read as anything but `insufficient`, a MEDIUM+ issue the incumbent finds or retains lost without a reasoned waiver, a pass on the retention set alone, or a judge or matcher that sees which prompt an arm had (#224, #278) | `test_prompt_gate::test_a_lost_medium_issue_fails_however_much_is_gained`, `::test_below_the_minimum_sample_is_insufficient_never_a_pass`, `::test_a_waiver_names_a_lost_issue_and_says_why`, `::test_compare_reruns_disagreements_and_judges_blind_to_the_prompts`; `test_prompt_retention::test_a_retained_issue_the_candidate_loses_fails_and_the_sample_is_what_the_incumbent_retains`, `::test_below_20_retained_is_insufficient_and_a_regraded_or_unread_issue_leaves_the_set`, `::test_the_set_alone_never_passes_a_candidate`, `::test_retention_runs_both_arms_reruns_disagreements_and_matches_blind`. Switching the default prompt stays a human commit |
| The retention set (#278) reading a mirror other than by `git show`, cutting a unit from anything but the pack's `base_sha`, or its files (they quote real findings) outside the gitignored `reports/model_eval/` | `test_prompt_retention::test_the_unit_is_cut_at_base_sha_by_its_symbol_and_the_mirror_is_never_written`; `reports/model_eval/` in `.gitignore` |
| Agent feedback on a pack (#242) changing its status, the trust headline or a gate, or being written into the pack | `test_pack_feedback::test_feedback_never_moves_the_pack_or_its_index`, `::test_nothing_that_resolves_closes_or_measures_packs_reads_feedback` |
| An unverified or waived pack's cause (#165) changing its status, the trust headline or a gate | `test_outcome_causes::test_causes_change_no_status_headline_or_gate` |
| A repro-fidelity label (#251) changing a pack's status, the trust headline or a gate, being read by anything that resolves, closes or measures packs, saved without the API token, or its queue (which quotes findings) being committable | `test_repro_fidelity::test_labels_change_no_status_headline_or_gate`, `::test_nothing_that_resolves_closes_or_measures_packs_reads_the_labels`, `::test_saving_a_label_needs_the_token`, `::test_the_queue_quoting_findings_is_gitignored`, `::test_the_queue_reads_tests_from_the_fix_commit_and_never_writes_the_mirror`; `test_api_auth_sweep` |
| The runtime-unchecked list (#252, waivers whose behaviour needs a running system) changing a pack's status, the trust headline or a gate, or being read by anything that resolves, closes or gates packs | `test_runtime_unchecked::test_the_flag_changes_no_status_headline_or_gate`, `::test_nothing_that_resolves_closes_or_gates_packs_reads_it` |
| Revalidation demoting a pack, or touching one not resolved on a waiver or unverified | `test_evidence::test_revalidate_never_demotes`, `::test_revalidate_leaves_a_proven_resolution_alone`, `::test_revalidate_does_nothing_with_the_bar_off` |
| Two agents holding the same pack, or a pack writer overwriting another's change | `test_pack_write_integrity::test_concurrent_claims_have_exactly_one_winner`, `::test_a_second_claim_gets_409_unless_forced`. Writers that load, check and write a pack hold `pack_lock` for the whole step |
| Rewrite a line of `harness_changes.jsonl`, read a harness change's observation below either side's minimum sample as anything but `insufficient` (#223), or judge it on work or a measurement from before the change; a change's spend shown as $0 when it names none or the ledger can't be read, another profile's spend counted, or a $ per unit of gain priced on a thin verdict | `test_harness_changes::test_the_log_is_append_only`, `::test_a_thin_sample_is_never_a_confirmation`, `::test_a_counted_gate_is_judged_on_resolutions_since_the_change_once_there_are_enough`, `::test_a_point_gate_waits_for_a_measurement_taken_after_the_change`; `test_harness_spend::test_spend_accrues_at_read_time_and_the_log_stays_append_only`, `::test_no_spend_is_unknown_never_zero`, `::test_a_profiles_spend_is_its_own`, `::test_usd_per_unit_needs_spend_a_gain_and_a_verdict`, `::test_reading_never_writes_the_ledger` |
| A repro resolution's stored test source (#261) reaching RAG, the pack index, a brief, an attempt or the `validate_patch` response, or kept past its cap (3 files, 8 KB each) | `test_repro_test_source::test_rag_the_index_briefs_and_attempts_never_carry_the_source`, `::test_a_repro_resolution_stores_the_test_it_ran_and_the_response_leaves_it_out`, `::test_the_attempt_history_does_not_grow_with_the_source`, `::test_the_repro_tests_files_come_first_and_the_caps_hold`, `::test_a_rescan_keeps_the_source_byte_for_byte` |
| A rescan dropping or rewriting a pack's `validate_patch` evidence (#230), or the evidence backfill guessing what the status note doesn't say or moving a pack | `test_rescan_keeps_evidence::test_a_rescan_keeps_the_evidence_exactly`, `::test_backfill_guesses_nothing`, `::test_backfill_is_a_dry_run_until_applied_and_never_moves_a_pack` |
| A pack's kept `validate_patch` attempts (#225) changing its status or evidence, being read by anything that resolves or closes packs, growing its brief with the number of attempts, or a request's self-reported `agent` (#231) reaching anything but the attempt, or one that isn't an agent id being stored | `test_pack_attempts::test_recording_keeps_the_last_attempts_and_moves_nothing`, `::test_nothing_that_resolves_or_closes_packs_reads_attempts`, `::test_brief_shows_the_newest_few_and_costs_the_same_however_many`, `::test_a_requests_agent_never_reaches_what_autonomy_reads`, `::test_an_agent_that_is_not_an_agent_id_is_refused` |
| Record a class guard by a sha prefix (a mistyped one waits as `pending` forever, like an unsynced mirror) | `test_class_packs::test_record_guard_validates` |
| A class guard closing a child its rule never fired on, a noqa-waived hit counting as gone, or a silence-only closure counting toward `class_packs.lifecycle` | `test_class_packs::test_child_closes_only_when_its_rule_hit_is_gone`, `::test_a_waived_hit_is_not_a_closure`, `::test_rule_hits_ignores_noqa_and_never_reads_a_failure_as_clean`, `::test_lifecycle_gate_counts_rule_attributed_closures_only` |
| Write a finding class onto a pack without all three models agreeing, or with an unmeasured prompt | `test_pack_classes::test_consensus_needs_every_model`, `::test_no_frozen_prompt_skips` |
| The write-time guard hook counting as evidence or writing a pack, blocking an edit when it can't run, showing an unproven guard's rule, reading a failed check or a commit as a fix, or installing where its settings file (a host path) could be committed | `test_guard_hook::test_nothing_that_resolves_or_closes_packs_reads_the_hook`, `::test_the_hook_never_writes_a_pack`, `::test_a_rule_that_cannot_run_shows_nothing_and_exits_zero`, `::test_an_unproven_guards_rule_is_never_loaded`, `::test_an_unavailable_or_partial_run_never_reads_as_a_fix`, `::test_a_hit_counts_as_handled_only_when_the_whole_file_count_falls`, `::test_install_refuses_the_hook_when_it_cannot_keep_it_out_of_git` |
| A non-Anthropic model seeing a private repo's findings or code, text the opsec gate refuses, or anything when the deny-list is missing; or an outside model's verdict moving a council decision | `test_outside_models::test_outside_sees_public_clean_items_only_and_never_votes`, `::test_scope_sends_only_clean_text_from_public_repos`, `::test_scope_fails_closed_without_a_denylist`; a conductor fallback is Anthropic or local only (`test_llm_batch4::test_a_fallback_never_sends_code_to_an_outside_provider`, `::test_the_checked_in_fallbacks_are_all_allowed`). **UNENFORCED** for a non-Anthropic model chosen as the scan provider or the conductor's main model (`llm_client.py`, `conductor/llm.py`), which have no repo scope |
| A gate passing below its minimum sample | `test_trust_eval::test_failing_and_insufficient`, `::test_stale_or_missing_seeded_eval_is_insufficient`, `test_guard_seeded::test_min_sample_scales_with_proven_guards`, `::test_stale_or_missing_results_are_insufficient` |
| Count a guard seed as caught or missed when the guard's check already fails on the unplanted export, or count an unproven guard toward `guards.seeded_recall` | `test_guard_seeded::test_a_check_that_already_fails_unplanted_is_invalid_not_a_miss`, `::test_no_proven_guards_is_insufficient`, `::test_a_rule_that_cannot_run_makes_the_seed_invalid` |
| Count a guard seed's variant (`dodges`, `fixes`) toward `guards.seeded_recall`, or a dodge of a seed the guard missed | `test_guard_seeded::test_a_missed_dodge_leaves_seeded_recall_alone`, `::test_a_dodge_of_a_seed_the_guard_misses_is_not_counted` |
| The structure scan reading an unreadable repo or file as clean, writing a mirror, or losing a cycle to a lazy import, re-export, relay or package `__init__` | `test_structure::test_an_unreadable_repo_or_file_is_never_clean`, `::test_run_reads_origin_dev_and_never_writes_the_mirror`, `::test_a_cycle_stays_one_however_it_is_dressed`, `::test_a_relay_module_joins_the_cycle`, `::test_a_cycle_through_a_package_init_is_found`, `test_structure_python::test_an_unusable_interpreter_is_an_error_never_a_fallback`, `::test_the_image_parses_every_python_it_can_test` |
| Repo readiness (#164) changing a pack's status, a gate or an autonomy decision, or being read by anything that resolves, closes or gates packs or decides autonomy; reading an unreadable file, mirror, reusable workflow, import or test-env report as a pass or a fail; or writing a mirror | `test_repo_readiness::test_nothing_that_resolves_closes_gates_or_decides_autonomy_reads_it`, `::test_a_run_writes_only_its_report_and_moves_no_pack`, `::test_anything_unreadable_is_unknown_never_pass_or_fail`, `::test_an_unknown_that_could_flip_a_level_leaves_the_level_unknown`, `::test_a_check_that_crashes_is_unknown`, `::test_run_reads_origin_dev_and_never_writes_the_mirror` |
| The prose-rules report (#59) reading an unreadable doc or mirror as no rules or `no_check`, counting a cited check that isn't on `dev` as enforcing, calling a model without `--llm` or on `--dry-run`, taking a model's answer that names a check the repo doesn't list, paying twice for one request, writing a mirror, or being read by anything that resolves, closes or gates packs | `test_prose_rules::test_an_unreadable_doc_makes_the_repo_unknown_never_no_rules`, `::test_an_unreadable_mirror_is_unknown_with_a_reason`, `::test_a_rule_citing_a_test_on_dev_is_enforced_and_one_citing_a_missing_test_is_not`, `::test_seeded_rename_of_a_cited_test_turns_enforced_into_missing_check`, `::test_no_model_or_network_call_without_llm_and_a_dry_run_calls_nothing`, `::test_the_model_pass_takes_only_a_listed_check_and_pays_in_its_own_lane_once`, `::test_a_spent_lane_stops_the_model_pass_and_calls_nothing`, `::test_run_reads_origin_dev_and_never_writes_the_mirror`, `::test_nothing_that_resolves_closes_gates_or_decides_autonomy_reads_it` |
| A row of this table citing a check that doesn't exist, or naming no check without saying **UNENFORCED** | `test_prose_rules::test_every_must_never_row_here_cites_checks_that_exist` |
| A new module cycle in this repo (imports inside functions count; the known list may only shrink) | `test_own_structure::test_no_new_module_cycle_in_this_repo` |
| Resolve a structural pack whose violation is still there, moved, or unread, or on a waiver alone | `test_structural_evidence::test_a_dodge_is_not_gone`, `::test_unknown_is_never_gone`, `::test_no_shortcut_or_waiver_resolves_a_cycle_that_is_still_there`, `::test_a_patchs_tests_cannot_rewrite_the_tree_that_is_judged` |
| The work page or its agent hand-off (`/audit/work/handoff`, MCP `work_handoff`) writing a pack, handing over a pack that isn't open or unverified, or from another repo, or rewriting a line of `work_history.jsonl`; its trend failing the trust refresh | `test_work::test_nothing_on_the_page_or_the_hand_off_writes_a_pack`, `::test_handoff_gives_only_open_or_unverified_packs_of_the_repo_and_says_why_not`, `::test_refresh_snapshots_once_a_day_and_never_rewrites_the_log`, `::test_the_trust_refresh_writes_the_work_trend_and_a_failure_there_never_stops_it`; a page writing its own agent instructions instead of fetching them from the API: `::test_pages_take_their_agent_instructions_from_the_api` |
| Overwrite `trust_history.jsonl`, `trust_eval_history.jsonl`, `pack_savings_history.jsonl` or `autonomy_history.jsonl` | `test_trust_metrics::test_refresh_writes_report_and_appends_history`, `test_trust_eval::test_evaluate_writes_report_and_history`, `test_pack_savings::test_refresh_writes_report_and_appends_history`, `test_autonomy::test_refresh_moves_each_scope_one_step_and_appends_history` |
| A partial RAG send retiring other docs | `test_rag_retire::test_sync_retires_only_what_the_send_replaced`, `::test_failed_delete_is_retried_and_failed_send_retires_nothing` |
| Remove a GitHub label this tool didn't add, or label an external item | `test_linchpin::test_apply_labels_adds_removes_only_its_own_and_records_ledger` |
| Keep calling a local LLM backend after it failed 5 times in a row (each unit paying its timeout), or retry a 4xx | `test_llm_client::test_dead_backend_trips_the_breaker_for_every_client`, `::test_only_transient_errors_are_retried`. `AI_AUDIT_LLM_BREAKER_FAILURES` / `_COOLDOWN_S` (5, 600s) |
| Take a GPU lease for a cloud LLM provider, let a broker that's down or answers 4xx block or fail a run, count a refused or timed-out lease as an LLM-backend failure, or call a broker-supplied node URL that is a cloud metadata address | `test_gpu_lease::test_a_cloud_provider_never_leases`, `::test_unreachable_broker_fails_open_to_the_configured_endpoint`, `::test_broker_4xx_fails_open_and_is_logged`, `::test_a_refused_lease_skips_the_model_without_tripping_the_breaker`, `::test_unsafe_node_urls_are_refused_and_the_lease_released` |
| A wiki build crashing, and publishing nothing, when Anthropic refuses it for the workspace usage limit (it stops like the lane budget) | `test_wiki_usage_limit::test_a_usage_limited_stage_stops_the_build_instead_of_crashing`, `::test_a_usage_limited_sync_request_stops_the_stage` |
| Spend past a lane budget, or a conductor call that isn't recorded (cloud models; local ones are free. **UNENFORCED** for OpenAI and xAI in the scan path, `llm_client.py`) | `test_spend_ledger::test_lane_and_total_caps`, `::test_batch_prefetch_trims_to_budget`, `::test_a_spent_claude_budget_leaves_outside_providers_their_own_caps`; `test_llm_batch4::test_a_spent_lane_refuses_every_cloud_model`, `::test_a_spent_lane_skips_cloud_fallbacks_and_runs_a_local_one`, `::test_every_litellm_call_is_recorded` |
| Suite-rule findings that disagree with argus-ci's CI (a different catalogue or checker) | `test_suite_rules::test_catalogue_is_read_from_dev_not_the_checkout`; the scanner runs argus-ci's own `check.py` |
| A catch-all `except Exception` that neither re-raises nor logs its traceback without a `# noqa: BLE001` giving its reason | ruff `BLE001` in the lint workflow; `test_blind_except_guard::test_repo_has_no_unexplained_blind_except`, `::test_ruff_agrees_on_the_fixtures` |
| A patch's tests, installs or checks seeing the host env (API keys, tokens, `DATABASE_URL`, live service URLs such as the RAG ingest URL) | `auditor/proc.py` `child_env` allowlist at every child that runs audited code; `test_validate_child_env` |
| A patch's test run (pytest, including the repro "fails on `dev`" runs, and npm checks) with a network route out, or reported as passed (or lint-only) when it couldn't be isolated or failed reaching for the network; a project running unisolated without a reasoned entry in `config/validate_network.yaml` or `AI_AUDIT_VALIDATE_NETWORK=allow`, either way unnoted | `auditor/netns.py` (user + network namespace with only `lo`; compose's `docker/seccomp-userns.json` allows exactly that `unshare`); `test_validate_network::test_a_patchs_test_cannot_open_a_socket_to_a_lan_address_or_the_internet`, `::test_without_isolation_python_tests_are_skipped_not_run_and_lint_never_stands_in`, `::test_without_isolation_npm_checks_are_skipped_not_run`, `::test_without_isolation_there_is_no_repro`, `::test_every_patch_test_run_goes_through_the_wrapper`, `::test_a_failure_reaching_for_the_network_is_skipped_not_failed`, `::test_an_allowance_covers_only_its_repo_and_project`. **UNENFORCED** for dependency installs (they need the index) and for patches with neither `.py` nor TS/JS files (`validate_repo`'s `go test`/`cargo test`) |
| A container without an init process (git's detached gc leaves zombies that exhaust its pids) | `test_compose_init::test_every_service_runs_under_init` |
| A scanned repo missing from the ecosystem.md table or flow diagram, `service_roles`, or (argus repos) the brand stages | `test_repo_sets::test_every_scanned_repo_has_an_ecosystem_table_row`, `::test_every_scanned_repo_is_in_the_flow_diagram`, `::test_every_scanned_repo_has_a_service_role`, `::test_every_scanned_argus_repo_has_a_brand_stage` (`NOT_ARGUS` lists the scanned non-argus repos, which have no stage) |
| A flow-diagram arrow into argus-retina that `allowed_calls` doesn't list, or an allowed retina caller the diagram leaves out (a `a / b ──► c` group links every member) | `test_repo_sets::test_the_flow_draws_exactly_the_allowed_calls_into_retina` |
| A home directory checked in, or `~` in config read as the container's `HOME` (`/`) | `test_host_path::test_no_home_directory_is_checked_in`, `::test_host_home_wins_over_the_containers`, `::test_no_usable_home_is_an_error_not_a_root_path`, `::test_compose_passes_the_hosts_home_to_every_service` |
| A demo tape that drops a pack, resolves one without its commit, or carries a path, private address, private repo or deny-listed term (it is refused whole, never redacted) | `test_demo_tape::test_every_listed_pack_is_on_the_tape_and_the_counts_come_from_the_packs`, `::test_a_resolved_pack_without_its_commit_is_refused`, `::test_the_opsec_gate_refuses_the_whole_tape_and_redacts_nothing`, `::test_the_committed_tape_replays_exactly_the_run_it_names`; `demo/build.py` re-gates the tape before writing |
| Serve a brand SVG with scripts or event handlers | `test_ui_topology::test_mark_rejects_active_content` |
| An agent-facing request whose cost grows with the number of packs, or seconds of CPU-bound work inside the API process | `test_hot_paths::test_agent_hot_paths_cost_the_same_at_any_pack_count`, `::test_a_decision_costs_the_same_at_any_pack_count`, `::test_topology_rebuilds_outside_the_api_process`. At runtime, requests over `AI_AUDIT_SLOW_REQUEST_MS` (1000) are counted in `/audit/health` `slow_requests`, which should stay empty |
| README commands that differ from `cli.py`, or a scanned repo's name, internal host, private address or home path in the README (text; check screenshots by eye) | `test_readme::test_readme_commands_match_the_cli`, `::test_readme_names_no_scanned_repo_or_internal_host`, `::test_no_private_addresses_or_home_paths`; rebuild the table with `scripts/update_readme_cli.py` |
| A README or `docs/*.md` change the handbook (docs.dragonhound.dev) would refuse to import: an opsec-gate hit (private address, home or server path, real email), no `#` title, raw HTML other than the README's generated-table markers, a relative link that doesn't resolve, or a guide the README doesn't link | `test_docs_publishable` (argus-scout's copy, with argus-handbook's `opsec.mjs` rules minus its private deny-list) |
| A write request, refused or not, leaving no line in the action log, the log holding a token, header, query or request body, a line of it rewritten, or a pack change without the request id that made it (#269) | the `_log_actions` middleware in `auditor/audit_api.py` (`auditor/action_log.py`); `test_action_log::test_every_non_get_route_writes_one_line_refused_ones_included`, `::test_nothing_secret_is_written`, `::test_the_log_is_append_only`, `::test_a_writes_request_id_is_on_the_pack_it_changed` |
| A revoked or expired agent token acting, a `work` token deciding, forcing a status or giving an `override_reason`, a change recording the request's self-reported `agent` when its token names one, an agent token kept in clear, or an unreadable token file letting a request through (#270) | `auditor/agent_tokens.py` in `_require_mutating_auth`; `test_agent_tokens::test_a_revoked_or_expired_token_is_refused_at_once`, `::test_a_work_token_cant_decide_force_or_override`, `::test_changes_record_the_tokens_agent_never_the_requests`, `::test_the_file_keeps_hashes_only_and_list_shows_none`, `::test_an_unreadable_token_file_opens_nothing` |
| A non-GET endpoint without `_require_mutating_auth`, or a request value spliced into git as an option | `test_api_auth_sweep::test_every_non_get_route_requires_the_token` (exemptions listed with a reason in `OWN_AUTH`), `::test_refs_that_could_become_git_options_are_refused` |
| An MCP tool that bypasses the route it wraps (its auth, validation or claim check), resolves a pack outside `validate_patch`, or shows the model an internal error's text | `test_mcp_server::test_every_write_tool_needs_the_token`, `::test_a_pack_cannot_be_resolved_except_through_validate_patch`, `::test_an_internal_error_never_reaches_the_model`; `test_api_auth_sweep` lists `/mcp` in `OWN_AUTH` |
| A scanned repo's text (code, paths, finding title/description/suggestion, evidence, earlier attempts' failures, the world model) reaching an agent's brief, bundle or hand-off outside an untrusted-data block, or able to close one (#272) | `auditor/untrusted.py` wraps and escapes every such field; `test_untrusted_content::test_a_planted_instruction_stays_inside_its_block_in_a_brief`, `::test_no_fence_line_survives_escaping`, `::test_a_cut_world_model_keeps_its_closing_fence`, `::test_the_bundle_keeps_every_planted_string_in_a_block_and_says_so_once`, `::test_the_brief_route_renders_the_pack_not_an_old_sidecar`, `::test_the_hand_off_keeps_titles_and_paths_in_a_block_and_says_so_once`, `::test_agents_md_and_mcp_say_once_what_the_blocks_are`, `::test_the_planted_instruction_cannot_resolve_the_pack`. **UNENFORCED** for agent feedback shown in a brief, `pr-summary` titles and search results |
| A status webhook sent without the bearer token its target names, or one failing target stopping the others or the wrap-up | `test_status_webhooks::test_a_target_whose_token_is_unset_is_skipped_not_sent_bare`, `::test_a_failing_target_never_stops_the_others`, `::test_bad_config_is_reported_and_never_fatal` |
| Work pushed to `main`, a PR into `main` other than the release, or `main` ahead of `dev` except the release merge commit | `scripts/check_branch_rules.py` in the `Branch rules` workflow: `pr-base` fails a PR into `main` whose head isn't this repo's `dev`; `main-tree` fails when `main`'s tree differs from its merge base with `dev` (`test_branch_rules`). A direct push to `main` is caught after the fact, not refused: that needs branch protection |
| A workflow action, Dockerfile base image or compose/workflow `image:` named by a moveable tag instead of a commit sha or digest (`# pin-exempt: <reason>` only for a locally built image) | `scripts/check_pinned_refs.py` in the `Pinned refs` workflow (a PR runs the base branch's copy); `test_pinned_refs::test_this_repo_is_pinned`, `::test_a_tag_pinned_action_is_flagged`, `::test_a_var_from_without_a_digest_is_flagged`. Dependabot (`.github/dependabot.yml`) bumps the pins |
| An audit profile reading the default profile's repo set, mirrors, rules or autonomy, or writing its reports, packs, caches, decisions, graph or findings DB where the default profile keeps them (or a profile selected after the DB engine bound) | `auditor/profile.py`: activation in `env_loader` overwrites every state path; `test_profile::test_every_repo_set_file_resolves_through_the_profile` (no repo-set path outside `config_path`), `::test_activation_moves_every_state_path_and_blanks_every_outbound_target`, `::test_a_profile_run_writes_only_under_its_state_dir`, `::test_a_db_bound_before_the_profile_stops_the_run`, `::test_the_cli_selects_the_profile_before_the_db_binds`, `::test_a_profile_takes_its_own_pipeline_lock`, `::test_the_api_never_falls_back_to_the_suites_reports` |
| A profile that can't be read, names a suite repo, scans a working checkout, lives (or keeps its state) inside this repo, or shares the suite's DB or RAG collection, running anyway, or as the default profile | `profile.load` refuses it at activation; `test_profile::test_a_bad_profile_is_an_error_never_the_default` |
| A profile publishing or reaching a suite target: wiki build, export, refresh, publish or RAG ingest, the public topology, the demo tape, P0 labels, the agent-awareness install, the ecosystem run, mithrandir or the suite's status webhooks, RAG outside its own collection, the suite-rules scanner, or the suite's overview in its scan prompt | `profile.refuse` at each entry point; `test_profile::test_suite_only_actions_are_refused_in_a_profile`, `::test_the_cli_refuses_suite_only_commands_in_a_profile`, `::test_status_goes_only_to_the_profiles_own_webhooks`, `::test_rag_sends_only_to_the_profiles_own_collection`, `::test_no_suite_rules_or_suite_overview_in_a_profile`, `::test_world_model_packs_leave_out_the_suite_pack` |
| A profile PR above `report` unless the profile's own `autonomy.yaml` raises it, or one that drops the suite's irreversible floor | `autonomy.PROFILE_BASE`; `test_profile::test_autonomy_is_report_only_unless_the_profile_raises_it` |
| Profile spend untagged, past its `budget_usd`, or counted in the default profile's lane caps (it still counts toward the total) | `test_profile::test_profile_spend_is_tagged_and_capped_and_leaves_the_suite_lanes_alone`, `::test_an_old_ledger_gains_the_profile_column` |
| A profile's name or repo checked in (only the generic `contrib/profiles/example` is), or the suite's containers selecting a profile | `test_profile::test_the_checked_in_tree_names_no_profile_repo` (reads the profiles on the machine running it), `::test_compose_never_selects_or_mounts_a_profile`. **UNENFORCED** for commit messages and PR text |
| The default profile behaving differently because profiles exist | `test_profile::test_without_a_profile_nothing_changes`; the rest of the suite runs as the default profile (`conftest._default_profile`) |
| A profile timer whose run overlaps the rest window, another overnight timer or a GPU lease window | `install_overnight_timers.sh --profile` runs `ai-audit profile schedule`; `test_profile::test_a_profile_timer_never_overlaps_a_busy_window`, `::test_every_overnight_timer_and_gpu_window_is_read` |
| Deploy hooks in dragonhound-site, or docs committed into it | **UNENFORCED** here (another repo). Docs go live only by a `docs.lock.json` pin bump on its `dev` |

## Setup and commands

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e .[dev]            # ai-audit CLI; .[semantic] adds faiss-cpu; .[rules] the pinned semgrep
alembic upgrade head             # audit DB (Postgres or SQLite)
python -m pytest tests/ -v

docker compose up -d --build audit-api        # API on :8765
docker compose run --rm --no-deps --build auditor   # one-off ecosystem audit
bash scripts/install_overnight_timers.sh      # rest 00:30 + ecosystem 02:00 user timers
bash scripts/install_overnight_timers.sh --profile <name> --at 06:30 --no-enable   # one audit profile's timer
```

`ai-audit --help` lists every command. The ones agents use most: `packs --bundle --repo <r>`, `packs --id <id> --brief`,
`packs --set-status <s> --id <id>`, `search "q" --repo <r> --kind wiki`, `pr-summary --pack <id> --trailers`,
`eval trust`, `trust`, `pr-intel`, `wiki build --dry-run` (prices a build, no API calls).

Config lives in `config/*.yaml`. Every key in `auditor/config.py` can be overridden by an `AI_AUDIT_*` env var; copy
`.env.example` to `.env`. `AI_AUDIT_PUBLIC_BASE_URL` and the real hosts are only in the local `.env`.

## Facts the code doesn't make obvious

**Mirrors.** The scan set is every `smk762/argus-*` except `argus-docs` (generated output), plus `agent-composer`,
`voluptas`, `dragonhound-site` and this repo, each from its mirror at `~/mirrors/<name>` (`config/repo_mirrors.yaml`), never a working
checkout under `~`. `ai-audit rest-run` syncs them to `dev` first, and
`scripts/sync_repo_mirrors.sh` does it by hand. A mirror is fast-forwarded, or reset with a backup branch after an
upstream rewrite, and a mirror with a unique local commit is never touched (`conductor/mirrors.py`). Mirrors only sync nightly, so `validate_patch` fetches `dev` itself (`auditor/validate_base.py`); the container has no git credential helper, so private repos (voluptas, dragonhound-site) fetch with `GITHUB_TOKEN`, offered only to `https://github.com`. SSHFS mounts
are deprecated. `../argus-core` is a symlink alias for the cortex mirror: suite repos import `@../argus-core/SUITE.md`
on purpose. Topology: [`ecosystem/ecosystem.md`](ecosystem/ecosystem.md).

**Audit profiles** (`auditor/profile.py`, [docs/deployment.md](docs/deployment.md#audit-profiles)). A profile is a repo
set audited apart from `config/`: a directory outside git (`~/.config/ai-code-auditor/profiles/<name>/`, like the eval
gold set) with `profile.yaml`, `ecosystem.yaml` and `repo_mirrors.yaml`; only the generic `contrib/profiles/example` is
checked in, and no profile repo may be named anywhere in the tree. `ai-audit --profile <name>` or `AI_AUDIT_PROFILE_DIR`
selects it; `env_loader.load_env_file` activates it in every process before `auditor/db.py` binds, overwriting every
state path (`profile._STATE_FILES`, `DATABASE_URL`) and outbound target from `.env`. Every config reader resolves
through `profile.config_path`: a repo-set file (`REPO_SET_FILES`) is only ever the profile's. Spend is tagged in the
shared ledger (`spend.profile`): lane caps count the current profile's rows, the total counts everyone's, and
`budget_usd` caps the profile. Its lock keys are its own. Public exports and suite targets call `profile.refuse`; add
that call to any new one. Profile timers run on the host with the other user timers (`~/ai-code-auditor`), from the
host venv, never in compose; 06:30 local clears the rest window (00:30-06:00), batch review (01:30) and ecosystem
(02:00). `validate_patch` for a profile needs an API started in that profile (`api_base_url`); without one, revalidation
is skipped.

**MCP** (#239, `auditor/mcp_server.py`, [docs/mcp.md](docs/mcp.md)). `/mcp` on the API serves the pack loop as tools
(streamable HTTP, stateless). Each tool calls its HTTP route in-process and forwards the caller's token header, so
it adds no rules of its own. `mcp<2` because the pinned semgrep requires `mcp==1.29.0`. After adding a tool, run
`python scripts/gen_mcp_docs.py`.

**Auth.** Read-only pages and JSON need no auth. Every action goes through `_require_mutating_auth`: on this host,
`AI_AUDIT_API_TOKEN` as `X-API-Token`. An agent can instead hold its own token (#270, `ai-audit agent-token add|revoke|list`;
hashes only, in `~/.config/ai-code-auditor/agents/tokens.yaml`), scoped `read`, `work` or `admin`; the server then
records that agent on what it changes. The shared token stays `admin` until it is retired. The same value is in agent-composer's `.env` and in the `env` block of
`~/.claude/settings.json`, so coding agents in any repo have it. The generated `AGENTS.md` block tells agents to read
`AI_AUDIT_PUBLIC_BASE_URL` the same way, or from the Argus suite file, never from their repo's `.env` (#277); the
awareness install says where they will find it, and warns when nowhere.

**Findings and runs.** Only repo audits store findings rows; ecosystem runs store none, so they never count as scans
(trust metrics, GC, the findings trend). A nightly run records the files it couldn't review per repo (`extra.unreviewed_files`), and a `Scan` doesn't `cover` them, so a budget-capped night is a blind spot rather than a night of fixes. Each nightly run also writes the candidates it dropped, by repo, stage and reason (`auditor/dropped_findings.py`, #166; `reports/dropped_findings/`, `/audit/dropped-findings.json`, the Findings page); they are never findings. Findings match on repo, file, type and title, never line, and LLM rewordings in
the same file are paired by title word overlap (`auditor/finding_match.py`). Pack dedupe uses the same match.

**The scan's LLM prompt** is `AUDIT_INSTRUCTIONS_V2` in `auditor/llm_client.py`, chosen by the 2026-11-13 eval.
`AI_AUDIT_LLM_PROMPT=v3` is opt-in until measured. `repo_review` in `config/prompts.yaml` is **not** what the scan uses.
A candidate prompt is promoted only through the prompt gate (#224, `auditor/prompt_gate.py`):
`scripts/model_eval.py --compare haiku-v2:haiku-v3` (paid: `--dry-run` prices it) reviews each unit with both prompts. The
judge sees neither prompt's instructions. A unit where the two disagree on a MEDIUM+ issue is reviewed once more, and an
issue counts as missed only if missed both times. The candidate passes when its severity-weighted gains (fewer false
positives count) exceed its losses and it loses no MEDIUM+ issue the incumbent finds, unless that loss is waived
(`ai-audit prompt-gate <run> --waive`). Below 20 known MEDIUM+ issues the verdict is `insufficient`. A random sample
rarely reaches 20, so `--retention N` (#278, `auditor/prompt_retention.py`) adds a fixed set: N MEDIUM+ packs resolved
on `repro` (at most 4 per repo, seeded), each reviewed in its scan unit cut from the file at the evidence's `base_sha`.
One Opus call per unit, blind to the prompts, says which findings describe the known issue and grades it again (below
MEDIUM leaves the set); disagreements are rerun, and an arm retains an issue matched in either run (`retention.jsonl`).
Then `n` is the issues the incumbent retains, each one the candidate loses blocks, gains and false positives still come
from the random sample, and the set alone (`--n 0`) is never a pass. v2 found every one of these issues, so the set can
only measure losses. Price it with `--dry-run --packs-dir ~/ai-code-auditor/reports` from a worktree. The informational
`prompts.promotion` gate shows the newest verdict, and switching the default stays a commit.

**validate_patch** (`auditor/validator.py`, `validate_patch_tree`) applies the patch to a clean `git archive` of the
`dev` tip, never the live checkout. That tree gets its own `.git` with `HEAD` at the base and the base's tags (objects borrowed through alternates), so tests that read git history run as in CI. Each changed file maps to its nearest project: for `.py`, a dir with
`pyproject.toml`, `setup.py`, `requirements.txt`, or a `tests/` dir holding Python (argus-halo's shell-only `tests/` marks nothing); for TS/JS, the nearest `package.json`
(`auditor/validate_node.py`). A `.py` file with no project marker above it (argus-ci) runs the `test_*.py` beside it from the repo top, one pytest run per directory, in a venv of what the repo's CI installs by name (`--with`, `pip install`) plus a fixed import map (#102). That project's tests or npm checks then run in a cached env built from its declared deps, on the image's Python unless the project's `requires-python` rules it out; then on the oldest version that satisfies it, which uv fetches into the venv cache (`validator.test_python`, #141).
The tests and npm checks (not the installs) run with no network route out (#274, `auditor/netns.py`): a fresh user + network namespace holding only `lo`, which in Docker needs compose's `docker/seccomp-userns.json`. Where isolation is unavailable the tests don't run and the result is skipped, unless `AI_AUDIT_VALIDATE_NETWORK=allow` or the project is listed in `config/validate_network.yaml` (both noted on the result); a failure that reads as reaching for the network is skipped, not failed. `ai-audit test-env` collects the same way and marks a project that collects only with the network (`needs_network_to_collect`).
Failures are compared against the unpatched tree, so only failures the patch introduced count; one of those that passes on a single rerun is reported as a flake, and tests that error on both trees are reported apart from ones that fail on both. The response lists every one of those ids in `base_failures`, per project (the notes abbreviate). When nothing can run,
the result is `lint_only` (Python) or skipped (TS/JS), with a note saying why. A hatch-vcs or setuptools-scm version
module gets a stub. The response names its base (`base_source`, `base_stale`, `behind_by`). A request's `base_ref` (#91) pins an older base for a fix that has already merged; it must be an ancestor of the `dev` tip, and both the patched and the "before" runs use it. One test module that imports an undeclared package stops pytest's collection, so every patch to that project validates lint-only: `ai-audit test-env` (nightly, `auditor/test_env_readiness.py`) collects each project's tests in those same envs and reports the missing modules (`/audit/test-env.json`, Repos page). It must run on the validator's interpreter (the Dockerfile's `ARG PYTHON_VERSION`): from the host it runs itself in the API image, refuses if it can't, and a report from another interpreter is served with `stale_interpreter` (#136).

**Evidence bar** (`auditor/evidence.py`, #58). A pass resolves a pack only with evidence, else it becomes
`unverified`, which is still open work. Bug, security and untyped finding packs need a test from the patch that fails
on `dev` and passes patched. The "fails on `dev`" run copies every test-side file the patch changes (test files, and
anything under a `tests/` dir) onto the dev tree whole, so a helper *defined inside* a test file runs its patched
version there too: a bug in such a helper can't show repro. That is deliberate (mixing dev helpers into a patched test
file would let a test-helper change manufacture the failure the code change is meant to earn), so a patch that only
touches test files resolves as `test_only`, and a mixed patch whose proof needs the old helper takes a waiver.
Other code changes need tests or npm checks to have run. Docs/config-only patches pass.
A `repro` decision also keeps the patched source of the test files it rested on (`repro_sources`: 3 files, 8 KB each, with each whole file's sha256), and every decision its changed paths by class; the response leaves the source out. The evidence records what the tests skipped (`tests`, `validator.pytest_counts`; no counts means unknown, not zero), and a run where nothing passed leaves the pack `unverified`. A `repro` can't rest on a skipped test; `tests`, `test_only` and `structure` can.
`evidence_waiver` (≥ 20 chars) resolves anyway and is recorded. Nothing else sets `resolved` (#268): the status route and CLI refuse it unless a person gives `override_reason` (≥ 20 chars), stored behind `manual override: ` and counted by `evidence.direct_resolve`. An "already fixed on `dev`" pack is proven by validating the fixing commit with `base_ref`. Fix commits carry `Pack:` / `Evidence:` trailers
(`auditor/trailers.py`), which the trust metrics read from `git log`.

**Trust** (epic #64). `auditor/trust_metrics.py` measures whether agent fixes can be trusted, and every trust-upgrade
change is judged against it. `auditor/trust_eval.py` defines the gates: below its minimum sample a gate is
`insufficient`, never a pass. The exit criteria are every gate that isn't pending or informational (`INFORMATIONAL`: today
`class_packs.lifecycle`, `guards.dodge_recall`, `guards.fix_silence` and `guards.write_time`, so guards are judged by `guards.seeded_recall`) passing in each of the last two ISO weeks,
with headline metrics not worse over 4 weekly snapshots. `trust.json`'s `outcome_causes` (`auditor/outcome_causes.py`, #165) gives each unverified or waived pack one cause by rules (validator messages exactly, waiver text by pattern); its precision is read against hand labels in `AI_AUDIT_EVAL_DIR/outcome_cause_labels.json` and is `insufficient` below 50. `repro_fidelity` (`auditor/repro_fidelity.py`, #251) is the share of hand-labelled `repro` resolutions whose test exercises the bug its pack describes (`/ui/repro-labels`; labels in `AI_AUDIT_EVAL_DIR/repro_fidelity_labels.json`), read from the queue the trust refresh writes with each test's source as `validate_patch` ran it (`repro_sources` in the evidence, #261), else from its `Pack:` fix commit; informational, `insufficient` below 50. `auditor/eval_seeded.py` tests the evidence bar against
planted bugs in real mirrors, and `auditor/guard_seeded.py` plants each guarded class's seeds (`config/guard_seeds.yaml`)
in a scratch export to measure every proven class guard's recall (`guards.seeded_recall`); both refresh weekly inside
the gates step. Never tune a seed to make a guard pass: a miss is a finding about the guard. The same goes for a seed's variants (#155). These run nightly after the repo audit, in this order: pack GC, pack classes, class
packs, test-env readiness, repo readiness, the structure scan, revalidation, trust metrics, autonomy, gates, the autonomy kill switch (#273), harness-change observations. The evidence gates judge the last 14 days of resolutions
(`GATE_WINDOW_DAYS`).

**Autonomy** (#61, `auditor/autonomy.py`, `config/autonomy.yaml`). The conductor asks `autonomy.decide` before each
PR: `report` (no PR), `draft_pr` (the default and the floor), `ready_pr` (the ceiling; `auto_merge` stays off until the
config raises it). Each (repo, finding class, agent) scope moves at most one level a night, after the trust metrics, on
`trust.json`'s `by_scope`: that agent's last 20 mature PRs. The agent is who made the fix, as `<tool>[:<model>]`: a
commit's `Agent:` trailer, else a known agent's `Co-Authored-By:` line (`trailers.CO_AUTHOR_AGENTS`: Claude Code gives
`claude-code:claude-opus-5.5`, Cursor `cursor`), else `unknown`, which is measured but never promoted. So a model
upgrade is a new agent and starts again at the default, and the conductor is `conductor:<worker model>`, stamped on its
own commits. A breach of any threshold demotes it, never below the floor;
promotion needs the full window clean, every pack resolved with evidence (no lint-only, no waiver), and 30 days at its
level. Auth, secrets, migrations and data deletion never go above `draft_pr`. The kill switch (#273,
`auditor/suspension.py`, `ai-audit autonomy suspend|resume|suspensions`) overrides all of it: a suspended scope
is `report`, a failed zero-tolerance gate suspends everything nightly and sends the status webhooks, and resume
needs a reason and green gates on a fresh run. `reports/autonomy_history.jsonl` is
append-only: it is the record a promotion rests on.

**Harness change log** (#223, `auditor/harness_changes.py`, `ai-audit harness-change`). Record every change to a prompt, guard,
seed, evidence rule or autonomy setting with `harness-change add`: why, the metric that judges it (a gate id, or
`manual:<name>` for an offline eval such as the scan prompt's model eval), and whether it should get `better` or
`hold`. When a gate metric is judged depends on how it is measured, since work arrives unevenly. The evidence gates
(`since_change`) are recounted over the resolutions since the change only, and judged once those reach the gate's
minimum sample. Gates measured afresh each run (`point`: seeded evals, fixtures, the gold set) take the first
measurement made after the change. Every other gate (`rolling`) waits out the gate window. Nothing is judged before
3 nightly runs (`FLOOR`), and a counted or point change still short at 30 days (`CEILING`) is a final
`insufficient`. A manual metric is observed with
`harness-change observe --value --n --min-n`. Below the minimum sample on either side the verdict is `insufficient`.
`reports/harness_changes.jsonl` is append-only. Shown on `/ui/trust`. Each change can also say what it costs and
what it should buy: `--spend-lane`/`--spend-note-prefix` (window `--spend-since`/`--spend-until`, by default the
change's own, `at` to `judge_after`) name spend ledger rows that are summed when the log is read, read-only and in the
profile the change was recorded in, so later spend counts without rewriting the line; `--spend-usd` and
`harness-change spend <id>` (a new line) add cost paid outside the ledger, such as `scripts/model_eval.py` runs, which
don't write to it. `--expected-effect` is the hoped-for gain in the metric's units, `--expected-value` its worth in
words. The trust page's "Spend vs gain" table shows spend as unknown (never $0) when a change names none or the ledger
can't be read, and $ per unit of gain only with both, a positive gain and a verdict that isn't `insufficient`.

**Finding classes** (#53, `auditor/finding_class.py`, `config/finding_classes.yaml`). The gold set quotes real
findings, so it lives outside the repo in `~/.config/ai-code-auditor/eval/` (`AI_AUDIT_EVAL_DIR`), and tests point that
at an empty dir. Only the blind-labelled `test` set counts toward the gates (precision ≥ 95%, coverage ≥ 80%). As of
2026-11-16 on that set: title rules 87.5% / 32%, the three models agreeing 95.3% / 86%. The council relabelling the gold
set is made of the models being graded, so read scores as agreement, not ground truth. A class is written onto a pack
only when all three models agree, the class has a guard, and the frozen prompt in `reports/_classes/` exists
(`auditor/pack_classes.py`). One class-guard pack per guardable class closes a child only when its proven guard's
own rule (`--guard --rule ruff:B905,…`) fired on the child's code just before the guard, by shared identifiers, never
line numbers, and no longer fires on `dev`, noqa ignored. The scan's silence alone closes nothing. A guard with no
static rule closes no children, and semantic fixes go through `validate_patch` (`auditor/class_packs.py`).

**Outside models** (`auditor/outside_models.py`, `auditor/providers.py`). The council and classifier are all Claude, so
their agreement is correlated. `ai-audit eval classes --council --outside` has each model in `AI_AUDIT_OUTSIDE_MODELS`
whose key is set (default `gemini/gemini-3.8-flash`) answer the council's question on the held-out findings from
public repos that pass the opsec gate, and records how often it lands on the council's label (`outside` in
`council_classes.json`). It has no vote. Replies are cached in `reports/_classes/`, calls are paced for free-tier rate
limits, and a provider in `AI_AUDIT_FREE_TIER_PROVIDERS` is recorded at $0. The usage page shows a collapsible panel per
provider whose key is set or that spent this month. Spend caps are per provider: `AI_AUDIT_BUDGET_TOTAL_USD` counts
Anthropic spend only (it mirrors the Console workspace limit), each outside provider has `AI_AUDIT_BUDGET_<PROVIDER>_USD`
(default $10), and lane caps count every provider. A lane caps only if it is in `DEFAULT_LANE_CAPS`, so `eval` has none.
`scripts/overflow_eval.py` measures an outside model as a stand-in for the Claude scan on the same opsec-gated public
prompts: step one needs no Claude budget (cost, latency, retries, parse rate), `--judge` adds the production Haiku
baseline and the blind Opus judge from `scripts/model_eval.py`.

**Write-time guard hook** (`auditor/guard_hook.py`, `ai-audit guard-check`). A Claude Code `PostToolUse` hook on
`Edit|Write|MultiEdit` runs the suite guard rules and every proven class guard's ruff rule (from any repo that proved it)
on the edited `.py` file, and shows the agent the hits on lines in its `git diff -U0 HEAD` (all lines for a new file), so
baselined debt stays quiet. About 2–3 s per edit, no tokens unless it finds something. It is advice: exit 2 puts the hits
in front of the agent, anything going wrong exits 0, and nothing that resolves or closes packs reads it.
`install_agent_pack_awareness.sh` merges it into each working checkout's untracked `.claude/settings.local.json`, running
this venv's interpreter with `-I` (so a target repo's own `auditor` package can't shadow ours), and adds that file to
`.git/info/exclude`; `--hook-only` installs nothing else, `--no-guard-hook` skips it. Each run appends whole-file hit counts to
`reports/guard_hook_history.jsonl`; the informational `guards.write_time` gate is the share of shown hits gone by the next
check of the same file, comparing whole-file counts so a commit (which empties the diff) or a reworded line isn't a fix.

**Suite rules** (#55, `auditor/suite_rules.py`). The lint catalogue lives in argus-ci (`suite-rules/`), not here. The
scanner runs argus-ci's own `check.py` on the catalogue exported from the mirror's `origin/dev`, so its findings match
CI. Guard-rule hits become findings (source `suite`) whose class comes from `config/finding_classes.yaml` with no model
call. Convention rules such as `silent-except` are not findings. The `rules.fixtures` gate needs at least 5 rules, all
passing their fixtures. In CI, a repo's `.suite-rules-baseline.json` may only shrink.

**Structure** (#154, `auditor/structure.py`, `ai-audit structure`) finds module cycles and private imports inside each
repo, from the mirror's `origin/dev`, Python only. It parses in a child on the image's `AI_AUDIT_SCAN_PYTHON` (newer than the image's own), so newer syntax isn't unreadable; `auditor/structure.py` stays stdlib-only for that. The scan only reports (`reports/structure.json`); its suggested cuts are a hint, wrong about half the time when hand-checked.
A cycle gets a pack only once approved on `/ui/architecture` with a note on what to move (`auditor/structure_packs.py`; decisions in `rules/structure_decisions.json`, outside git). An agent can fill that note in advance (`POST /audit/cycles/{id}/proposal`, `auditor/structure_proposals.py`), and the decision records whether it was approved as written or edited.
`validate_patch` can already judge one (`structure.judge`, #58): it scans fresh exports of dev and dev plus the patch
in a child process, and compares members, not keys. `agent_pack.STRUCTURE_KINDS` and `evidence.STRUCTURE_KINDS` must match. Every import inside a function counts, because that is how
all the cycles it finds today avoid an import error.

**Repo readiness** (#164, `auditor/repo_readiness.py`, `ai-audit readiness`) gives each scanned repo a level from checks read from its mirror's `origin/dev` and the test-env report, no model calls: Runs, Checked, Documented, Guarded. A repo reaches a level when it reached the one before and 80% of that level's own checks pass; an unreadable check is `unknown`, and when one could flip a level the repo's level is `unknown` with the reason. CI is read as what its workflows run, following `uses:` into other mirrors at their `origin/dev` (not the pinned `@ref`). The report (`/audit/readiness.json`, Repos page) sets each level beside the repo's waived and unverified rates with sample sizes; it stays report-only until a level is shown to predict them.

**Prose rules** (#59, `auditor/prose_rules.py`, `ai-audit prose-rules`) reads each scanned repo's AGENTS.md and CLAUDE.md (nested ones too, not under fixtures) from its mirror's `origin/dev` and lists every rule: each rules-table row, and each prose sentence with an imperative keyword (`prose_rules.IMPERATIVE_RE`), outside code and the generated agent-packs block. A rule is `enforced` when it names a check on `dev` (a test, a configured lint code, a workflow, a script; in a rules table's "Enforced by" cell, code too), `unenforced` or `judgment` when it says so, `missing_check` when what it names is gone, `matched` when a test, step or enforced row shares enough words or identifiers with it (a guess, wrong about a third of the time when hand-checked), else `no_check`; `cites_missing` counts the rules naming any check that is gone. The model pass (`--llm`, Haiku, the `prose_rules` lane, cached by request) asks only about `no_check` rules and takes an answer only when it names a listed check; `--dry-run` prices it. It is report-only (`reports/prose_rules.json`, `/audit/prose-rules.json`), not a finding class: a class needs the council and a gold set, and findings need the scan's lifecycle.

**Pack GC** (`auditor/pack_gc.py`) and revalidation are the only things besides an agent or a person that close finding
packs. GC closes `open` packs as `obsolete`, which means "no longer reported", not a fix. A re-found issue reopens
the same pack. A `wontfix` pack is what keeps a re-found false positive closed, so GC closes one only when its file or
cited lines are gone, or it duplicates a pack now resolved or obsolete; never for not being rescanned. Architecture packs (the ecosystem run's policy violations) keep one id per issue across runs (`architecture_pack_id`: rule plus violating path without its line), and that run closes the open ones it no longer reports, in repos it scanned and read whole (`ecosystem/unread.py`; `pack_gc.close_unreported_architecture`, `reports/pack_gc_architecture.json`). Revalidation (`auditor/revalidate.py`, `ai-audit revalidate`) re-sends a merged fix for a waived or
unverified pack through `validate_patch` with `revalidate=true` and only ever records stronger evidence.

**Night page.** Mission outcomes come from the mission files, because mithrandir's worker stats don't count `PARTIAL`.
Spend comes from the ledger's `conductor` lane, because `cost_usd_est` is not filled in.

**Ollama healthcheck** hits `/api/tags` (no model load), not generate.

**GPU leases** (#51, `auditor/gpu_lease.py`). gothmog and the nvidia-smi/imogen/vidita polling are gone: with a
local-Ollama provider, each repo's model calls in the nightly pass hold one argus-iris `ollama:<model>` lease (`batch`,
taken at the first uncached call), and any other Ollama call takes its own. Off unless `ARGUS_GPU_COORDINATOR=broker`
(cortex's `ARGUS_GPU_*` variables; tenant `ai-code-auditor`, manifest `gpu-tenant.yaml`). The calls go to the grant's
vetted `base_url`. A broker that's down or answers 4xx fails open to `AI_AUDIT_LLM_ENDPOINT`; a refusal or timeout
makes no model calls for that repo, so its files are unreviewed (a blind scan). Each lease is in `extra.gpu_leases`.
Footprints are `config/gpu_lease.yaml`'s geometry; `qwen2.5-coder:32b` (about 22 GB) fits neither 8 GB Ollama node.

**Web UI.** Static pages in `auditor/static/` share `ui.css` and `ui.js`, and put `<!--#nav-->` where the server
injects the nav. Pages have no `<style>` or `style=""`: their rules sit at the end of `ui.css` under
`:where(.page-<name>)` on `<body>`, which keeps the cascade a page-local block had (`test_ui::test_every_page_uses_shared_shell`).
There is no build step, and each page has its own JSON endpoint. Markdown goes through
`render_markdown()` (raw HTML escaped), the same renderer the public wiki export uses.

## Wiki and public docs

The pipeline is notes (Haiku), then drafts and a check-and-fix pass (Opus), then the citation pass, all through the
Batch API (`wiki/`). Batch ids hash the request, so reruns never pay twice. Every stage is priced against the `wiki`
spend lane first. Only Python/JS/TS sources are read, so YAML, Terraform or Jinja repos get no pages yet.

dragonhound.dev is the only public copy of the docs: there are no GitHub wikis. `wiki/public.py` exports
`argus-*` public repos (a failed visibility lookup counts as private) through the opsec gate. The gate fails closed and
refuses a page outright; a repo with a refused page is left out whole. `wiki/publish.py` commits the bundle to the
private `smk762/argus-docs` as `argus-docs-bot`, only when the bundle hash changed. dragonhound-site deploys by direct
upload and pins docs in `docs.lock.json`; a pin bump on its `dev` is the review gate. `wiki/refresh.py` (Sundays 04:30)
rebuilds only pages whose cited lines changed, putting public pages first when the budget is short.

`ai-audit wiki topology` (`auditor/topology_public.py`) writes the public topology through the same gate. Copy it to
dragonhound-site's `src/data/topology.json`; a PR there is the review gate. It is a separate build from the internal
`/ui/topology`, which names private repos and violations and is never copied.

## RAG

Every sender goes through `auditor/rag_client.py`, which signs requests with `INGEST_SHARED_SECRET`; it must match
agent-composer's. rag-ingest keeps only id, title, url, path and source per doc, so repo and kind go in `tags`. The
collection is `audit_docs`, and `project_docs` is deprecated. Ids sent per scope are recorded in
`reports/rag_ingested.json`, so ids no longer sent can be retired. Resolved and wontfix packs are retired rather than
re-sent, so retrieval shows open work. Search goes through rag-chat's `/search`, so queries are embedded by the model
that wrote the vectors.

## PR intel and linchpins

`ai-audit pr-intel` runs hourly after merge-poll and writes `reports/pr_intel.json` (`/audit/prs`). The linchpin scan
(`auditor/linchpin.py`) marks P0 the root of a cross-repo dependency chain and every member of a cycle. Labelling P0 on
GitHub is the only GitHub write, and it is opt-in (`--label-p0`, or `AI_AUDIT_LINCHPIN_LABELS=1`).

## Packs

Loop: scan → world model → specialist coding packs, in `reports/agent_packs/` (`INDEX.json`). `/ui/work` lists every
pack a repo needs done, of every kind, and hands a selection to an agent through `GET /audit/work/handoff` (MCP
`work_handoff`): the page copies one line that fetches the instructions from that route, so a loop can call it without
the page. The findings page's copy buttons use the same route (ids from several repos get one part per repo). Every agent hand-off works this way, a UI form plus an API route (`auditor/work.py`). Agents fetch them
themselves; [AGENTS.md](AGENTS.md) has the bundle → claim → fix → `validate_patch` flow.
`python scripts/emit_agent_packs.py` rebuilds world-model and architecture packs, syncs extraction packs, and leaves
finding packs and their status alone. Extraction candidates are proposals: only one approved on `/ui/architecture`
(a decision in `rules/extraction_decisions.json`, outside git) has a pack, and that pack is several PRs, so
`validate_patch` moves it to `in_progress` and the nightly sync resolves it once every copy is gone from `dev`
(`auditor/extraction.py`). Each `validate_patch` run on a pack, failed or not, is kept on it (`verification.attempts`, the last 10, carried over a rescan), and its brief lists the newest 3 so a retry sees what was tried; it is history, never evidence. Candidate ids follow their units across runs, not their rank. Each candidate carries a `copy_risk` (non-test copies,
churn, agent PRs touching the copies), which orders "To decide". In a bundle, a consolidation pack (an approved
extraction, or a `workaround` finding from `auditor/workaround.py`) goes ahead of fixes in the same directory (#60). `bash scripts/install_agent_pack_awareness.sh` writes the flow into the working checkout at `~/<name>` of
each scanned repo, or each `--path`, never a scan mirror (local files only, never git), and leaves this repo's own `AGENTS.md`, the source of the flow, alone (#293). Re-run it after changing the API base or the flow text.

## Branches

`dev` is the default branch and the base for every PR. Cut feature branches from `origin/dev` and bring them up to date by merging `origin/dev`, never `main`. Never push work to `main` or open a PR against it, except the release PR from `dev`: `main` must never be ahead of `dev`, with one exception. A release fast-forwards `main` to a `dev` commit that passed CI (`git push origin origin/dev:main`), then tags it. If `main` is protected, the release is a reviewed PR from `dev` into `main`, and merging it leaves a merge commit on `main` alone. That merge commit is the one exception to the rule: it leaves `main` one commit ahead of `dev` with an identical tree. Leave it there and don't merge `main` back into `dev`. Anything else on `main` that `dev` lacks is a mistake: `git diff $(git merge-base origin/dev origin/main) origin/main` must be empty (right after a release that is `git diff origin/dev origin/main`; CI checks it). Once `main` carries such a commit it can't be fast-forwarded, so later releases are PRs too.
