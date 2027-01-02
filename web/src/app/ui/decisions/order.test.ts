import { describe, expect, it } from "vitest";
import { beside, following, shown } from "./order";

const rows = ["a", "b", "c"].map((id) => ({ id }));
const off = (...ids: string[]) => new Set(ids);

describe("the order packs are decided in", () => {
  it("opens the pack the address names, even one that no longer waits, else the first not put off", () => {
    expect(shown(rows, "gone", off())).toBe("gone");
    expect(shown(rows, "", off())).toBe("a");
    expect(shown(rows, "", off("a", "b"))).toBe("c");
    expect(shown(rows, "", off("a", "b", "c"))).toBe("");
    expect(shown([], "", off())).toBe("");
  });
  it("moves on past the packs put off, and round to the start", () => {
    expect(following(rows, "a", off())).toBe("b");
    expect(following(rows, "a", off("b"))).toBe("c");
    expect(following(rows, "c", off())).toBe("a");
    expect(following(rows, "gone", off())).toBe("a");
    expect(following(rows, "a", off("b", "c"))).toBe("");
    expect(following([{ id: "a" }], "a", off())).toBe("");
  });
  it("steps along the list, put off or not, and stops at its ends", () => {
    expect([beside(rows, "a", 1), beside(rows, "c", 1), beside(rows, "a", -1), beside(rows, "c", -1)]).toEqual(["b", "", "", "b"]);
    expect([beside(rows, "gone", 1), beside(rows, "gone", -1)]).toEqual(["a", ""]);
  });
});
