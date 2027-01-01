import { describe, expect, it } from "vitest";
import { hashTarget, statusFormKey } from "./PackDetail";

describe("pack detail hash navigation", () => {
  it("guards malformed URL hash decoding", () => {
    expect(() => hashTarget("%E0%A4%A")).not.toThrow();
    expect(hashTarget("%E0%A4%A")).toBe("%E0%A4%A");
  });
});

describe("a pack's status form", () => {
  it("is a new form when the pack changes", () => {
    expect(statusFormKey("first-pack")).not.toBe(statusFormKey("second-pack"));
    expect(statusFormKey("first-pack")).toBe("first-pack");
  });
});
