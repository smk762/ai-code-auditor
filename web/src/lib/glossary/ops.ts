// Terms only the ops pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const OPS = {
  // auditor/agent_usage.py, auditor/evidence.py
  validation: "One run of the server's patch check on an agent's diff. A pack resolves only through a run that passes and shows its evidence.",
  trailer_merge: "A merged pull request credited to the agent its own commit trailer names. The agent writes that line itself, so it is shown and never counted toward trust.",
  refused_call: "A write request the server answered with a client error.",
  // auditor/agent_tokens.py
  token_scope: "What a token may do, in rising order: read only, the pack loop's writes as its agent, or decisions and overrides too. No scope may do what is a person's alone.",
  rotating: "A token being replaced. The old one keeps working for a short while so its machine can switch to the new one, then stops by itself.",
  machine_label: "The name a token carries for the machine it lives on. Activity is split by it; trust and rank stay per agent.",
  // auditor/ui_runs.py
  pipeline: "The kind of audit a run is. A run's changes are counted against an earlier successful run of the same pipeline.",
  findings_stored: "Findings saved in the database under this run. The pipeline's own count, shown beside it when the two differ, is what the run reported as it ended.",
  stage: "One named step of a run, with the time the run recorded for it.",
  // conductor/missions.py, conductor/session.py, auditor/ui_night.py
  held_at_report: "A confirmed fix that got no draft pull request, because the agent's rank for that work allows a report only. It stays a pack.",
  night_checked: "Confirmed counts findings in the missions' results. Dismissed counts scanner findings filtered out before a mission saw them. Manual review counts the decisions left for a person.",
  scanner_error: "A static scanner that failed on a repo, so that night's static scan is incomplete there.",
  // auditor/class_night.py, auditor/class_coverage.py
  class_coverage: "Of the repos with open findings in a class, how many have a proven guard or a stated exemption. The class guard is done when all of them do.",
  open_baseline: "The open packs already in a finding class, duplicates left out. A guard stops new ones; the baseline is what is still to clear.",
  // auditor/shared_helpers.py
  shared_helper: "A utility the suite's shared library ships, kept in one place by a rule that refuses a local copy of it.",
  copies_left: "Local copies of a shared helper the rule still finds on a repo's dev branch. A copy silenced without a stated reason counts too.",
  helper_exempt: "A copy kept on purpose, with the rule and a reason named on its line. It is counted apart and does not hold the rule back.",
  not_reached: "Repos whose suite-rules workflow runs a version without this rule, or that have no such workflow. Nothing there stops the next copy, however clean the code is today.",
  // auditor/pr_intel.py, auditor/linchpin.py
  stacked: "A pull request whose base branch is another open pull request's branch. It can merge only after that one.",
  wrong_base: "A pull request aimed at the wrong branch: one that is neither the repo's default branch nor another open pull request's, or the release branch when the pull request is not a release.",
  behind: "The pull request's branch lacks commits its base branch has gained. Updating the branch clears it.",
  dependency_cycle: "Open work that waits on each other in a circle: work, not code, whose circles are module cycles. It never clears by itself, so every member is a linchpin and the report suggests which link to cut.",
  // auditor/pr_fixes.py, auditor/pr_scanner.py, auditor/issues_audit.py
  cleanup_crew: "The bots that each work one kind of agent pull request: a merge conflict, red CI, a missing review or a green one ready to merge. One more looks for open issues already fixed or stale.",
  fix_cleared: "The session got its pull request past the block: it merged, stayed green, or a red or conflicting one was left waiting only on its review.",
  handed_over: "The session could not fix the pull request and left it for a person.",
  closable: "An open issue the issues audit found already fixed or stale, listed so a person can close it. It carries the label on GitHub only where the audit is set to publish there.",
  // auditor/merge_trust.py, auditor/trust_metrics.py
  before_record: "Merged before the server began recording which token validated which diff, so no agent can be credited with it.",
  // auditor/watchdog.py, auditor/timers.py
  watchdog: "An hourly check for signals that should be there and are missing: a model that stopped answering, a lane that stopped spending, a scanner that flags nothing. It also rewrites the timers snapshot.",
  job_health: "How a job stands: ok, running, failed on its last run, check when its timer is off or never fired, or paused on purpose in config.",
} as const satisfies Terms;
