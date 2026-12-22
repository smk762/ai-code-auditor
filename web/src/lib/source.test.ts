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

  it("draws no chart without its numbers: a table behind View data in the same component, or one said to be on the page", () => {
    // ChartCard and ChartRows take the table as a required prop. A bare <Chart> must sit in a component that also
    // holds a <ViewData>, or say which table on the page has its numbers: {/* table on the page: <which> */}.
    const bare = files.filter((f) => f.name.endsWith(".tsx")).flatMap((f) => [...f.text.matchAll(/<Chart\s/g)].map((m) => {
      const from = f.text.lastIndexOf("\n}\n", m.index) + 1, to = f.text.indexOf("\n}\n", m.index);
      return { name: f.name, part: f.text.slice(from, to < 0 ? undefined : to) };
    }));
    expect(bare.length).toBeGreaterThan(3);
    expect(bare.filter((b) => b.name !== "components/ChartCard.tsx" && !/<ViewData\s|table on the page: \S/.test(b.part)).map((b) => b.name)).toEqual([]);
  });

  it("colours a pack's state in one place: the palette's map, the same on every page", () => {
    expect(holding(/"(todo|in_flight|unverified|resolved|wontfix|duplicate|obsolete|claimed|in_progress)"[^\n}]{0,80}\b(series|neutral)\(/)).toEqual([]); // lib/palette.ts holds the map, keyed by state
  });

  it("works out no trust rank: the rule's inputs are only shown", () => {
    expect(holding(/promotion_needs|\b(run|upper|lower)\s*(>=|<=|<|>)\s*[\w.]*(earn|tolerance|min_sample)/)).toEqual([]);
  });
});
