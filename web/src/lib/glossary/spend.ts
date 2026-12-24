// Terms only the spend pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const SPEND = {
  // auditor/usage_dashboard.py
  lane: "What a model call was for, such as the nightly scan, the pack loop or the wiki. Every call is recorded under one lane, and a lane can have its own monthly cap.",
  process: "One lane's work on one repo or one conductor mission: the finest grain the spend ledger names.",
  // auditor/spend_ledger.py
  budget_month: "The month the caps are counted over. It starts on the day the API credit renews, which need not be the first of a calendar month.",
  cap: "The most a lane, a provider or the whole account may spend in a budget month. Once it is reached, calls are refused until the reset. No cap means no limit, and a cap of zero refuses every call.",
  // auditor/provider_credit.py
  budget_left: "This budget month's cap minus this month's spend. A provider with no cap has no budget figure.",
  credit_left: "The provider account's prepaid balance: the latest reading a person recorded, minus the spend recorded here after it. Other use of the same account is not seen, so the figure can be too high.",
  credit_reading: "A person's reading of a provider account's prepaid balance, kept with its time. No provider has a balance API the auditor trusts, so with no reading the credit is unknown, never zero.",
  burn_rate: "Recurring spend per day over the last week. Manual entries and one-off baseline sweeps are left out, so one large run does not bend the projection.",
  run_out: "The date the credit left reaches zero at the recurring burn. It warns when that date comes before the budget month resets, or when the credit is already spent.",
  // auditor/spend_forecast.py
  expected_cost: "What a scheduled run is expected to cost: the most its own recent finished runs spent, plus a margin. The most, not the average, because a run refused part-way spent less than it needed. No finished run means no history, never a guess.",
  short_of: "A cap or a credit reading that will not cover the run once the runs due before it have drawn on it.",
  // auditor/tally_client.py (argus-tally)
  net_bill: "What the provider itself says is owed: the cost of every service on the billing account, less the credits it applied. It also holds use the spend ledger cannot see.",
  quota_window: "A rolling allowance of use that refills when its window starts again. What was left before a reset says nothing about now, so it is shown as unknown.",
  // auditor/tally_client.py (argus-tally)
  plan_window: "An allowance in a provider's plan that starts again on its own clock, such as a weekly limit. It is counted as a share used, not in dollars. A window nobody has read is unknown, never unused.",
  recent_rate: "The share of the window used per hour between the first and last of its recent readings. Too few readings, or readings too close together, give no rate.",
  so_far_rate: "The share used divided by the hours since the window began, up to the last reading. One reading is enough for it, but a burst and a steady pace look the same.",
  window_forecast: "The recent rate carried on from the last reading to the reset. There is none when the reading is old, the window has reset since, or the readings are too few or too close together.",
  // auditor/cost_efficiency.py
  correct_verdict: "The finding was judged wrong and the verdict stood: the pack is still closed as wontfix or obsolete and was never reopened. It counts as a success, though weakly, since nobody may have looked again.",
  outcome_nothing: "The work ended with neither a fix nor a standing verdict: handed back, blocked, timed out, unverified, a failed check, or a verdict later reopened. Only this outcome is waste.",
  success_share: "The share of sessions that ended resolved or with a correct verdict. It comes with an interval, since a share from few sessions is not known well.",
  cost_per_success: "Backed cost divided by the number of successes. Its range keeps the mean cost per session fixed and carries the success share's interval, so few successes make it wide.",
  priced: "Sessions with a backed cost. A session nothing priced has an unknown cost, never zero.",
  interactive_unit: "One agent's work on one pack outside the pack loop, usually steered by a person. No ledger row backs it, so its cost is only ever an estimate.",
  plan_session: "A pack-loop session billed to a subscription plan, not the API. Its cost is the session's own estimate at API prices, never money spent.",
  cheaper_model: "Two models that did the same kind of work in the same risk tier, one of them cheaper. The verdict says whether the cheaper one keeps the dearer one's success share, loses it, or has too few sessions to tell.",
  comparison_design: "How a model pair was compared. Randomised: each pack was dealt to a model by a hash of its id. Observational: the same tier and kind of work, but not the same packs, and at different times.",
  repeat_offender: "A scanner rule worked again after another pack of the same rule in the same repo had already been closed wontfix. It is avoidable spend, and the lever is curating the scanner, not the agent.",
  excluded_rule: "Whether the rule is already cut from the scans. An excluded rule makes no new packs; one still in the scans keeps costing a session per pack.",
  wontfix_share: "Of a scanner rule's closed packs, the share closed wontfix and not resolved. A rule whose packs are almost always judged wrong costs a session per pack and gains nothing.",
  // auditor/pack_savings.py
  pack_bundle: "What packs hand an agent for a repo: the briefs of the default mission bundle, kept within a token cap.",
  targeted_reading: "What an agent would read to reach the same work without packs, already knowing where to look: every file the bundle's briefs cite, the README and the ecosystem map. It is the conservative baseline.",
  source_crawl: "Every source file the scan reads in the repo: the cost of finding the work by crawling.",
  orientation: "The agent instruction files and everything they import. They load in every session, with or without packs.",
  // auditor/agent_pack.py
  specialist: "A pack of actionable coding work, as opposed to a world-model pack that only describes the repo. A bundle holds the top-ranked specialists that fit its token cap.",
} as const satisfies Terms;
