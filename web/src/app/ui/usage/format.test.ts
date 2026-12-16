import { expect, test } from "vitest";
import { asRange, day, hourSpan, laneToken, left, modelToken, share } from "./format";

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

test("a calendar day stays that day in any time zone", () => {
  expect(day("2026-11-01")).toMatch(/\b1\b/);
  expect(hourSpan(3)).toBe("03:00–03:59");
});

test("each provider's models have a colour of their own, and an unknown name is grey", () => {
  const used = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "xai/grok-4.7", "gemini/gemini-4-neon"].map(modelToken);
  expect(new Set(used).size).toBe(used.length);
  expect(modelToken("manual")).toBe("--neutral");
  expect(laneToken("made-up")).toBe("--neutral");
});
