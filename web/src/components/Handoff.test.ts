import { describe, expect, it } from "vitest";
import { skippedNote } from "./Handoff";

describe("skippedNote", () => {
  it("says a reason once, whatever its dates", () => {
    const why = (d: string) => `blocked on another repo (${d}): the fix is elsewhere`;
    expect(skippedNote([{ id: "a", why: why("2026-12-24") }, { id: "b", why: why("2026-12-07") }, { id: "c", why: "no such pack" }]))
      .toBe("3 left out (blocked on another repo; no such pack)");
    expect(skippedNote([])).toBe("");
  });
});
