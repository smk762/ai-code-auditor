// Terms only the spend pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const SPEND = {
  // auditor/usage_dashboard.py
  lane: "What a model call was for, such as the nightly scan, the pack loop or the wiki. Every call is recorded under one lane, and a lane can have its own monthly cap.",
  process: "One lane's work on one repo or one conductor mission: the finest grain the spend ledger names.",
} as const satisfies Terms;
