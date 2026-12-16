import { describe, expect, it } from "vitest";
import { movedTo } from "./moved";

describe("an old address of the architecture page", () => {
  it("leads to the part it named", () => {
    expect(movedTo("#extraction", "?view=approved")).toBe("/ui/architecture/extraction?view=approved");
    expect(movedTo("", "?view=dismissed")).toBe("/ui/architecture/extraction?view=dismissed");
    expect(movedTo("#cycles", "?view=approved")).toBe("/ui/architecture/cycles");
    expect(movedTo("#proposals", "")).toBe("/ui/architecture/patterns");
  });
  it("stays when it is still this page", () => {
    for (const [hash, search] of [["", ""], ["#violations", "?rule=ui_in_worker"], ["#main", ""], ["#toString", ""]] as const) expect(movedTo(hash, search)).toBeNull();
  });
});
