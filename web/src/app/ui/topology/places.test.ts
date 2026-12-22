import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { arrange, edgePath, edgeWidth, type MapData, matches, targets, towards } from "./places";

const data = JSON.parse(readFileSync(join(import.meta.dirname, "../../../../fixtures/structure/map.json"), "utf8")) as MapData;
const spots = arrange(data, (t) => t.length * 6, () => true);

describe("the map's layout", () => {
  it("places the documented flow left to right, and services at the sides", () => {
    const x = (id: string) => targets(data).get(id)?.x ?? NaN;
    expect([x("harbour"), x("lantern"), x("forge"), x("kiln"), x("beacon")]).toEqual(
      [x("harbour"), x("lantern"), x("forge"), x("kiln"), x("beacon")].sort((a, b) => a - b));
    expect(x("svc:ollama")).toBeLessThan(x("harbour"));
    expect(x("svc:redis")).toBeGreaterThan(x("beacon"));
  });
  it("gives every node a spot, none on top of another, and the same one each time", () => {
    expect([...spots.keys()].sort()).toEqual(data.nodes.map((n) => n.id).sort());
    const all = [...spots.values()];
    all.forEach((a, i) => all.slice(i + 1).forEach((b) => expect(Math.hypot(a.x - b.x, a.y - b.y)).toBeGreaterThan(20)));
    expect(arrange(data, (t) => t.length * 6, () => true)).toEqual(spots);
  });
  it("survives a loop in the flow", () => {
    const flow = (source: string, target: string) => ({ source, target, kind: "flow" as const, weight: 1, label: "documented flow" });
    const at = targets({ nodes: data.nodes, edges: [flow("forge", "kiln"), flow("kiln", "forge")] });
    expect([...at.values()].every((p) => Number.isFinite(p.x) && Number.isFinite(p.y))).toBe(true);
  });
  it("draws an edge from outline to outline", () => {
    const at = (x: number) => ({ x, y: 0, r: 10, w: 0, h: 0 });
    expect(edgePath(at(0), at(100))).toBe("M10,0L87,0");
  });
  it("moves with an arrow key only to a node that way", () => {
    const at = new Map([["a", { x: 0, y: 0 }], ["right", { x: 50, y: 10 }], ["far", { x: 200, y: 0 }], ["up", { x: 5, y: -40 }]]);
    expect(["ArrowRight", "ArrowUp", "ArrowLeft", "ArrowDown", "x"].map((k) => towards(at, "a", k))).toEqual(["right", "up", null, null, null]);
  });
  it("finds a node by its name, role or kind", () => {
    const found = (q: string) => data.nodes.filter((n) => matches(n, q)).map((n) => n.id);
    expect(found("QDRANT")).toEqual(["svc:qdrant"]);
    expect(found("workflow engine")).toEqual(["looms"]);
    expect(found("data stores").length).toBe(3);
    expect(found(" ").length).toBe(data.nodes.length);
  });
});

describe("a link's width", () => {
  it("grows with the files it was found in, up to a limit, and only for links read from the code", () => {
    const w = (kind: "imports" | "uses" | "flow" | "violation", weight: number) => edgeWidth({ kind, weight });
    expect(w("imports", 1)).toBeUndefined();
    expect(w("flow", 9)).toBeUndefined();
    expect(w("violation", 3)).toBeUndefined();
    expect(w("imports", 2)).toBeLessThan(w("imports", 9) ?? 0);
    expect(w("uses", 4)).toBeGreaterThan(1);
    expect(w("imports", 100_000)).toBe(w("uses", 100_000));
    expect(w("imports", 100_000)).toBeLessThan(5);
  });
});
