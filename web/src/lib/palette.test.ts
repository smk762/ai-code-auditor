import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { PACK_PARTS } from "@/app/ui/findings/parts";
import { HIGH_PARTS, WORK_PARTS } from "@/app/ui/repos/marks";
import { byPackState, DIVERGING, diverging, neutral, outline, PACK_STATES, packState, packStatus, SEQUENTIAL, sequential, series, severity, status, token } from "./palette";

const CSS = readFileSync(join(__dirname, "..", "app", "globals.css"), "utf8");
/** The three places a colour token is given a value: light, dark by the system, dark by the switch. */
const blocks = [/^:root \{([\s\S]*?)^\}/m, /^ {2}:root:not\(\[data-theme="light"\]\) \{([\s\S]*?)^ {2}\}/m, /^:root\[data-theme="dark"\] \{([\s\S]*?)^\}/m]
  .map((re) => re.exec(CSS)?.[1] ?? "");
const valueOf = (block: string, name: string) => [...block.matchAll(/(--[\w-]+):\s*(#[0-9a-f]{6})/g)].find((m) => m[1] === name)?.[2];

/** WCAG relative luminance and OKLab lightness of a hex colour. */
const linear = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
const lum = (hex: string) => { const [r = 0, g = 0, b = 0] = linear(hex); return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
const contrast = (a: string, b: string) => { const [hi = 0, lo = 0] = [lum(a), lum(b)].sort((x, y) => y - x); return (hi + 0.05) / (lo + 0.05); };

/** How far apart two colours look, as OKLab distance × 100, to a reader with each kind of colour vision (the severest
 *  form of each deficiency, Machado, Oliveira and Fernandes 2009). Under 8 is hard to tell apart. */
const VISION = {
  normal: [1, 0, 0, 0, 1, 0, 0, 0, 1],
  protan: [0.152286, 1.052583, -0.204868, 0.114503, 0.786281, 0.099216, -0.003882, -0.048116, 1.051998],
  deutan: [0.367322, 0.860646, -0.227968, 0.280085, 0.672501, 0.047413, -0.01182, 0.04294, 0.968881],
  tritan: [1.255528, -0.076749, -0.178779, -0.078411, 0.930809, 0.147602, 0.004733, 0.691367, 0.3039],
};
const times = (m: number[], v: number[]) => [0, 3, 6].map((row) => v.reduce((sum, x, i) => sum + (m[row + i] ?? 0) * x, 0));
const oklab = (rgb: number[]) => times([0.2104542553, 0.793617785, -0.0040720468, 1.9779984951, -2.428592205, 0.4505937099, 0.0259040371, 0.7827717662, -0.808675766],
  times([0.4122214708, 0.5363325363, 0.0514459929, 0.2119034982, 0.6806995451, 0.1073969566, 0.0883024619, 0.2817188376, 0.6299787005], rgb).map(Math.cbrt));
const apart = (a: string, b: string) => Math.min(...Object.values(VISION).map((m) => {
  const [p = [], q = []] = [a, b].map((hex) => oklab(times(m, linear(hex)).map((c) => Math.min(1, Math.max(0, c)))));
  return 100 * Math.hypot(...p.map((c, i) => c - (q[i] ?? 0)));
}));
const hue = (hex: string) => { const [, a = 0, b = 0] = oklab(linear(hex)); return (Math.atan2(b, a) * 180) / Math.PI; };

describe("the palette", () => {
  it("names only tokens that have a value in all three themes", () => {
    const named = [...Array.from({ length: 9 }, (_, i) => series(i)), ...["critical", "high", "medium", "low", "info", "odd"].map(severity),
      ...(["ok", "warn", "critical"] as const).map(status), ...SEQUENTIAL, ...[-1, -0.5, -0.1, 0, 0.1, 0.5, 1].map(diverging), ...Object.values(DIVERGING), outline()];
    expect(blocks.every(Boolean)).toBe(true);
    for (const name of new Set(named)) for (const [i, block] of blocks.entries()) expect(valueOf(block, name), `${name} in block ${i}`).toBeTruthy();
  });

  it("gives the dark switch the same colours as the dark system setting", () => {
    const tokens = (block: string) => [...block.matchAll(/(--[\w-]+):\s*(#[0-9a-f]{6})/g)].map((m) => `${m[1]}=${m[2]}`).sort();
    expect(tokens(blocks[2] ?? "")).toEqual(tokens(blocks[1] ?? ""));
  });

  it("never cycles: a ninth series is grey", () => {
    expect(series(0)).toBe("--series-1");
    expect(series(7)).toBe("--series-8");
    for (const i of [8, 20, -1, 1.5]) expect(series(i)).toBe("--neutral");
  });

  it("reads a severity in any case, and an unknown one as info", () => {
    expect(severity("HIGH")).toBe("--sev-high");
    expect(severity(null)).toBe("--sev-info");
    expect(severity("toString")).toBe("--sev-info");
    // Names an object literal inherits from Object.prototype, and that survive lowercasing.
    expect(["constructor", "__proto__", "hasOwnProperty", "valueOf"].map(severity)).toEqual(Array(4).fill("--sev-info"));
  });

  it("steps the sequential ramp from faint to strong and gives nothing no colour", () => {
    expect([0, -1, NaN].map(sequential)).toEqual([undefined, undefined, undefined]);
    expect([0.01, 1 / 7, 0.5, 1, 4].map(sequential)).toEqual(["--seq-1", "--seq-1", "--seq-4", "--seq-7", "--seq-7"]);
  });

  it("steps the diverging ramp out from grey, the same number of steps each side", () => {
    expect([-1, -0.5, -0.1, 0, 0.1, 0.5, 1, 9].map(diverging)).toEqual(["--div-1", "--div-2", "--div-3", "--div-4", "--div-5", "--div-6", "--div-7", "--div-7"]);
  });

  it("gives any positive share, however tiny, a step that exists: never --seq-0 or the diverging grey", () => {
    for (const share of [1e-12, Number.MIN_VALUE]) {
      expect(sequential(share)).toBe("--seq-1");
      expect(diverging(share)).toBe("--div-5");
      expect(diverging(-share)).toBe("--div-3");
    }
  });

  it("answers a token's name where there is no page to read it from", () => {
    expect(token("--series-1")).toBe("--series-1");
  });
});

describe("the diverging ramp", () => {
  const ramp = (block: string) => [1, 2, 3, 4, 5, 6, 7].map((i) => valueOf(block, `--div-${i}`) ?? "");
  for (const [i, mode] of ["light", "dark"].entries()) {
    const block = blocks[i] ?? "";
    const surface = valueOf(block, "--surface-1") ?? "";
    it(`${mode}: each arm gets steadily further from the surface, so more always reads as more`, () => {
      const far = ramp(block).map((c) => contrast(c, surface));
      const [n3 = 0, n2 = 0, n1 = 0, mid = 0, p1 = 0, p2 = 0, p3 = 0] = far;
      expect(n3).toBeGreaterThan(n2); expect(n2).toBeGreaterThan(n1); expect(n1).toBeGreaterThan(mid);
      expect(p3).toBeGreaterThan(p2); expect(p2).toBeGreaterThan(p1); expect(p1).toBeGreaterThan(mid);
    });
    it(`${mode}: every coloured step can be told from the surface (2:1), and the two poles a bar takes clear 3:1`, () => {
      const colours = ramp(block);
      for (const [n, c] of colours.entries()) if (n !== 3) expect(contrast(c, surface), c).toBeGreaterThanOrEqual(2);
      for (const pole of [DIVERGING.negative, DIVERGING.positive]) expect(contrast(valueOf(block, pole) ?? "", surface), pole).toBeGreaterThanOrEqual(3);
    });
    it(`${mode}: the two sides differ in lightness-independent hue, blue against orange, which red-green colour blindness keeps apart`, () => {
      // blue has more blue than red, orange more red than blue: the one axis protan and deutan readers keep
      const rgb = (hex: string) => [1, 3, 5].map((k) => parseInt(hex.slice(k, k + 2), 16));
      const colours = ramp(block);
      for (const c of colours.slice(0, 3)) { const [r = 0, , b = 0] = rgb(c); expect(b - r, c).toBeGreaterThan(60); }
      for (const c of colours.slice(4)) { const [r = 0, , b = 0] = rgb(c); expect(r - b, c).toBeGreaterThan(60); }
      const [r = 0, g = 0, b = 0] = rgb(colours[3] ?? ""); expect(Math.max(r, g, b) - Math.min(r, g, b)).toBeLessThan(12); // the middle has no hue
    });
  }
});

describe("a pack's state", () => {
  it("has one colour on every page, by its own name or a stored status's, and grey for one it doesn't know", () => {
    expect(PACK_STATES.map(packStatus)).toEqual(["--series-1", "--series-5", "--series-4", "--series-3", "--series-2", "--series-7", "--neutral"]);
    expect(["open", "claimed", "in_progress"].map(packState)).toEqual(["todo", "in_flight", "in_flight"]);
    expect(packStatus("claimed")).toBe(packStatus("in_flight"));
    expect([packStatus("constructor"), packStatus(null), packStatus("all")]).toEqual(["--neutral", "--neutral", "--neutral"]);
    expect(packState("toString")).toBeUndefined();
  });
  it("is told from every other state by colour in each theme, and keeps amber and orange apart in the drawing order", () => {
    for (const block of blocks) expect(new Set(PACK_STATES.map((s) => valueOf(block, packStatus(s)))).size).toBe(PACK_STATES.length);
    expect(Math.abs(PACK_STATES.indexOf("unverified") - PACK_STATES.indexOf("wontfix"))).toBeGreaterThan(1);
  });
  it("shares no colour with a severity drawn in the same row of the Repos list, in any theme", () => {
    for (const block of blocks) {
      const work = WORK_PARTS.map((p) => valueOf(block, p.color)), findings = HIGH_PARTS.map((p) => valueOf(block, p.color));
      expect(work.filter((c) => findings.includes(c))).toEqual([]);
      expect(new Set([...work, ...findings]).size).toBe(work.length + findings.length);
    }
  });
});

describe("the risk tiers", () => {
  const TIERS = ["--tier-low", "--tier-medium", "--tier-high"];
  for (const [i, mode] of ["light", "dark by the system", "dark by the switch"].entries()) {
    const block = blocks[i] ?? "", surface = valueOf(block, "--surface-1") ?? "";
    const tiers = TIERS.map((t) => valueOf(block, t) ?? "");
    const [low = "", medium = "", high = ""] = tiers;
    it(`${mode}: are one hue that gets stronger with the risk, and the faintest clears 3:1 on a card`, () => {
      expect(Math.max(...tiers.map(hue)) - Math.min(...tiers.map(hue))).toBeLessThan(5);
      const [l = 0, m = 0, h = 0] = tiers.map((c) => contrast(c, surface));
      expect(l).toBeGreaterThanOrEqual(3); expect(m).toBeGreaterThan(l); expect(h).toBeGreaterThan(m);
    });
    it(`${mode}: are told from each other with and without colour vision`, () => {
      for (const [a, b] of [[low, medium], [medium, high], [low, high]] as const) expect(apart(a, b), `${a} ${b}`).toBeGreaterThanOrEqual(15);
    });
    it(`${mode}: are told from every colour a pack's end or a harm takes on the same pages`, () => {
      const others = [...["resolved", "unverified", "todo", "wontfix"].map(packStatus), neutral(), status("critical")];
      for (const t of tiers) for (const o of others) expect(apart(t, valueOf(block, o) ?? ""), `${t} ${o}`).toBeGreaterThanOrEqual(8);
    });
  }
  it("are what the Flow and Earned sheets draw a tier in, and nothing else is", () => {
    const sheets = ["flow.css", "earned/earned.css"].map((f) => readFileSync(join(__dirname, "../app/ui/trust/flow", f), "utf8"));
    const drawn = sheets.flatMap((text) => [...text.matchAll(/\.tier-(HIGH|MEDIUM|LOW) \{ [\w-]+: var\((--[\w-]+)\)/g)]);
    expect(drawn.length).toBe(15);
    for (const [, tier = "", token] of drawn) expect(token).toBe(`--tier-${tier.toLowerCase()}`);
  });
});

describe("the findings pages' pack bar", () => {
  it("takes the palette's states, order and colours, with claimed and in progress as one part", () => {
    expect(PACK_PARTS.map((p) => [p.label, p.color])).toEqual([["open", packStatus("todo")], ["in flight", packStatus("in_flight")], ["unverified", packStatus("unverified")],
      ["resolved", packStatus("resolved")], ["wontfix", packStatus("wontfix")], ["obsolete", packStatus("obsolete")], ["no pack", outline()]]);
    expect(byPackState({ open: 3, claimed: 2, in_progress: 4, none: 9, odd: 1 })).toEqual({ todo: 3, in_flight: 6 });
  });
  it("draws no pack as an outline, the only part that is, in a line that clears 3:1", () => {
    expect(PACK_PARTS.filter((p) => p.outline).map((p) => p.key)).toEqual(["none"]);
    for (const block of blocks) expect(contrast(valueOf(block, outline()) ?? "", valueOf(block, "--surface-1") ?? "")).toBeGreaterThanOrEqual(3);
  });
});
