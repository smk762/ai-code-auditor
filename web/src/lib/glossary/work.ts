// Terms only the work pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const WORK = {
  // auditor/work.py (a queue row's `group`), auditor/agent_pack.py (`layer`)
  duplicate_pack: "Closed because another pack covers the same issue. The dedupe step made the closure, so it is bookkeeping and not a person's decision.",
  world_model: "Reference packs that compress a repo's layout and memory for agents to read first. They are context every bundle opens with, never work to hand over.",
  // auditor/pr_cap.py
  open_pr_cap: "The limit on a repo's open pull requests that an agent could finish by itself. At the limit, agents clear one of those before they take a new pack, critical and high ones excepted. Those waiting for a person never count.",
  work_handoff: "How packs reach an agent: the page copies one line, and that line fetches the full instructions from the server. The app never writes the instructions itself.",
  // auditor/pack_feedback.py (blocked_on_repo)
  blocked_on_repo: "An agent reported that the fix waits on something in another repo. Hand-offs leave the pack out until the pull request or issue it names closes, or for a while when it names none.",
  // auditor/triage.py, auditor/person_packs.py
  task_urgent: "One critical or high pack: worth a session now, before the next night.",
  task_file: "A file with many open packs, which one pull request could clear together. Packs agents refused are not counted.",
  task_person: "A file, or a pack with none, whose change only a person may make, so no night of the pack loop clears it.",
  task_decide: "A pack agents refused: they judged it wrong, too big or untestable, or what to do is a person's choice. No agent is offered it again until you decide. Its hand-off has the agent set out the options and what each costs.",
  // auditor/class_packs.py, auditor/pack_classes.py
  class_exception: "A finding its class's guard did not remove: after the guard merged, the rule still fires here or the scan still reports it. It stays open as ordinary work.",
  class_unverified: "A class written by the model classifier when its models agreed, which no person has checked. It groups packs for a guard and closes nothing: a guard closes a finding only on its rule's evidence.",
  guard_proven: "The guard is merged, and its proof test passes on the dev branch and does not pass on the code just before the guard. It fires on a bad example and stays quiet on a good one.",
  // auditor/evidence.py
  evidence_tests: "The evidence a code change that is not a bug fix needs: the project's tests ran and passed. Lint alone is not enough, and neither is a run where every test was skipped.",
  evidence_test_only: "The patch changes only tests, so the fix is the test, and those tests ran. It does not resolve a bug or security pack that cites code.",
  evidence_non_code: "The patch changes only docs or config, with no code and no tests. It does not resolve a bug or security pack.",
  evidence_structure: "For a module cycle, a private import or a shared-helper copy: the scan finds the violation on the dev tree and not on the patched one, and the tests ran.",
  direct_resolve: "Marking a pack resolved by a person's override instead of through the server's patch check. It needs a reason, and a trust gate counts how often it happens.",
  // auditor/area_recurrence.py, auditor/finding_embeddings.py
  cosine_distance: "How far apart two texts are in meaning, such as two findings or two packs, measured between their embeddings. Smaller is closer.",
  // auditor/pack_loop.py, auditor/provider_errors.py
  loop_eligible: "Packs the loop could take: open or unverified work left after its free selection drops what an agent can't resolve, before any session runs.",
  ci_fix_session: "A session the pack loop starts on an agent's pull request whose checks are red or which conflicts with dev. It runs on that pull request's branch, with the failure log.",
  at_limit: "A session that stopped at its own turn or budget limit, or that a plan refused for usage. It is not counted as an error.",
  error_signature: "An error's text with its ids, paths and numbers masked, so errors that differ only in those count as one.",
} as const satisfies Terms;
