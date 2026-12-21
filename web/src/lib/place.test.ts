import { describe, expect, it } from "vitest";
import { place } from "./place";

const view = { width: 390, height: 800 };
const tip = { width: 300, height: 80 };
const at = (left: number, top: number) => ({ left, top, right: left + 16, bottom: top + 16 });

describe("place", () => {
  it("centres the tip under its anchor", () => {
    expect(place(at(180, 100), tip, view)).toEqual({ left: 38, top: 122 });
  });
  it("keeps it on a phone's screen at either edge", () => {
    expect(place(at(2, 100), tip, view).left).toBe(8);
    expect(place(at(370, 100), tip, view).left).toBe(390 - 300 - 8);
  });
  it("goes above when there is no room below, and stays below when there is none above either", () => {
    expect(place(at(180, 760), tip, view).top).toBe(760 - 6 - 80);
    expect(place(at(180, 40), { width: 300, height: 790 }, view).top).toBe(62);
  });
  it("starts a tip wider than the screen at the left edge", () => {
    expect(place(at(180, 100), { width: 500, height: 80 }, view).left).toBe(8);
  });
});
