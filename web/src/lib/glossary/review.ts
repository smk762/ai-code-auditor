// Terms only the review pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const REVIEW = {
  // auditor/ui_repos.py
  dev_tip: "The newest commit on a repo's dev branch, as last polled from GitHub.",
  mirror_behind: "The local mirror the audits read is not yet at the polled dev tip. Mirrors sync in the nightly rest window, so the last scan may have read older code than the tip shown.",
  high_plus: "Critical or high severity: the two that make up the high risk tier.",
  // auditor/test_env_readiness.py
  test_env: "Whether the patch check can build each project's test environment and collect its tests. Where it cannot, every fix to that project is checked on lint alone and can only end unverified or waived.",
  // auditor/repo_readiness.py
  readiness_outcomes: "Each readiness level beside how the fixes in its repos ended. It is for reading only: no gate or autonomy decision uses it until a level is shown to predict outcomes.",
  waived_share: "Of the packs resolved with evidence, the share resolved on a waiver.",
  unverified_share: "Of the packs the patch check has judged, resolved or not, the share left unverified.",
} as const satisfies Terms;
