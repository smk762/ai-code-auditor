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
  // pack statuses: auditor/agent_pack.py, auditor/evidence.py, auditor/pack_gc.py
  claimed: "An agent has taken the pack, so no other agent is offered it. A claim nobody acts on goes stale and is released.",
  resolved: "Closed with a fix that showed its evidence. Only the server's check of the patch resolves a pack; an agent saying so does not.",
  wontfix: "Someone decided not to fix it, usually because the finding is wrong. The decision is kept, so the same report does not reopen the pack.",
  obsolete: "Closed because the scanners no longer report the issue. That is neither a fix nor a decision: the pack reopens if the issue is found again.",
  // auditor/agent_pack.py, auditor/work.py
  kind: "What sort of work a pack is: a finding, a diff review, an architecture violation, a module cycle, an extraction, a class guard or an invariant.",
  score: "A pack's priority number, set from its severity when the pack is made. Among packs of one severity the higher is listed first.",
  // auditor/repo_auditor.py, auditor/static_tools.py (a finding's `source`)
  source: "What reported a finding: the reviewing model, a static scanner such as a linter, the suite's own rules, or a fallback heuristic.",
  // auditor/autonomy.py, auditor/harm_labels.py, auditor/trust_metrics.py, auditor/merge_trust.py
  harm: "A merged change that broke something: its pull request was reverted, or a person judged a later repair of it harmful. One such event drops the unit a rank and restarts its run.",
  fix_forward: "A later fix commit that names an earlier pull request. It is only a candidate for harm until a person labels it, and it blocks promotion while it waits.",
  mature: "Merged long enough ago for trouble to have shown. Only mature pull requests count toward a rank.",
  verified_pr: "A pull request whose exact diff the server saw pass its patch check under the agent's own token. Only these count toward trust: what an agent writes in a commit counts for nothing.",
  recurrence: "A resolved pack's issue coming back: a later scan reports the same problem in the same file again. A pack counts only once a later scan of its repo has run.",
  came_back: "A new finding in the same file as one fixed before, and close to it in meaning. It says the fix should have been a sweep, not a patch.",
  // auditor/binomial.py
  interval: "The range the true rate plausibly lies in, given how many cases were seen. Fewer cases make it wider, and a wide interval means the rate is not yet known well.",
  // auditor/standing_agents.py, conductor/ (CONDUCTOR.md, missions.py)
  standing_agent: "A recurring job an agent session works on a schedule, stated in fixed parts: what it is responsible for, how often it runs, what shows a good run, what to ask about first and when it ends.",
  conductor: "The night's orchestrator. Inside the rest window it plans the audit, hands each task to a worker agent, checks what comes back and writes the wrap-up.",
  mission: "One task the night conductor hands to a worker, such as a security review or a bug hunt of one repo.",
  // auditor/pack_preflight.py, auditor/pr_lease.py
  preflight: "A free check, just before a paid session, that a pack's finding can still hold on the dev branch. A pack that fails is skipped, not closed.",
  lease: "A short hold on an agent's pull request, so that only one session works it at a time. It expires by itself if nobody releases it.",
  // auditor/cost_efficiency.py
  backed_cost: "Money a spend ledger row or a run log records as spent. It is never an estimate.",
  estimated_cost: "A price put on work no ledger row backs, such as plan-billed or interactive sessions, at API rates. It is rough, shown apart, and never added to backed cost.",
  // auditor/linchpin.py
  linchpin: "An open pull request or issue that holds up work in another repo, or that sits in a circle of dependencies which cannot clear by itself.",
  p0: "The label on a linchpin: other work waits on it, so it goes first.",
  // auditor/dropped_findings.py, auditor/structure.py
  dropped: "A candidate the scan discarded before it became a finding, kept with the stage and the reason, so a filter doing its job can be told from a missed problem.",
  violation: "A place where a repo breaks an architecture rule, such as a service calling one it may not, as the ecosystem run reported it. Each is filed as a pack, which the run closes once it no longer finds the violation.",
} as const satisfies Terms;
