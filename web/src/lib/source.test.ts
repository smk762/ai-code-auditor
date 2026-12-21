import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/** Rules over the app's whole source. `api-types.ts` is generated from the API's contract and the tests name what they
 *  look for, so neither is read. */
const SRC = join(__dirname, "..");
const files = readdirSync(SRC, { recursive: true, encoding: "utf8" })
  .filter((f) => /\.tsx?$/.test(f) && !/\.test\.tsx?$|api-types\.ts$/.test(f))
  .map((f) => ({ name: f.replaceAll("\\", "/"), text: readFileSync(join(SRC, f), "utf8") }));
const holding = (what: RegExp) => files.filter((f) => what.test(f.text)).map((f) => f.name).sort();

describe("the app's source", () => {
  it("is all read", () => {
    expect(files.length).toBeGreaterThan(80);
    expect(files.map((f) => f.name)).toContain("components/Handoff.tsx");
  });

  it("writes no instructions for an agent on the pack loop: they come from /audit/work/handoff", () => {
    expect(holding(/\/audit\/validate_patch|curl[^\n]*\/brief|status\\?"\s*:\s*\\?"claimed/)).toEqual([]);
  });

  it("puts ready-made HTML on a page in two places: the API's rendered markdown, and the app's own theme script", () => {
    expect(holding(/dangerouslySetInnerHTML|\.innerHTML|insertAdjacentHTML|document\.write/)).toEqual(["app/layout.tsx", "components/Markdown.tsx"]);
  });

  it("works out no trust rank: the rule's inputs are only shown", () => {
    expect(holding(/promotion_needs|\b(run|upper|lower)\s*(>=|<=|<|>)\s*[\w.]*(earn|tolerance|min_sample)/)).toEqual([]);
  });
});
