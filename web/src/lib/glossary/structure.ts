// Terms only the structure pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const STRUCTURE = {
  // auditor/structure.py
  module_cycle: "Modules inside one repo that use each other in a circle. One entry per circle, named by its members, and an import inside a function still counts.",
  fewest_cuts: "The fewest imports whose removal leaves no circle. A hint, not a fix: it counts imports and cannot see which dependency is the real one.",
  lazy_import: "An import written inside a function, so it runs only when the function does. It still counts toward a cycle, and moving an import there removes nothing.",
  implicit_import: "An import the file never writes: importing from a package makes Python run that package's own module first, so the file depends on it all the same.",
  not_read_whole: "A repo the structure scan could not read completely. Its list of cycles may be short, and a cycle missing from it is not known to be gone.",
  // auditor/structure_packs.py
  cycle_proposal: "An agent's suggestion for breaking a cycle: which imports to remove and add, why, and how confident it is. A person approves, edits or dismisses it; nothing is written until then.",
  // config/architecture_rules.yaml, auditor/ui_arch.py
  architecture_rule: "A rule about how repos may depend on each other, kept in the architecture rules file. The ecosystem run reports each place a repo breaks one.",
  architecture_violation: "A place where a repo breaks an architecture rule, as the ecosystem run reported it. Each is filed as a pack, which the run closes once it no longer finds the violation.",
  // auditor/extraction.py
  extraction_candidate: "Logic duplicated across repos that could become one shared helper. It is a proposal, not work: it becomes a pack only when a person approves it and names where the shared code goes.",
  copy_risk: "How likely an agent is to copy the duplicated logic again, as a score. It rises with the number of copies outside tests, with how much they change, and with how many agent pull requests touched them.",
  copy_unit: "One copy of the duplicated logic in one file. Each sync reads the chosen copies again: one whose file no longer defines the symbol is gone, and one that cannot be read is unknown, never gone.",
  // patterns/pattern_proposer.py, auditor/contracts.py (PatternProposal)
  pattern_proposal: "A usage pattern the ecosystem run saw across repos and proposes standardising, with a recommendation and a note on the risk. A new proposal starts as pending.",
  // auditor/ui_topology.py
  documented_flow: "A link drawn from the pipeline diagram in the ecosystem document: what the suite says feeds what.",
  code_import: "A link read from the code: one repo's source imports another repo's package.",
  service_use: "A link read from the code: a repo's source mentions a known outside service in enough files to count.",
  policy_link: "A link that breaks an architecture rule. It is drawn from the violation the ecosystem run reported, and leads to its pack.",
  pipeline_stage: "Where a repo sits in the suite's pipeline, such as data, training or apps. It is the colour of the eye in the repo's mark.",
  // auditor/ui_wiki.py, wiki/build.py, wiki/citations.py
  wiki_citation: "A claim's pointer to the lines of code it rests on. Every citation is checked against the code at the commit the page was built from, and links to those exact lines.",
  dropped_claim: "A sentence the citation check removed from a wiki page because what it cited was not there. The reader never sees it; the count says how much the model got wrong.",
  stale_page: "A wiki page whose last rebuild failed, so the earlier version is still shown.",
  wiki_behind: "The repo's dev branch has moved on since the wiki was built from it. The pages describe the older commit, and the citations still point at the lines that were checked.",
  // auditor/mcp_server.py, auditor/ui_mcp.py
  mcp_tool: "One action the audit server offers a coding agent over the Model Context Protocol. A read-only tool changes nothing; one that changes state needs the agent's own token.",
} as const satisfies Terms;
