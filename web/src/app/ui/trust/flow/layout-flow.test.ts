import { describe, expect, it } from "vitest";
import { type Flow, layout, lit } from "./layout-flow";

const f = (tier: Flow["tier"], agent: string, merger: string, packs: number): Flow => ({ tier, agent, merger, packs });
const FLOWS = [f("LOW", "a", "person", 300), f("LOW", "a", "grant:g1", 40), f("HIGH", "b", "person", 1), f("MEDIUM", "b", "earned", 500)];

describe("the flow's picture", () => {
  const g = layout(FLOWS, ["grant:g1", "grant:unused"]);
  const column = (c: string) => g.boxes.filter((b) => b.column === c);

  it("counts every pack once in each column", () => {
    for (const c of ["tier", "agent", "merger"]) expect(column(c).reduce((n, b) => n + b.packs, 0), c).toBe(841);
    expect(g.ribbons.length).toBe(FLOWS.length * 2);
  });

  it("puts the busiest agent first, the server before a person, and keeps a grant nothing uses", () => {
    expect(column("agent").map((b) => b.id)).toEqual(["b", "a"]);
    expect(column("merger").map((b) => b.id)).toEqual(["earned", "grant:g1", "grant:unused", "person"]);
  });

  it("overlaps no boxes and keeps every ribbon inside its box", () => {
    for (const c of ["tier", "agent", "merger"]) {
      const at = column(c);
      at.slice(1).forEach((b, i) => expect(b.y).toBeGreaterThanOrEqual(at[i]!.y + at[i]!.h));
      expect(at[0]!.y).toBeGreaterThanOrEqual(0);
      expect(at.at(-1)!.y + at.at(-1)!.h).toBeLessThanOrEqual(g.height + 0.01);
    }
    for (const r of g.ribbons) {
      const [from, to] = r.key.startsWith("in ") ? ["tier", "agent"] as const : ["agent", "merger"] as const;
      const ys = [...r.d.matchAll(/,(-?[\d.]+)/g)].map((m) => Number(m[1]));
      for (const [c, y] of [[from, ys[0]!], [to, ys.at(-1)!]] as const) {
        const b = g.boxes.find((x) => x.column === c && x.id === r.hot[c])!;
        expect(y - r.width / 2, r.key).toBeGreaterThanOrEqual(b.y - 0.1);
        expect(y + r.width / 2, r.key).toBeLessThanOrEqual(b.y + b.h + 0.1);
      }
    }
  });

  it("keeps one pack visible beside hundreds", () => {
    expect(g.ribbons.find((r) => r.tier === "HIGH")!.width).toBeGreaterThan(1);
  });

  it("draws nothing without flows", () => expect(layout([]).ribbons).toEqual([]));
});

it("a flow is lit when every part pointed at is its own", () => {
  expect(FLOWS.filter((x) => lit(x, { agent: "a" })).length).toBe(2);
  expect(FLOWS.filter((x) => lit(x, { agent: "a", merger: "person" })).length).toBe(1);
  expect(FLOWS.filter((x) => lit(x, null)).length).toBe(4);
});
