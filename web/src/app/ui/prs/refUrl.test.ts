import { describe, expect, it } from "vitest";
import { prsUrlFromParams } from "@/lib/links";

describe("prsRefUrl", () => {
  it("keeps repeated filters while replacing the open PR", () => {
    const params = new URLSearchParams("kind=a&kind=b&state=blocked");
    expect(prsUrlFromParams(params, "forge#12")).toBe("/ui/prs?kind=a&kind=b&state=blocked&open=forge%2312");
  });
});
