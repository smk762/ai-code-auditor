import { describe, expect, it } from "vitest";
import { isKind, isSort } from "./TriagePage";

describe("isKind", () => {
  it("accepts the real kinds", () => {
    for (const k of ["urgent", "file", "person"]) expect(isKind(k)).toBe(true);
  });
  it("rejects inherited Object prototype keys", () => {
    for (const k of ["constructor", "toString", "__proto__", "hasOwnProperty", ""]) expect(isKind(k)).toBe(false);
  });
});

describe("isSort", () => {
  it("accepts the route's orders and nothing an object inherits", () => {
    for (const s of ["", "expires", "oldest"]) expect(isSort(s)).toBe(true);
    for (const s of ["newest", "toString", "__proto__"]) expect(isSort(s)).toBe(false);
  });
});
