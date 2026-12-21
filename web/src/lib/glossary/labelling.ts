// Terms only the labelling pages use. A term another area uses too belongs in core.ts.
import type { Terms } from "./terms";

export const LABELLING = {
  // auditor/routes/labelling.py
  counted_label: "A label that goes into the measurement. A skip, such as unclear or unsure, is an answer but is never counted, so a queue can have every item answered and still be short.",
  minimum_sample: "How many counted labels a measurement needs before its result is shown. Below it the number would be too uncertain to act on.",
  // auditor/class_review.py
  neighbourhood: "The packs whose text is closest in meaning to a pack's own, found by comparing embeddings made without the class, so that agreeing on a class is not built in.",
  close_pair: "Two active packs whose text is nearer in meaning than the report's threshold.",
  cosine_distance: "How far apart two texts are in meaning, from their embeddings: nought is the same, and larger is less alike.",
  class_suggestion: "An unclassed pack whose close classed neighbours mostly share one class. Evidence for a person to read: it never writes the class.",
  new_class_candidate: "A group of unclassed packs close to each other and to no classed pack: a mistake that keeps happening and has no name yet.",
  class_split: "A class whose packs fall into separate tight groups, which suggests it is too coarse.",
  class_boundary: "Close pairs of packs whose classes differ, which suggests two classes overlap or are cut too fine.",
  vote_precision: "Of the classed packs the neighbour vote made a prediction for, the share where it named the pack's own class. It says how far to trust a suggestion.",
  vote_coverage: "The share of classed packs the neighbour vote could make a prediction for at all.",
  // auditor/class_gold.py, auditor/finding_class_llm.py
  gold_set: "Findings a person has labelled with their class, used to score the classifier.",
  held_out: "Gold findings kept apart to score a prompt on. Once a prompt is changed after its results were seen, they are development data and a fresh set is needed.",
  blind_set: "Findings nobody has labelled, shown as text and file path only: no class, no model answer and no repo.",
  settle_round: "A second pick on some findings of a scored set: the ones the classifier missed mixed with as many it got right, without saying which is which or what was picked before.",
  class_recheck: "A second look at your own labels in the classes most often read too widely, against the written definitions. The first label is shown.",
  root_mechanism: "What goes wrong in the code itself, as opposed to what follows from it. Classes are picked by the mechanism, not by the consequence.",
  // auditor/recurrence_labels.py, auditor/area_recurrence.py
  same_file_matcher: "The current rule for an issue coming back: a later finding in the same file with a similar title. These labels measure what it misses.",
  blind_recheck: "Some of the same pairs labelled again against a written definition, without saying which were disputed. The first labels are kept as they were.",
  matcher_check: "Pairs the recurrence metric links mixed with pairs it does not, labelled without saying which is which, to measure how often a link is the same defect.",
  // auditor/introduced_labels.py
  introduced_finding: "A finding the post-merge diff audit raised on a line the merge itself added.",
  label_precision: "Of the items labelled real or not real, the share labelled real. Skips are left out.",
  // auditor/harm_labels.py, auditor/autonomy.py
  harm_candidate: "A merged agent pull request with a later fix commit that names it. A person says whether it broke something, only partly fixed its own bug, or was matched by mistake.",
  harm_run: "How many mature verified pull requests in a row a unit has merged with no harm, counted since its last harm.",
  // auditor/repro_fidelity.py, auditor/evidence.py
  evidence_bar: "The server's check that a fix shows what its pack requires before the pack resolves. These labels measure whether the tests it accepted exercise the bug.",
  adjacent_test: "A test of the right code but the wrong property: it checks something near the finding, not the finding.",
  // auditor/outcome_causes.py
  outcome_cause: "Why a pack ended unverified or waived, such as no test or a validator gap. Rules name the cause, and these labels measure the rules.",
} as const satisfies Terms;
