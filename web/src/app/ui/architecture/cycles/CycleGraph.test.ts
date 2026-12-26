import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { arrow, CLEAR, CycleGraph, layout, MOST, nearest, oval, ring, rise, route, short } from "./CycleGraph";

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
    // Every size, every ordered pair, every dot: near a million comparisons. They run as plain arithmetic and only
    // what breaks a rule is kept, then asserted once. An `expect` for each took the test past its time limit in CI.
    // Each rule is written as "not (what must hold)", so a distance that is not a number breaks it too.
    const broken: string[] = [];
    let count = 0, lines = 0;
    const fail = (what: string) => { if (count++ < 10) broken.push(what); };
    for (let n = 2; n <= MOST + 4; n++) {
      const names = Array.from({ length: n }, (_, i) => `m${i}`);
      const { at, cx, cy } = layout(names);
      const dots = [...at.values()];
      // each arrow is routed once and read twice: as itself, and as the arrow back of the pair the other way
      const routed = new Map<string, ReturnType<typeof route>>();
      for (const from of names) for (const to of names) if (from !== to) routed.set(`${from} ${to}`, route(at, from, to, { x: cx, y: cy }, n === 2 ? 30 : 16));
      for (const from of names) for (const to of names) {
        if (from === to) continue;
        const pair = `${n} modules, ${from} → ${to}`;
        const line = routed.get(`${from} ${to}`);
        if (!line) { fail(`${pair}: no line`); continue; }
        lines++;
        const others = names.filter((m) => m !== from && m !== to).map((m) => at.get(m) ?? { x: 0, y: 0 });
        const least = nearest(line, others);
        if (!(least >= CLEAR)) fail(`${pair}: the arrow comes ${least.toFixed(2)}px from another module's dot, nearer than ${CLEAR}px`);
        // the bar is 6 either side of the line's middle, across it: both of its ends stay outside every dot, the line's own two as well
        const turn = ((line.angle + 90) * Math.PI) / 180;
        let bar = Infinity;
        for (const side of [-6, -3, 0, 3, 6]) {
          const p = { x: line.mid.x + side * Math.cos(turn), y: line.mid.y + side * Math.sin(turn) };
          for (const dot of dots) {
            const d = Math.hypot(dot.x - p.x, dot.y - p.y);
            if (!(d > 7 + 1)) bar = Math.min(bar, Number.isNaN(d) ? -1 : d);
          }
        }
        if (bar !== Infinity) fail(`${pair}: the bar comes ${bar.toFixed(2)}px from a dot, not more than ${7 + 1}px`);
        // the head points at the module the arrow goes to
        const end = at.get(to) ?? { x: 0, y: 0 };
        if (!(Math.hypot(end.x - line.b.x, end.y - line.b.y) < Math.hypot(end.x - line.a.x, end.y - line.a.y))) fail(`${pair}: the head is at the wrong end`);
        // and a → b is not the line b → a
        const back = routed.get(`${to} ${from}`);
        const apart = Math.hypot((back?.mid.x ?? 0) - line.mid.x, (back?.mid.y ?? 0) - line.mid.y);
        if (!(apart > 3)) fail(`${pair}: its middle is ${apart.toFixed(2)}px from the middle of the arrow back, not more than 3px`);
      }
    }
    // the sweep ran in full: n × (n − 1) arrows for each size from 2 to MOST + 4
    let all = 0;
    for (let n = 2; n <= MOST + 4; n++) all += n * (n - 1);
    expect(lines).toBe(all);
    expect(broken, `${count} broken in all, the first: ${broken[0]}`).toEqual([]);
  }, 30_000); // about a second here, nearly all of it `route` finding its arcs; a CI runner has taken twice as long as this machine, and the default limit is 5 s

  it("names a module by the end of its path, cut from the front when long", () => {
    expect(short("pkg/sub/module.py")).toBe("sub/module.py");
    expect(short("a_very_long_package_name/another_long_module.py")).toMatch(/^….*module\.py$/);
    expect(short("a_very_long_package_name/another_long_module.py").length).toBeLessThanOrEqual(18);
  });
});

describe("the arrowheads of two drawings on one page", () => {
  it("gives each drawing its own marker ids, so one drawing's url(#…) can't resolve to another's", () => {
    const cycle = { members: ["a", "b", "c"], edges: [{ from: "a", to: "b", names: [], lazy: false, implicit: false }], cuts: [] };
    const html = renderToStaticMarkup(
      createElement("div", null, createElement(CycleGraph, cycle), createElement(CycleGraph, cycle)),
    );
    const defined = [...html.matchAll(/<marker [^>]*id="([^"]+)"/g)].map((m) => m[1] ?? "");
    const used = [...html.matchAll(/markerEnd="url\(#([^)]+)\)"|marker-end="url\(#([^)]+)\)"/g)].map((m) => m[1] ?? m[2] ?? "");
    expect(defined.length).toBe(4);
    expect(new Set(defined).size).toBe(defined.length);
    for (const id of used) expect(defined.filter((d) => d === id)).toHaveLength(1);
  });
});
