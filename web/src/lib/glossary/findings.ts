// Terms only the findings pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const FINDINGS = {
  // auditor/finding_match.py
  reworded: "The same issue reported again in the same file under a differently worded title. It is matched to the earlier report, so it counts as unchanged: neither new nor fixed.",
  // auditor/api_models/findings.py (ListDelta), auditor/routes: the list's change since the previous run
  first_scan: "A repo the previous run did not scan. With nothing to compare against, its findings all count as new, and the change in a total leaves them out.",
  // auditor/llm_client.py (the reviewer names it), auditor/static_tools.py
  finding_type: "What sort of problem a finding is, such as a bug, a security hole or a broken contract. Whatever reports the finding names its type.",
  // auditor/trust_metrics.py (flow_metric)
  finding_flow: "Per week, the findings new to a repo's scan and those gone since its previous scan. A file either scan did not review shows nothing, and a rewording in the same file is paired, not counted.",
  // auditor/dropped_findings.py
  drop_stage: "The step of the scan that discarded a candidate: reading the model's reply, reading each item of the reply, checking suite-rule hits, or removing repeats. Each step counts what came in and what it kept.",
} as const satisfies Terms;
