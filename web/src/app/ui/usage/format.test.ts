import { expect, test } from "vitest";
import { asRange, builtAt, day, hourSpan, laneToken, left, modelToken, ofCap, share, winPct } from "./format";

test("what is left below zero reads as over, with the amount rounded like any other", () => {
  expect(left(5.731)).toBe("$5.73");
  expect(left(-1.069)).toBe("$1.07 over");
  expect(left(-0.366, "overdrawn")).toBe("$0.37 overdrawn");
  expect(left(null)).toBe("—");
});

test("a share of nothing is 0%, and an unknown range is the budget month", () => {
  expect(share(1, 3)).toBe("33%");
  expect(share(0, 0)).toBe("0%");
  expect(asRange("7d")).toBe("7d");
  expect(asRange("1y")).toBe("month");
});

test("an inherited Object key is not a range, so it reads as the budget month", () => {
  for (const v of ["constructor", "toString", "__proto__", "hasOwnProperty"]) {
    expect(asRange(v)).toBe("month");
  }
});

test("a calendar day stays that day in any time zone", () => {
  expect(day("2026-11-01")).toMatch(/\b1\b/);
  expect(hourSpan(3)).toBe("03:00–03:59");
});

test("a day in another year says which, and a server time says it is the server's", () => {
  const now = new Date(2026, 10, 20);
  expect(day("2026-12-01", false, now)).not.toContain("2026");
  expect(day("2029-03-05", false, now)).toContain("2029");
  expect(builtAt("2026-11-20T14:05:00")).toBe("14:05 server time");
});

test("100% of a cap means it is reached", () => {
  expect(ofCap(199.6, 200)).toBe("99%");
  expect(ofCap(250, 200)).toBe("125%");
  expect(ofCap(0, 0)).toBe("100%");
});

test("each provider's models have a colour of their own, and an unknown name is grey", () => {
  const used = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "xai/grok-4.7", "gemini/gemini-4-neon"].map(modelToken);
  expect(new Set(used).size).toBe(used.length);
  expect(modelToken("manual")).toBe("--neutral");
  expect(laneToken("made-up")).toBe("--neutral");
});

test("a plan window's share is never rounded to none or to all of it", () => {
  expect([0, 0.04, 54.84, 99.97, 100, 158.73].map(winPct)).toEqual(["0%", "<0.1%", "54.8%", ">99.9%", "100%", "158.7%"]);
});
