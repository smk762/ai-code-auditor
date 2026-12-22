import { describe, expect, it } from "vitest";
import { place } from "./graph";

const at = (p: ReturnType<typeof place>, ref: string) => { const n = p.nodes.find((x) => x.ref === ref); return n ? [n.col, n.row] : null; };

describe("the waits-on graph's layout", () => {
  it("puts what holds others up on the left, and what waits after it", () => {
    const p = place([{ from: "b#2", to: "a#1" }, { from: "c#3", to: "b#2" }, { from: "d#4", to: "a#1" }]);
    expect([at(p, "a#1"), at(p, "b#2"), at(p, "c#3"), at(p, "d#4")]).toEqual([[0, 0], [1, 0], [2, 0], [1, 1]]);
    expect(p.links.every((l) => !l.back)).toBe(true);
    expect([p.cols, p.rows]).toEqual([3, 2]);
  });

  it("lays out a circle too: one edge runs back, and the rest give the columns", () => {
    const p = place([{ from: "m#3", to: "o#5" }, { from: "o#5", to: "m#3" }]);
    expect(p.links.filter((l) => l.back)).toHaveLength(1);
    expect(new Set(p.nodes.map((n) => n.col))).toEqual(new Set([0, 1]));
  });

  it("stacks separate groups one under another, and draws an edge given twice once", () => {
    const p = place([{ from: "b#2", to: "a#1" }, { from: "b#2", to: "a#1" }, { from: "y#2", to: "x#1" }]);
    expect(p.links).toHaveLength(2);
    expect([at(p, "a#1"), at(p, "x#1")]).toEqual([[0, 0], [0, 1]]);
  });

  it("has nothing to draw for no edges", () => {
    expect(place([])).toEqual({ nodes: [], links: [], cols: 0, rows: 0 });
  });
});
