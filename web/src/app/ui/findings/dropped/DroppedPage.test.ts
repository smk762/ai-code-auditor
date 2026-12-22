import { describe, expect, it } from "vitest";
import { share } from "./DroppedPage";

describe("a step's share dropped", () => {
  it("never prints a few of very many as zero", () => {
    expect(share(1, 5000)).toBe("<0.1%");
    expect(share(3, 1000)).toBe("0.3%");
    expect(share(40, 100)).toBe("40%");
    expect(share(0, 5000)).toBe("0%");
  });
});
