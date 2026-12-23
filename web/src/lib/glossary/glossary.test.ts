import { describe, expect, it } from "vitest";
import { define, FILES, GLOSSARY, termName } from "./index";

const MAX = 240;
const all = Object.entries(FILES).flatMap(([file, terms]) => Object.entries(terms).map(([key, text]) => ({ file, key, text })));

describe("the glossary", () => {
  it("has the terms every area leans on", () => {
    for (const key of ["finding", "pack", "severity", "evidence", "repro", "unverified", "waiver", "finding_class", "guard", "todo", "in_flight",
      "rank", "unit", "pack_loop", "readiness", "not_reviewed", "partial_scan"]) expect(Object.keys(FILES.core)).toContain(key);
    expect(define("pack")).toMatch(/^One unit of agent work/);
    expect(termName("in_flight")).toBe("in flight");
  });

  it("defines no term twice, in one file or across them", () => {
    const seen = new Map<string, string>();
    for (const { file, key } of all) {
      expect(seen.get(key), `"${key}" is in ${seen.get(key)}.ts and ${file}.ts`).toBeUndefined();
      seen.set(key, file);
    }
    expect(Object.keys(GLOSSARY).length).toBe(all.length);
  });

  it("keys are lower case words joined by _ (a name may hold a digit, as p0 does; a definition may not)", () => {
    for (const { file, key } of all) expect(key, `${file}.ts`).toMatch(/^[a-z][a-z0-9]*(_[a-z0-9]+)*$/);
  });

  it(`each definition is a sentence or two: not empty, at most ${MAX} characters, ending in a full stop`, () => {
    for (const { file, key, text } of all) {
      expect(text.trim(), `${file}.ts "${key}"`).toBe(text);
      expect(text.length, `${file}.ts "${key}" is empty`).toBeGreaterThan(15);
      expect(text.length, `${file}.ts "${key}" is too long`).toBeLessThanOrEqual(MAX);
      expect(text, `${file}.ts "${key}"`).toMatch(/^[A-Z].*\.$/s);
      expect((text.match(/[.!?](\s|$)/g) ?? []).length, `${file}.ts "${key}" has more than three sentences`).toBeLessThanOrEqual(3);
    }
  });

  it("writes out no number: a threshold or a rule's figures are the server's to state (INVARIANTS, the trust page's state)", () => {
    for (const { file, key, text } of all) expect(text, `${file}.ts "${key}"`).not.toMatch(/\d/);
  });
});
