import { describe, expect, it } from "vitest";
import { isKind } from "./TriagePage";

describe("isKind", () => {
  it("accepts the real kinds", () => {
    for (const k of ["urgent", "file", "person"]) expect(isKind(k)).toBe(true);
  });
  it("rejects inherited Object prototype keys", () => {
    for (const k of ["constructor", "toString", "__proto__", "hasOwnProperty", ""]) expect(isKind(k)).toBe(false);
  });
});
