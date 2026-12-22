import { describe, expect, it } from "vitest";
import { arrow, CLEAR, layout, MOST, nearest, oval, ring, rise, route, short } from "./CycleGraph";

describe("a cycle's drawing", () => {
  it("puts the modules evenly round a ring, the first at the top", () => {
    const at = ring(["a", "b", "c", "d"], 100, 100, 50, 40);
    expect(at.get("a")).toEqual({ x: 100, y: 60 });
    expect(at.get("b")?.x).toBeCloseTo(150);
    expect(at.get("c")?.y).toBeCloseTo(140);
    expect(at.get("d")?.x).toBeCloseTo(50);
  });

  it("puts many modules round an oval with a line of height between neighbours, however many there are", () => {
    for (const n of [5, 8, 30, 120]) {
      const names = Array.from({ length: n }, (_, i) => `m${i}`);
      const at = oval(names, 190, 500, 56, rise(n));
      const ys = names.map((m) => at.get(m)?.y ?? NaN);
      const down = ys.slice(0, Math.floor(n / 2) + 1), up = ys.slice(Math.ceil(n / 2));
      for (let i = 1; i < down.length; i++) expect((down[i] ?? 0) - (down[i - 1] ?? 0), `${n} modules, right side`).toBeGreaterThanOrEqual(28 - 1e-9);
      for (let i = 1; i < up.length; i++) expect((up[i - 1] ?? 0) - (up[i] ?? 0), `${n} modules, left side`).toBeGreaterThanOrEqual(28 - 1e-9);
      expect(at.get("m0")).toEqual({ x: 190, y: 500 - rise(n) });
      for (const m of names) expect(Math.abs((at.get(m)?.x ?? 0) - 190)).toBeLessThanOrEqual(56);
    }
    expect(rise(2)).toBe(0);
    expect(rise(8)).toBe(144);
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

  it("still runs from the one dot to the other when they sit close", () => {
    for (const gap of [12, 20, 28]) {
      const [, ax, ay, bx, by] = /^M([-\d.]+),([-\d.]+)Q.* ([-\d.]+),([-\d.]+)$/.exec(arrow({ x: 0, y: 0 }, { x: 0, y: gap }).d)?.map(Number) ?? [];
      expect(ax).toBe(0);
      expect(bx).toBe(0);
      expect(ay, `${gap} apart`).toBeGreaterThan(0);
      expect(by, `${gap} apart`).toBeGreaterThan((ay ?? 0) + 3);
      expect(by, `${gap} apart`).toBeLessThan(gap);
    }
  });

  it("keeps every arrow clear of the dots that are not its ends, and a cut's bar off every dot", () => {
    expect(MOST).toBeGreaterThanOrEqual(24);
    for (let n = 2; n <= MOST + 4; n++) {
      const names = Array.from({ length: n }, (_, i) => `m${i}`);
      const { at, cx, cy } = layout(names);
      const dots = [...at.values()];
      let close = 0;
      for (const from of names) for (const to of names) {
        if (from === to) continue;
        const line = route(at, from, to, { x: cx, y: cy }, n === 2 ? 30 : 16);
        if (!line) throw new Error("no line");
        const others = names.filter((m) => m !== from && m !== to).map((m) => at.get(m) ?? { x: 0, y: 0 });
        if (nearest(line, others) < CLEAR) close++;
        // the bar is 6 either side of the line's middle, across it: both of its ends stay outside every dot, the line's own two as well
        const turn = ((line.angle + 90) * Math.PI) / 180;
        for (const side of [-6, -3, 0, 3, 6]) {
          const p = { x: line.mid.x + side * Math.cos(turn), y: line.mid.y + side * Math.sin(turn) };
          for (const dot of dots) expect(Math.hypot(dot.x - p.x, dot.y - p.y), `${n} modules, ${from} → ${to}: the bar`).toBeGreaterThan(7 + 1);
        }
        // the head points at the module the arrow goes to
        const end = at.get(to) ?? { x: 0, y: 0 };
        expect(Math.hypot(end.x - line.b.x, end.y - line.b.y), `${n} modules, ${from} → ${to}: the head`).toBeLessThan(Math.hypot(end.x - line.a.x, end.y - line.a.y));
        // and a → b is not the line b → a
        const back = route(at, to, from, { x: cx, y: cy }, n === 2 ? 30 : 16);
        expect(Math.hypot((back?.mid.x ?? 0) - line.mid.x, (back?.mid.y ?? 0) - line.mid.y), `${n} modules, ${from} ⇄ ${to}`).toBeGreaterThan(3);
      }
      expect(close, `${n} modules: arrows within ${CLEAR}px of another module's dot`).toBe(0);
    }
  }, 15000);

  it("names a module by the end of its path, cut from the front when long", () => {
    expect(short("pkg/sub/module.py")).toBe("sub/module.py");
    expect(short("a_very_long_package_name/another_long_module.py")).toMatch(/^….*module\.py$/);
    expect(short("a_very_long_package_name/another_long_module.py").length).toBeLessThanOrEqual(18);
  });
});
