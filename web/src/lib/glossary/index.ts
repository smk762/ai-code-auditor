// The glossary: one definition per term, so a term reads the same on every page. An info tip takes a key from here
// (`<InfoTip term="pack" />`, `term=` on a card, a tile or a column), and a key that isn't here fails typecheck.
// Add a term to its area's file, or to core.ts when more than one area uses it. glossary.test.ts holds the rules:
// no key twice, a sentence or two, and no numbers (a threshold is the server's to state, not the app's).
import { CORE } from "./core";
import { FINDINGS } from "./findings";
import { LABELLING } from "./labelling";
import { OPS } from "./ops";
import { REVIEW } from "./review";
import { SPEND } from "./spend";
import { STRUCTURE } from "./structure";
import { TRUST } from "./trust";
import { WORK } from "./work";

/** Each file's terms, by file name. */
export const FILES = { core: CORE, review: REVIEW, findings: FINDINGS, work: WORK, trust: TRUST, spend: SPEND, ops: OPS, structure: STRUCTURE, labelling: LABELLING } as const;

export const GLOSSARY = { ...CORE, ...REVIEW, ...FINDINGS, ...WORK, ...TRUST, ...SPEND, ...OPS, ...STRUCTURE, ...LABELLING } as const;

/** A glossary key. */
export type Term = keyof typeof GLOSSARY;

/** A term's definition. */
export const define = (term: Term): string => GLOSSARY[term];

/** A term's key in words: "in_flight" → "in flight". */
export const termName = (term: Term): string => term.replace(/_/g, " ");
