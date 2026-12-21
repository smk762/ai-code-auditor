import { describe, expect, it } from "vitest";
import { byModel, type Flow, fold, harnessOf, layout, lit, modelOf, OTHER, providerOf } from "./layout-flow";

const f = (tier: Flow["tier"], agent: string, merger: string, packs: number): Flow => ({ tier, agent, merger, packs });
const FLOWS = [f("LOW", "a", "person", 300), f("LOW", "a", "grant:g1", 40), f("HIGH", "b", "person", 1), f("MEDIUM", "b", "earned", 500),
  f("HIGH", "c", "person", 90)];

describe("the flow's picture", () => {
  const g = layout(FLOWS, ["grant:g1", "grant:unused"]);
  const column = (c: string) => g.bars.filter((b) => b.column === c);

  it("counts every pack once in each column, and sizes each bar by its packs", () => {
    for (const c of ["tier", "agent", "merger"]) expect(column(c).reduce((n, b) => n + b.packs, 0), c).toBe(931);
    const [big, small] = [column("merger").find((b) => b.id === "person")!, column("merger").find((b) => b.id === "earned")!];
    expect(big.h / small.h).toBeCloseTo(391 / 500, 1);
    expect(g.ribbons.length).toBe(FLOWS.length * 2);
  });

  it("orders agents by their tiers so ribbons cross least, the server before a person, and keeps an unused grant", () => {
    expect(column("agent").map((b) => b.id)).toEqual(["c", "b", "a"]);
    expect(column("merger").map((b) => b.id)).toEqual(["earned", "grant:g1", "grant:unused", "person"]);
  });

  it("overlaps no bars or labels, and keeps every ribbon inside its bar", () => {
    for (const c of ["tier", "agent", "merger"]) {
      const at = column(c);
      at.slice(1).forEach((b, i) => expect(b.y - (b.slot - b.h) / 2).toBeGreaterThanOrEqual(at[i]!.y + at[i]!.h + (at[i]!.slot - at[i]!.h) / 2));
      expect(at.at(-1)!.y + at.at(-1)!.h).toBeLessThanOrEqual(g.height + 0.01);
    }
    for (const r of g.ribbons) {
      const [from, to] = r.key.startsWith("in ") ? ["tier", "agent"] as const : ["agent", "merger"] as const;
      const ys = [...r.d.matchAll(/,(-?[\d.]+)/g)].map((m) => Number(m[1]));
      for (const [c, y] of [[from, ys[0]!], [to, ys.at(-1)!]] as const) {
        const b = g.bars.find((x) => x.column === c && x.id === r.hot[c])!;
        expect(y - r.width / 2, r.key).toBeGreaterThanOrEqual(b.y - 0.1);
        expect(y + r.width / 2, r.key).toBeLessThanOrEqual(b.y + b.h + 0.1);
      }
    }
  });

  it("keeps one pack visible beside hundreds, and draws the thin ones last", () => {
    expect(g.ribbons.find((r) => r.packs === 1)!.width).toBeGreaterThan(1);
    expect(g.ribbons.at(-1)!.packs).toBe(1);
  });

  it("draws nothing without flows", () => expect(layout([]).ribbons).toEqual([]));
});

it("folds the smallest agents into one, keeping every pack", () => {
  const many = Array.from({ length: 12 }, (_, i) => f(i % 2 ? "LOW" : "HIGH", `agent-${i}`, "person", 100 - i));
  const { flows, folded } = fold(many, 9);
  expect(new Set(flows.map((x) => x.agent)).size).toBe(9);
  expect(folded.map((x) => x.agent)).toEqual(["agent-8", "agent-9", "agent-10", "agent-11"]);
  expect(flows.filter((x) => x.agent === OTHER).map((x) => [x.tier, x.packs])).toEqual([["HIGH", 92 + 90], ["LOW", 91 + 89]]);
  expect(fold(FLOWS, 9).folded).toEqual([]);
});

it("a flow is lit when every part pointed at is its own", () => {
  expect(FLOWS.filter((x) => lit(x, { agent: "a" })).length).toBe(2);
  expect(FLOWS.filter((x) => lit(x, { agent: "a", merger: "person" })).length).toBe(1);
  expect(FLOWS.filter((x) => lit(x, null)).length).toBe(5);
});

it("names an agent by its model, whatever harness ran it, and adds the packs of one model", () => {
  expect([modelOf("antigravity:gemini-4-neon"), modelOf("fix-loop:gemini-4-neon"), modelOf("bare")]).toEqual(["gemini-4-neon", "gemini-4-neon", "bare"]);
  expect(harnessOf("fix-loop:gemini-4-neon")).toBe("fix-loop");
  const merged = byModel([f("LOW", "antigravity:gemini-4-neon", "person", 30), f("LOW", "fix-loop:gemini-4-neon", "person", 12),
    f("LOW", "fix-loop:gemini-4-neon", "earned", 3), f("MEDIUM", "cursor:grok-4.7", "person", 5)]);
  expect(merged).toEqual([f("LOW", "gemini-4-neon", "person", 42), f("LOW", "gemini-4-neon", "earned", 3), f("MEDIUM", "grok-4.7", "person", 5)]);
});

it("knows who makes a model by its name", () => {
  expect(["claude-opus-5.5", "claude-fable-5.2", "opus-demo", "grok-4.7", "gemini-helium", "gemini-3.5-flash-lite", "mystery-1"].map(providerOf))
    .toEqual(["anthropic", "anthropic", "anthropic", "xai", "google", "google", "other"]);
});
