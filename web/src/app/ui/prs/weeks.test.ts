import { describe, expect, it } from "vitest";
import { monday, weeks } from "./weeks";

const m = (at: string | null, who = "a", more: Partial<{ reverted: boolean; fixed: boolean; mature: boolean }> = {}) =>
  ({ at, who, reverted: false, fixed: false, mature: true, ...more });

describe("merges per week", () => {
  it("a week starts on Monday, in UTC", () => {
    expect(monday("2026-01-04T23:59:00+00:00")).toBe("2025-12-29"); // a Sunday
    expect(monday("2026-01-05T00:00:00+00:00")).toBe("2026-01-05");
    expect(monday("2026-01-05T01:00:00+03:00")).toBe("2025-12-29"); // still Sunday in UTC
    expect(monday("not a time")).toBeNull();
  });

  it("counts by who is credited, with what was reverted, fixed forward or is still maturing", () => {
    const got = weeks([m("2026-01-06T10:00:00Z"), m("2026-01-07T10:00:00Z", "b", { reverted: true, mature: false }), m("2026-01-08T10:00:00Z", "a", { fixed: true })]);
    expect(got).toEqual([{ week: "2026-01-05", merged: 3, by: { a: 2, b: 1 }, reverts: 1, fixes: 1, both: 0, maturing: 1 }]);
  });

  it("says how many were both reverted and fixed forward, so a stack of the two counts a PR once", () => {
    const [w] = weeks([m("2026-01-06T10:00:00Z", "a", { reverted: true, fixed: true }), m("2026-01-07T10:00:00Z", "a", { fixed: true })]);
    expect([w?.reverts, w?.fixes, w?.both]).toEqual([1, 2, 1]);
    expect((w?.reverts ?? 0) + (w?.fixes ?? 0) - (w?.both ?? 0)).toBe(w?.merged);
  });

  it("keeps an empty week between two busy ones, and leaves out a PR with no merge time", () => {
    const got = weeks([m("2026-01-20T10:00:00Z"), m("2026-01-06T10:00:00Z"), m(null)]);
    expect(got.map((w) => [w.week, w.merged])).toEqual([["2026-01-05", 1], ["2026-01-12", 0], ["2026-01-19", 1]]);
    expect(weeks([])).toEqual([]);
  });
});
