// Terms more than one area uses. Each is defined from the module that owns it (named beside it), in a sentence or
// two a newcomer can read: what the thing is, never a threshold or a rule's numbers, which the server holds.
import type { Terms } from "./terms";

export const CORE = {
  // auditor/agent_pack.py
  finding: "One problem a scan reported in a repo's code. A finding is a report, not work: the work on it is a pack.",
  pack: "One unit of agent work, usually made from one finding: a brief saying what to change and what proves the fix. Packs build up across scans until each is closed.",
  severity: "How bad a finding is if it is real: critical, high, medium, low or info. It sets the order packs are worked in and the risk tier their work counts in.",
  // auditor/risk.py
  tier: "A band of severities. Low takes low and info, medium stands alone, and high takes high and critical. Trust is earned per tier.",
  // auditor/evidence.py
  evidence: "What a fix has to show before its pack counts as resolved. For a bug that is a test that fails before the fix and passes with it; passing lint alone is never enough.",
  repro: "The evidence a bug or security fix needs: a test in the patch that fails on the dev branch and passes on the patched code.",
  unverified: "The fix passed its checks but showed no evidence that the problem is gone. It is still open work, at lower priority.",
  waiver: "A stated reason a fix cannot show the usual evidence, such as needing hardware or a live service. It is recorded on the pack and counted, so a habit of waiving shows.",
  // auditor/finding_class.py, auditor/class_packs.py
  finding_class: "Which kind of mistake a finding is, such as a missing timeout. A finding nothing can place with confidence stays unclassified, because a wrong class sends a guard after the wrong thing.",
  guard: "A check that stops a whole class of mistake coming back in a repo: a lint rule, or a shared helper with a rule that steers code to it. One guard task replaces many separate fixes.",
  // web/src/app/ui/work/show.ts
  todo: "Open and ready to hand to an agent.",
  in_flight: "Claimed by an agent, or in progress.",
  // auditor/autonomy.py
  rank: "What an agent may do in a risk tier: report findings only, open pull requests a person merges, or merge its own on green CI. It is earned on the server's record of the agent's merged work and lost when a change does harm.",
  unit: "One agent in one risk tier. Trust is earned and shown per unit, so an agent can hold one rank for low-risk work and another for high.",
  // auditor/pack_loop.py
  pack_loop: "The nightly job that, after the scan, works the most severe packs an agent can resolve, one agent session per pack, and records what each one cost and achieved.",
  // auditor/repo_readiness.py
  readiness: "How ready a repo is for agent work, in four levels that each stand on the one before: runs, checked, documented and guarded. It is a report read from the repo's dev branch and gates nothing.",
  // auditor/repo_auditor.py
  not_reviewed: "Files a scan did not read all of, because it ran over budget or they were not in its cache. The scan cannot vouch for them: a finding that is gone from one is not known to be fixed.",
  partial_scan: "A run that did not review every file. Its counts are a floor, since the files it skipped may hold findings it does not show.",
} as const satisfies Terms;
