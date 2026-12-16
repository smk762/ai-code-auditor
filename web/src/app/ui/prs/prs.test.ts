import { describe, expect, it } from "vitest";
import report from "../../../../fixtures/review/prs.json";
import { held, inState, ofRepo, planRows, type Report, type Step } from "./prs";

const d = report as unknown as Report;
const step = (n: number, more: Partial<Step> = {}): Step =>
  ({ step: n, ref: `forge#${n}`, url: "", title: "", state: "ready", action: "Merge", after: [], unblocks: [], release: false, p0: false, score: 1, ...more });

describe("the suggested order", () => {
  it("folds only neighbouring plain merges, and keeps each row's place in the whole order", () => {
    const rows = planRows([step(1), step(2), step(3, { action: "Fix failing CI" }), step(4), step(5, { release: true }), step(6, { after: ["x#1"] })]);
    expect(rows.map((r) => ["merges" in r ? r.merges.length : r.step.action, r.at])).toEqual([[2, 1], ["Fix failing CI", 3], [1, 4], ["Merge", 5], ["Merge", 6]]);
  });
  it("matches a repo by its whole name", () => {
    expect(ofRepo("forge#1", "forge")).toBe(true);
    expect(ofRepo("forge-web#1", "forge")).toBe(false);
  });
});

describe("what to clear first", () => {
  it("shows a cycle once, not again for each of its members", () => {
    expect(held(d, "").cycles).toHaveLength(1);
    expect(held(d, "").roots.map((l) => l.ref)).toEqual(["forge#12"]);
  });
  it("includes what holds a repo up from another one", () => {
    expect(held(d, "harbour").roots.map((l) => l.ref)).toEqual(["forge#12"]);
    expect(held(d, "harbour").cycles).toEqual([]);
    expect(held(d, "quill").roots).toEqual([]);
  });
  it("includes a cycle between other repos that holds this one up", () => {
    const behind = { ...d, linchpins: d.linchpins.map((l) => (l.cycle ? { ...l, repos_held: [...l.repos_held, "quill"] } : l)) };
    expect(held(behind, "quill").cycles.map((c) => c.id)).toEqual(["cycle-1"]);
    expect(held(behind, "quill").roots).toEqual([]);
  });
});

it("idle and P0 cut across the states", () => {
  const n = (s: string) => d.prs.filter((p) => inState(p, s, d.stale_days)).length;
  expect([n(""), n("p0"), n("blocked"), n("ready"), n("draft"), n("idle")]).toEqual([8, 1, 2, 3, 1, 2]);
});
