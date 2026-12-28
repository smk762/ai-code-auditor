import { describe, expect, it } from "vitest";
import { BOX, byModel, fold, harnessOf, layout, lit, type Link, modelOf, OTHER, providerOf, X } from "./layout-flow";

const l = (tier: Link["tier"], agent: string, packs: number): Link => ({ tier, agent, packs });
const LINKS = [l("LOW", "a", 340), l("HIGH", "b", 1), l("MEDIUM", "b", 500), l("HIGH", "c", 90)];

describe("the flow's picture", () => {
  const g = layout(LINKS);
  const column = (c: string) => g.bars.filter((b) => b.column === c);

  it("counts every pack once in each column, and sizes a tier's bar by its packs", () => {
    for (const c of ["tier", "agent"]) expect(column(c).reduce((n, b) => n + b.packs, 0), c).toBe(931);
    const [medium, low] = ["MEDIUM", "LOW"].map((t) => column("tier").find((b) => b.id === t)!);
    expect(medium!.h / low!.h).toBeCloseTo(500 / 340, 1);
    expect(g.ribbons.length).toBe(LINKS.length);
  });

  it("orders models by their tiers so ribbons cross least", () => {
    expect(column("agent").map((b) => b.id)).toEqual(["c", "b", "a"]);
    expect(column("tier").map((b) => b.id)).toEqual(["HIGH", "MEDIUM", "LOW"]);
  });

  it("overlaps no bars or boxes, and keeps every ribbon inside its bar or box", () => {
    for (const c of ["tier", "agent"]) {
      const at = column(c);
      at.slice(1).forEach((b, i) => expect(b.y).toBeGreaterThanOrEqual(at[i]!.y + at[i]!.h));
      expect(at[0]!.y).toBeGreaterThanOrEqual(0);
      expect(at.at(-1)!.y + at.at(-1)!.h).toBeLessThanOrEqual(g.height + 0.01);
    }
    for (const r of g.ribbons) {
      const ys = [...r.d.matchAll(/,(-?[\d.]+)/g)].map((m) => Number(m[1]));
      for (const [c, y] of [["tier", ys[0]!], ["agent", ys.at(-1)!]] as const) {
        const b = g.bars.find((x) => x.column === c && x.id === r.hot[c])!;
        expect(y - r.width / 2, r.key).toBeGreaterThanOrEqual(b.y - 0.1);
        expect(y + r.width / 2, r.key).toBeLessThanOrEqual(b.y + b.h + 0.1);
      }
    }
  });

  it("gives a box the room its text needs, even for a model with few packs", () => {
    const tall = layout([l("LOW", "a", 1), l("LOW", "b", 500)], (m) => (m === "a" ? 70 : 54));
    expect(tall.bars.find((b) => b.column === "agent" && b.id === "a")!.h).toBe(70);
    expect(tall.bars.find((b) => b.column === "agent" && b.id === "b")!.h).toBeGreaterThan(54);
  });

  it("starts at the tier bar and ends at the box", () => {
    expect(g.ribbons[0]!.d).toMatch(new RegExp(`^M${X.tier + 10},[\\d.]+C.* ${X.agent},[\\d.]+$`));
    expect(X.agent + BOX).toBeLessThanOrEqual(860);
  });

  it("keeps one pack visible beside hundreds, and draws the thin ones last", () => {
    expect(g.ribbons.find((r) => r.packs === 1)!.width).toBeGreaterThan(1);
    expect(g.ribbons.at(-1)!.packs).toBe(1);
  });

  it("draws nothing without links", () => expect(layout([]).ribbons).toEqual([]));

  it("leaves out a link whose tier has no bar, instead of throwing the picture away", () => {
    // The page's way in (FlowPage.tsx): the API's flows → byModel → fold → layout. `tier` is one of TIERS in the
    // answer's schema, but a stored record written by another severity map can hold a value outside it, and such a
    // link has no `fromTier` entry: it must be left out, not reach `y1.toFixed(1)` on undefined.
    const flows = [{ tier: "CRITICAL", agent: "fix-loop:opus", packs: 900 }, { tier: "HIGH", agent: "fix-loop:opus", packs: 3 }] as unknown as Link[];
    const { links } = fold(byModel(flows));
    const g = layout(links);
    expect(g.ribbons.map((r) => [r.tier, r.hot.agent, r.packs])).toEqual([["HIGH", "opus", 3]]);
    expect(g.bars.filter((b) => b.column === "tier").map((b) => b.id)).toEqual(["HIGH"]);
    expect(g.ribbons.every((r) => !/NaN|undefined/.test(r.d))).toBe(true);
    expect(layout([l("CRITICAL" as Link["tier"], "a", 5)]).ribbons).toEqual([]);
  });
});

it("does not merge a real model named other into the folded box", () => {
  const kept = fold(byModel([
    { tier: "HIGH", agent: "fix-loop:other", packs: 500 },
    ...Array.from({ length: 10 }, (_, i): Link => ({ tier: i % 2 ? "LOW" : "HIGH", agent: `fix-loop:model-${i}`, packs: 100 - i })),
  ]), 9);
  expect(kept.folded.map((x) => x.agent)).not.toContain("other");
  expect(kept.links.filter((x) => x.agent === "other")).toEqual([l("HIGH", "other", 500)]);
  expect(kept.links.filter((x) => x.agent === OTHER).reduce((n, x) => n + x.packs, 0)).toBe(kept.folded.reduce((n, x) => n + x.packs, 0));

  const small = fold([...Array.from({ length: 9 }, (_, i) => l("HIGH", `model-${i}`, 100 - i)), l("LOW", "other", 1)], 9);
  expect(small.folded.map((x) => x.agent)).toContain("other");
  expect(small.links.some((x) => x.agent === "other")).toBe(false);
  expect(small.links.filter((x) => x.agent === OTHER).reduce((n, x) => n + x.packs, 0)).toBe(small.folded.reduce((n, x) => n + x.packs, 0));
});

it("folds the smallest models into one, keeping every pack", () => {
  const many = Array.from({ length: 12 }, (_, i) => l(i % 2 ? "LOW" : "HIGH", `model-${i}`, 100 - i));
  const { links, folded } = fold(many, 9);
  expect(new Set(links.map((x) => x.agent)).size).toBe(9);
  expect(folded.map((x) => x.agent)).toEqual(["model-8", "model-9", "model-10", "model-11"]);
  expect(links.filter((x) => x.agent === OTHER).map((x) => [x.tier, x.packs])).toEqual([["HIGH", 92 + 90], ["LOW", 91 + 89]]);
  expect(fold(LINKS, 9).folded).toEqual([]);
});

it("names an agent by its model, whatever harness ran it, and adds the packs of one model across who merges", () => {
  expect([modelOf("antigravity:gemini-4-neon"), modelOf("fix-loop:gemini-4-neon"), modelOf("bare")]).toEqual(["gemini-4-neon", "gemini-4-neon", "bare"]);
  expect(harnessOf("fix-loop:gemini-4-neon")).toBe("fix-loop");
  expect(byModel([
    { tier: "LOW", agent: "antigravity:gemini-4-neon", packs: 30 }, { tier: "LOW", agent: "fix-loop:gemini-4-neon", packs: 12 },
    { tier: "LOW", agent: "fix-loop:gemini-4-neon", packs: 3 }, { tier: "MEDIUM", agent: "cursor:grok-4.7", packs: 5 },
  ])).toEqual([l("LOW", "gemini-4-neon", 45), l("MEDIUM", "grok-4.7", 5)]);
});

it("knows who makes a model by its name", () => {
  expect(["claude-opus-5.5", "claude-fable-5.2", "opus-demo", "grok-4.7", "gemini-helium", "gemini-3.5-flash-lite", "mystery-1"].map(providerOf))
    .toEqual(["anthropic", "anthropic", "anthropic", "xai", "google", "google", "other"]);
});

it("a link is lit when every part pointed at is its own", () => {
  expect(LINKS.filter((x) => lit(x, { agent: "b" })).length).toBe(2);
  expect(LINKS.filter((x) => lit(x, { agent: "b", tier: "HIGH" })).length).toBe(1);
  expect(LINKS.filter((x) => lit(x, null)).length).toBe(4);
});
