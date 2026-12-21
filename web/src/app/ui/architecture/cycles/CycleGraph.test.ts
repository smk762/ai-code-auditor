import { describe, expect, it } from "vitest";
import { arrow, ring, short } from "./CycleGraph";

describe("a cycle's drawing", () => {
  it("puts the modules evenly round a ring, the first at the top", () => {
    const at = ring(["a", "b", "c", "d"], 100, 100, 50, 40);
    expect(at.get("a")).toEqual({ x: 100, y: 60 });
    expect(at.get("b")?.x).toBeCloseTo(150);
    expect(at.get("c")?.y).toBeCloseTo(140);
    expect(at.get("d")?.x).toBeCloseTo(50);
  });

  it("draws a → b and b → a as two lines, bowed to opposite sides", () => {
    const a = { x: 0, y: 0 }, b = { x: 100, y: 0 };
    const there = arrow(a, b), back = arrow(b, a);
    expect(there.d).not.toBe(back.d);
    expect(there.mid.y).toBeGreaterThan(0);
    expect(back.mid.y).toBeLessThan(0);
    expect(there.angle).toBe(0);
    expect(Math.abs(back.angle)).toBe(180);
  });

  it("names a module by the end of its path, cut from the front when long", () => {
    expect(short("pkg/sub/module.py")).toBe("sub/module.py");
    expect(short("a_very_long_package_name/another_long_module.py")).toMatch(/^….*module\.py$/);
    expect(short("a_very_long_package_name/another_long_module.py").length).toBeLessThanOrEqual(18);
  });
});
