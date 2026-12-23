import { readdirSync, readFileSync } from "node:fs";
import { join, posix } from "node:path";
import ts from "typescript";
import { describe, expect, it } from "vitest";

/** Rules over the app's whole source. `api-types.ts` is generated from the API's contract and the tests name what they
 *  look for, so neither is read. */
const SRC = join(__dirname, "..");
const files = readdirSync(SRC, { recursive: true, encoding: "utf8" })
  .filter((f) => /\.tsx?$/.test(f) && !/\.test\.tsx?$|api-types\.ts$/.test(f))
  .map((f) => ({ name: f.replaceAll("\\", "/"), text: readFileSync(join(SRC, f), "utf8") }));
const holding = (what: RegExp) => files.filter((f) => what.test(f.text)).map((f) => f.name).sort();

type Source = { name: string; text: string };
const STATE = /^(todo|in_flight|unverified|resolved|wontfix|duplicate|obsolete|claimed|in_progress)$/;
const COLOURS = /^(series|sequential|diverging|severity|status)$/; // not neutral(): the one grey, for a status no map knows
/** Where a file gives pack states colours of its own, as "file:line". Such a map needn't name a state beside a colour:
 *  `STATUSES.map((s, i) => series(i))` doesn't. So this reads the code: a list of states is any constant that holds two
 *  or more of their names, or is made from such a list, in its own file or imported; and a colour from the palette
 *  (`series()` and the rest, or a colour token's name) may not be chosen inside a loop over one, by its position in
 *  one, or beside a state's own key (where the grey counts too: the check above has only quoted names). `packStatus()` is the way to ask, and lib/palette.ts holds the map. */
function ownPackColours(sources: Source[]): string[] {
  const parsed = new Map(sources.map((f) => [f.name, ts.createSourceFile(f.name, f.text, ts.ScriptTarget.Latest, true, f.name.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS)]));
  const some = (n: ts.Node, is: (n: ts.Node) => boolean): boolean => is(n) || !!ts.forEachChild(n, (c) => some(c, is) || undefined);
  const nameOf = (n: ts.Node) => (ts.isIdentifier(n) || ts.isStringLiteralLike(n) ? n.text : "");
  const statesIn = (n: ts.Node) => {
    const found = new Set<string>();
    some(n, (x) => { if ((ts.isStringLiteralLike(x) || (ts.isIdentifier(x) && ts.isPropertyAssignment(x.parent) && x.parent.name === x)) && STATE.test(x.text)) found.add(x.text); return false; });
    return found.size;
  };
  const bare = (n: ts.Expression): ts.Expression => (ts.isAsExpression(n) || ts.isSatisfiesExpression(n) || ts.isParenthesizedExpression(n) ? bare(n.expression) : n);
  const lists = new Map([...parsed.keys()].map((name) => [name, new Set<string>()])); // each file's names for a list of states
  const colours = new Map([...parsed.keys()].map((name) => [name, new Set<string>()])); // and for the palette's functions
  const uses = (file: string, n: ts.Node) => some(n, (x) => ts.isIdentifier(x) && !!lists.get(file)?.has(x.text)
    && !(ts.isPropertyAccessExpression(x.parent) && x.parent.name === x) && !(ts.isPropertyAssignment(x.parent) && x.parent.name === x));
  const resolve = (from: string, to: string) => {
    const path = to.startsWith("@/") ? to.slice(2) : posix.join(posix.dirname(from), to);
    return [`${path}.ts`, `${path}.tsx`, `${path}/index.ts`, `${path}/index.tsx`].find((f) => parsed.has(f)) ?? `${path}.ts`;
  };
  for (let grew = true; grew;) {
    grew = false;
    const add = (to: Set<string> | undefined, name: string) => { if (to && !to.has(name)) { to.add(name); grew = true; } };
    for (const [file, source] of parsed) some(source, (n) => {
      if (ts.isImportDeclaration(n) && n.importClause?.namedBindings && ts.isNamedImports(n.importClause.namedBindings)) {
        const from = resolve(file, nameOf(n.moduleSpecifier));
        for (const e of n.importClause.namedBindings.elements) {
          const was = (e.propertyName ?? e.name).text;
          if (lists.get(from)?.has(was)) add(lists.get(file), e.name.text);
          if (from === "lib/palette.ts" && COLOURS.test(was)) add(colours.get(file), e.name.text);
        }
      }
      if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.initializer) {
        const v = bare(n.initializer);
        const literal = ts.isArrayLiteralExpression(v) || ts.isObjectLiteralExpression(v);
        // made from a list: a copy, a spread, a map or a filter of one; not a component or a value that only looks at one
        const made = (ts.isIdentifier(v) || ts.isArrayLiteralExpression(v) || ts.isCallExpression(v)) && !some(v, ts.isJsxElement) && uses(file, ts.isCallExpression(v) ? v.expression : v);
        if ((literal && statesIn(v) > 1) || made) add(lists.get(file), n.name.text);
      }
      return false;
    });
  }
  const bad: string[] = [];
  for (const [file, source] of parsed) if (file !== "lib/palette.ts") {
    const isColour = (n: ts.Node) => (ts.isCallExpression(n) && ts.isIdentifier(n.expression) && !!colours.get(file)?.has(n.expression.text))
      || (ts.isStringLiteralLike(n) && /^--(series|seq|sev|div|neutral)\b/.test(n.text)) || (ts.isTemplateHead(n) && /^--(series|seq|sev|div)\b/.test(n.text));
    some(source, (n) => {
      const loop = ts.isCallExpression(n) && ts.isPropertyAccessExpression(n.expression) && uses(file, n.expression.expression)
        && n.arguments.some((a) => (ts.isArrowFunction(a) || ts.isFunctionExpression(a)) && some(a.body, isColour));
      const forOf = ts.isForOfStatement(n) && uses(file, n.expression) && some(n.statement, isColour);
      const place = isColour(n) && ts.isCallExpression(n) && n.arguments.some((a) => uses(file, a));
      const keyed = ts.isPropertyAssignment(n) && STATE.test(nameOf(n.name)) && (isColour(n.initializer) || /^neutral\(/.test(n.initializer.getText()));
      if (loop || forOf || place || keyed) bad.push(`${file}:${source.getLineAndCharacterOfPosition(n.getStart()).line + 1}`);
      return false;
    });
  }
  return [...new Set(bad)].sort();
}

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

  it("maps no list of pack states to colours by position either, wherever the list is written", () => {
    expect(ownPackColours(files)).toEqual([]);
  });

  describe("the check for a pack-state map built by index", () => {
    const PARTS = { name: "app/parts.ts", text: `export const STATUSES = ["open", "claimed", "resolved"] as const;` };
    const palette = `import { series, neutral, packStatus } from "@/lib/palette";\n`;
    const list = `${palette}import { STATUSES } from "./parts";\n`;
    const found = (text: string) => ownPackColours([PARTS, { name: "app/Page.tsx", text }]);
    it.each([
      ["the index of a map over an imported list", `${list}export const P = [...STATUSES.map((s, i) => ({ key: s as string, color: series(i) as string })), { key: "none", color: neutral() }];`],
      ["a list under another name", `${palette}import { STATUSES as ALL } from "@/app/parts";\nconst P = ALL.map((s, i) => series(i));`],
      ["a palette function under another name", `import { series as colour } from "@/lib/palette";\nimport { STATUSES } from "./parts";\nconst P = STATUSES.map((s, i) => colour(i));`],
      ["a list made from the list", `${list}const SHOWN = [...STATUSES, "none"];\nconst P = Object.fromEntries(SHOWN.map((s, i) => [s, series(i)]));`],
      ["its entries", `${list}const P = [...STATUSES.entries()].map(([i, s]) => [s, series(i)]);`],
      ["a loop", `${list}const P = {};\nfor (const s of STATUSES) P[s] = series(n++);`],
      ["the place of a state in the list", `${list}const colour = (s) => series(STATUSES.indexOf(s));`],
      ["a table of places", `${palette}const SLOT = { resolved: 2, wontfix: 1 };\nconst colour = (s) => series(SLOT[s]);`],
      ["a token's name written out", `import { STATUSES } from "./parts";\nconst P = STATUSES.map((s, i) => \`--series-\${i + 1}\`);`],
      ["a colour beside a state's own key", `${palette}const P = { resolved: series(2) };`],
    ])("refuses %s", (_, text) => expect(found(text)).toHaveLength(1));
    it.each([
      ["the palette's own map", `${list}const P = STATUSES.map((s) => ({ key: s, color: packStatus(s) }));`],
      ["other things coloured by index beside a list of states", `${list}const LANES = ["scan", "fix"];\nconst P = LANES.map((l, i) => series(i));\nconst names = STATUSES.map((s) => s.toUpperCase());`],
      ["the grey for a status the map doesn't know", `${list}const P = STATUSES.map((s) => (s === "open" ? packStatus(s) : neutral()));`],
      ["a list of the same name that holds no states", `${palette}const STATUSES = ["pass", "fail"];\nconst P = STATUSES.map((s, i) => series(i));`],
    ])("allows %s", (_, text) => expect(found(text)).toEqual([]));
  });

  it("draws a table with headings in one place: DataTable, or a table of its own that takes useTable's sorting and filter", () => {
    // pack-savings keeps its sort in the address, so its table sorts by its own headings and filters with filterRows
    const own = ["app/ui/pack-savings/SavingsPage.tsx", "components/DataTable.tsx"];
    expect(holding(/<thead\b/).filter((f) => !own.includes(f) && !/\buseTable[<(]/.test(files.find((x) => x.name === f)?.text ?? ""))).toEqual([]);
  });
  it("works out no trust rank: the rule's inputs are only shown", () => {
    expect(holding(/promotion_needs|\b(run|upper|lower)\s*(>=|<=|<|>)\s*[\w.]*(earn|tolerance|min_sample)/)).toEqual([]);
  });
});
