import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/** Every area's stylesheet stays loaded once its page has been visited, so a rule there reaches every later page.
 *  An area's rule therefore starts from a class only that area puts on the page: its root, or a prefix it owns
 *  (an entry ending in "-"). The kit's sheet (`globals.css`) is the one file that styles bare names. */
const APP = join(__dirname, "..", "app");
const KIT = "globals.css";
const ROOTS: Record<string, readonly string[]> = {
  overview: ["overview"],
  agents: ["agents-page", "agents-"],
  architecture: ["arch-", "cycle-"],
  cost: ["cost"],
  decisions: ["decisions"],
  findings: ["findings", "sevrepo"],
  labelling: ["labelling", "queues", "queue-key", "class-review"],
  live: ["live-page"],
  mcp: ["mcp"],
  night: ["night"],
  "pack-savings": ["savings"],
  packs: ["packs-list", "item-detail"],
  prs: ["prs", "pr-"],
  reports: ["report"],
  repos: ["repos", "repo-"],
  runs: ["runs-page", "run-key", "run-split", "run-notes"],
  timers: ["timers"],
  topology: ["topo", "topo-"],
  trust: ["trust", "flow-", "earned-"],
  usage: ["usage"],
  wiki: ["wiki", "wiki-"],
  work: ["work-page", "work-"],
};

const areaOf = (file: string) => (file.startsWith("ui/") ? file.split("/")[1] ?? "" : file.replace(/\.css$/, ""));
const owns = (root: string, cls: string) => (root.endsWith("-") ? cls.startsWith(root) : cls === root);

/** The selectors of every style rule in a sheet: comments dropped, every at-rule that groups style rules looked into
 *  (`@media`, `@supports`, `@starting-style`, one not yet invented), the ones that hold none (keyframes, a font) not.
 *  A rule nested in a style rule is given as the browser reads it: `&` is the outer selector, which leads without one. */
const NO_RULES = /^@(-\w+-)?(keyframes|font-face|font-feature-values|font-palette-values|property|counter-style|page|position-try|view-transition)\b/;
export function selectors(text: string): string[] {
  const out: string[] = [];
  const src = text.replace(/\/\*[\s\S]*?\*\//g, "");
  let at = 0;
  const block = (end: number, outer: readonly string[]) => {
    while (at < end) {
      const open = src.indexOf("{", at);
      if (open < 0 || open >= end) { at = end; return; }
      const prelude = src.slice(Math.max(src.lastIndexOf("}", open - 1), src.lastIndexOf(";", open - 1), at - 1) + 1, open).trim();
      let depth = 1, close = open + 1;
      for (; close < src.length && depth; close++) depth += src[close] === "{" ? 1 : src[close] === "}" ? -1 : 0;
      at = open + 1;
      if (prelude.startsWith("@")) { if (!NO_RULES.test(prelude)) block(close - 1, outer); }
      else {
        const own = split(prelude).flatMap((s) => (!outer.length ? [s]
          : outer.map((o) => (s.includes("&") ? s.replaceAll("&", o) : `${o} ${s}`))));
        out.push(...own);
        block(close - 1, own);
      }
      at = close;
    }
  };
  block(src.length, []);
  return out;
}

/** A selector list at its top-level commas. */
function split(list: string): string[] {
  const parts: string[] = [];
  let depth = 0, from = 0;
  for (let i = 0; i < list.length; i++) {
    if (list[i] === "(" || list[i] === "[") depth++;
    else if (list[i] === ")" || list[i] === "]") depth--;
    else if (list[i] === "," && !depth) { parts.push(list.slice(from, i)); from = i + 1; }
  }
  return [...parts, list.slice(from)].map((s) => s.replace(/\s+/g, " ").trim()).filter(Boolean);
}

/** The class a selector starts from, past a theme switch on `:root` and an element's name; "" when it starts from none. */
export function lead(selector: string): string {
  const s = selector.replace(/^:root(\[[^\]]*\]|:not\([^)]*\))*\s+/, "");
  return /^[a-z]*\.(-?[_a-zA-Z][\w-]*)/.exec(s)?.[1] ?? "";
}

const classes = (selector: string) => [...selector.matchAll(/\.(-?[_a-zA-Z][\w-]*)/g)].map((m) => m[1] ?? "");

const sheets = readdirSync(APP, { recursive: true, encoding: "utf8" })
  .map((f) => f.replaceAll("\\", "/")).filter((f) => f.endsWith(".css") && f !== KIT).sort()
  .map((file) => ({ file, area: areaOf(file), selectors: selectors(readFileSync(join(APP, file), "utf8")) }));

describe("the selector reader", () => {
  it("reads rules inside @media, skips keyframes and comments, and splits only at top-level commas", () => {
    const css = "/* .no { } */ .a b, .c:is(.d, .e) { x: y } @media (x) { .f { x: y } } @keyframes k { from { x: y } to { x: z } } dialog.g::backdrop { } @starting-style { .h { x: y } } @scope (.i) { .j { x: y } } @font-face { x: y }";
    expect(selectors(css)).toEqual([".a b", ".c:is(.d, .e)", ".f", "dialog.g::backdrop", ".h", ".j"]);
  });
  it("reads a rule nested in a style rule as the browser does", () => {
    const css = ".a { x: y; .b { x: y } &.c, td & { x: y; .d { x: y } } @media (x) { x: y; & .e { x: y } } x: y } .f { x: y }";
    expect(selectors(css)).toEqual([".a", ".a .b", ".a.c", "td .a", ".a.c .d", "td .a .d", ".a .e", ".f"]);
    expect(selectors(".a, .b { .c { x: y } }")).toEqual([".a", ".b", ".a .c", ".b .c"]);
  });
  it("finds the class a selector starts from", () => {
    expect([".a .b", "dialog.a h2", ':root[data-theme="dark"] .a .b', ":root:not([data-theme=\"light\"]) .a", "td .a", ":is(.a, .b) c", "#a .b"].map(lead))
      .toEqual(["a", "a", "a", "a", "", "", ""]);
  });
});

describe("an area's stylesheet", () => {
  it("is all read, and belongs to an area that has said which classes are its own", () => {
    expect(sheets.length).toBeGreaterThan(20);
    expect(sheets.filter((s) => !s.selectors.length).map((s) => s.file)).toEqual([]);
    expect(sheets.filter((s) => !ROOTS[s.area]).map((s) => s.file)).toEqual([]);
  });

  it("starts every rule from a class of its own area: a bare name would restyle the pages visited after it", () => {
    const loose = sheets.flatMap((s) => s.selectors
      .filter((sel) => !(ROOTS[s.area] ?? []).some((r) => owns(r, lead(sel)))).map((sel) => `${s.file}: ${sel}`));
    expect(loose).toEqual([]);
  });

  it("names no other area's class anywhere in a rule", () => {
    const borrowed = sheets.flatMap((s) => s.selectors.flatMap((sel) => classes(sel)
      .filter((c) => Object.entries(ROOTS).some(([area, roots]) => area !== s.area && roots.some((r) => owns(r, c))))
      .map((c) => `${s.file}: .${c} in ${sel}`)));
    expect(borrowed).toEqual([]);
  });

  it("has roots no other area claims and the kit doesn't style", () => {
    const all = Object.entries(ROOTS).flatMap(([area, roots]) => roots.map((root) => ({ area, root })));
    const overlap = (a: string, b: string) => owns(a, b) || owns(b, a) || (a.endsWith("-") && b.endsWith("-") && (a.startsWith(b) || b.startsWith(a)));
    expect(all.flatMap((a) => all.filter((b) => a.area < b.area && overlap(a.root, b.root)).map((b) => `${a.area} .${a.root} / ${b.area} .${b.root}`))).toEqual([]);
    const kit = new Set(selectors(readFileSync(join(APP, KIT), "utf8")).flatMap(classes));
    expect(all.filter(({ root }) => [...kit].some((c) => owns(root, c))).map(({ area, root }) => `${area} .${root}`)).toEqual([]);
  });
});
