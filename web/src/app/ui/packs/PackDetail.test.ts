import { describe, expect, it } from "vitest";
import { PackDetail } from "./PackDetail";

describe("a pack's status form", () => {
  it("is a new form when the pack changes", () => {
    // The key is jsx's third argument. Without it a new pack reuses the previous form's note and status.
    expect(Function.prototype.toString.call(PackDetail)).toMatch(/StatusForm,\s*\{[\s\S]*?\},\s*pack\.id/);
  });
});
