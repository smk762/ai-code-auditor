import { describe, expect, it } from "vitest";
import { atCap } from "./format";

describe("atCap", () => {
  it("does not mark a zero cap reached without spend", () => {
    expect(atCap(0, 0)).toBe(false);
  });

  it("marks a zero cap reached once there is spend", () => {
    expect(atCap(0, 0.01)).toBe(true);
  });
});
