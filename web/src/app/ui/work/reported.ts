// why agents refused a pack (pack_feedback.CATEGORY_HINTS)
export const REPORTED: Record<string, string> = {
  false_positive: "the finding is wrong", too_big: "too big for one pull request", blocked_by_env: "can't be tested here",
  needs_human: "what to do is your choice", cant_reproduce: "the failure couldn't be reproduced", unclear: "the brief is unclear",
  already_fixed: "already fixed", harness_problem: "our tools got in the way", other: "another reason", blocked_on_repo: "the fix is in another repo",
  reconsider: "asks to look again",
};
