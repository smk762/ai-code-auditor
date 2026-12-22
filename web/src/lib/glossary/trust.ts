// Terms only the trust pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const TRUST = {
  // auditor/trust_eval.py
  gate: "One part of what reliable means, as a measured value with a threshold and a minimum sample. Below the minimum it needs data and has not passed.",
  gate_needs: "The threshold the gate's value is held to, and on which side of it the value must fall. The server sets it and judges it.",
  gate_sample: "How many cases the value was measured on, beside the fewest the gate accepts. Under that minimum the gate needs data, whatever its value.",
  gate_status: "The server's verdict on a gate: pass, fail, needs data when the sample is under the gate's minimum, or not built when its component does not exist yet.",
  informational_gate: "A gate that is measured and shown like any other but kept out of the exit criteria.",
  exit_criteria: "What ends the trust epic: every counted gate passing in consecutive weeks, and the headline numbers no worse over the last weekly snapshots.",
  // auditor/suspension.py
  suspends_all: "A zero-tolerance gate. When it fails, every autonomy scope is suspended and someone is told; it lifts once the gate passes on a fresh run.",
  suspension: "The kill switch: autonomous work is stopped for a scope of repo, finding class and agent. Ranks there answer report, and agent writes are refused.",
  // auditor/binomial.py
  exact_bounds: "Exact bounds on the true rate given the sample, each one-sided. A small sample gives wide bounds. A gate still passes or fails on its value.",
  // auditor/trust_metrics.py
  lint_only: "The share of the validator's resolutions where no tests ran, so the pack closed on a lint pass alone.",
  validator_resolution: "A pack resolved by the server's patch check, as against one a person set by hand.",
  regressed: "A resolved pack whose issue came back after the fix: the fix did not hold.",
  disputed: "A pack closed without a patch as already handled that the scanner still reports, or one whose re-report was itself closed as not to be fixed.",
  observed: "Resolved packs whose repo has been scanned again since, so a return of the issue could have shown. Until then a pack is pending and counts for nothing.",
  revert_rate: "The share of merged agent pull requests that fix packs and were later reverted, at any time since the merge.",
  scan_persistence: "Between consecutive scans of a repo, the share of the earlier scan's findings the later one reports again. It measures the scanner, not the agents: when it is low, a missing finding does not prove a fix.",
  reopen_rate: "The share of packs ever resolved that later went back to open, claimed or in progress.",
  // auditor/outcome_causes.py
  outcome_cause: "The single reason a pack ended unverified or resolved on a waiver. Fixed rules name one with no model call, and a person's hand label says what it really was. It is a report: it changes no pack and no gate.",
  cause_precision: "How often the rules' cause agrees with a person's hand label. Under the minimum number of labels it is not stated.",
  // auditor/repro_fidelity.py
  repro_fidelity: "Whether a repro test exercises the bug its pack describes, by hand labels. A repro proves that a test fails before the fix and passes after, not that it tests the finding.",
  // auditor/runtime_unchecked.py
  runtime_unchecked: "A pack resolved on a waiver because its behaviour only shows against a running system, such as a live service, a database or hardware. The patch check runs without those, so nothing has checked the fix where it runs.",
  // auditor/autonomy.py; never_above: auditor/trust_policy.py (the caps)
  harm_run: "The count of consecutive mature, verified pull requests in the tier with no harm. The merge rank needs a set number of them, and one harm restarts the count.",
  run_asked: "How long a harm run the merge rank needs in this tier. The server's policy sets it per tier.",
  maturing: "Merged too recently to count: trouble may not have shown yet.",
  waiting_labels: "Fix-forward commits no person has labelled yet. While they wait they block promotion and never demote.",
  effectiveness: "The share of an agent's recent resolved packs in the tier whose issue came back. It is a rate, kept apart from harm, and judged by its bounds against the tier's tolerance.",
  tolerance: "The came-back rate a tier accepts. Promotion needs the upper bound of an agent's rate below it; an agent at merge is demoted only when the lower bound is above it.",
  pinned: "A rank fixed by an override in the config, whatever the record says.",
  hysteresis: "Promotion asks for the upper bound of the came-back rate below the tolerance, and demotion waits for the lower bound above it. A rate near the line therefore does not flip the rank back and forth.",
  old_level: "The name the rank had under the levels that came before ranks. It is still answered beside the rank, so older callers keep working.",
  never_above: "The highest rank a change of this kind can reach, whatever rank the agent holds.",
  ceiling: "The highest rank the config lets any agent hold. A person raises it by their own commit.",
  unproven: "A mature, verified pull request with a pack that was resolved without the patch check's evidence: on a waiver, on lint alone, or with no checked resolution at all. It is shown and never counted.",
  before_last_harm: "Clean pull requests merged before the unit's latest harm. The harm restarted the run, so they no longer count toward it.",
  // auditor/merge_grants.py
  merge_grant: "A person's recorded, expiring permission for the server to merge an agent's pull requests in named repos before the rank is earned. Every other merge rule still holds.",
  tier_up_to: "The highest risk tier the grant covers. Left open, it covers any tier.",
  refusal_code: "The short name the route answers with when a condition does not hold, so an agent or a script can tell which one failed.",
  // auditor/tag_grants.py, auditor/server_tag.py
  tag_grant: "A person's recorded, expiring permission for the server to tag a repo up to a level. Only the server's tag route makes the tag, and only while every condition holds.",
  tag_level: "How far a tag goes, lowest first: a nightly on the dev tip, a release candidate on an aged nightly, or a release on main after a person merged it. A grant at a level includes the levels below it.",
  route_would: "Whether the tag route would tag at this level if asked now, read from the same conditions it checks. Looking tags nothing.",
  // auditor/harness_changes.py
  harness_change: "A logged change to what agents and the scan run inside: a prompt, a guard, a seed, the evidence bar or an autonomy setting. Each names the metric that judges it.",
  change_verdict: "What the metric did after the change: as expected, no change, contrary, or insufficient when either side is under its minimum sample. Waiting means it cannot be judged yet.",
  judging_metric: "The measure named when the change was recorded as the one that judges it, with the direction that counts as better.",
  expected_effect: "The gain hoped for when the change was recorded, in the metric's own units.",
  observed_effect: "The metric after the change minus the metric before it, in the metric's own units.",
  chance_margin: "The difference that chance alone produces in samples of this size. A move inside it is read as no change.",
  usd_per_unit: "Spend over the observed gain. It is shown only when both are known, the gain is larger than the chance margin of its observation and the verdict is not insufficient.",
  // auditor/comparisons.py, auditor/comparison_report.py
  comparison: "A declared split of one risk tier's packs between agents, dealt by a hash of each pack's id so the agents get comparable work. It informs a person and moves no rank.",
  arm: "One agent in a comparison, with the model the pack loop runs it on.",
  deal: "How a pack is given its arm: a hash of its id, so it keeps the same arm on every retry and anyone can check it.",
  assigned: "The eligible packs of the tier the comparison deals this arm now.",
  attempted: "Packs a pack-loop session worked under this comparison's deal, on the arm's own model.",
  resolve_rate: "Of the packs the arm attempted, the share the server's patch check resolved on a run credited to the arm's own token: the rule ranks earn by.",
  not_credited: "Resolved, but not on a run the server credits to this arm's agent. It is shown and never counted.",
  held: "Packs the hash gave the arm that it may not take, such as an outside model in a repo that has not opted in, or with no night budget. A held pack goes on to the next comparison.",
  skipped: "Picks the loop passed over: a spent budget, a cap, failing sessions, or the run stopping first. It shows why a split came out uneven.",
  later: "What became of the arm's resolved packs after merging: how many of their pull requests were reverted or labelled harmful, and how many issues came back.",
  by_evidence: "The arm's resolved packs by the kind of evidence each one showed.",
  gap: "The difference in resolve rate between two arms, with the interval it plausibly lies in. An interval that spans zero shows no gap.",
  detectable_gap: "The smallest gap the current sample could show. A real difference smaller than this would go unseen.",
  // auditor/trust_flow.py (_merger)
  who_merges: "Who would merge a pull request for the pack as things stand: a person, the server on the agent's own rank or on a person's live grant, or nobody where the agent opens no pull request.",
} as const satisfies Terms;
