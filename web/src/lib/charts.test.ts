import { describe, expect, it } from "vitest";
import { aligned, cut, divergingBars, dotInterval, ranked, rankedBars, stackedBars, timeSeries, topped } from "./charts";
import { int, money } from "./format";
import { neutral } from "./palette";

// With no page to read colours from, a token's name stands for its colour (lib/palette.ts).
type Any = Record<string, any>; // eslint-disable-line @typescript-eslint/no-explicit-any
const made = (s: { make: () => unknown }) => s.make() as Any;
const LABELS = ["Mon", "Tue", "Wed"];
const TWO = [{ label: "Found", values: [3, 5, 4] }, { label: "Fixed", values: [1, 2, null] }];

describe("every preset", () => {
  const all = [
    timeSeries({ labels: LABELS, series: TWO }), stackedBars({ labels: LABELS, series: TWO }), stackedBars({ labels: LABELS, series: TWO, horizontal: true }),
    rankedBars({ rows: [{ label: "a", value: 1 }] }), divergingBars({ labels: LABELS, positive: { label: "New", values: [1, 2, 3] }, negative: { label: "Gone", values: [3, 2, 1] } }),
    dotInterval({ rows: [{ label: "a", rate: 0.5, lower: 0.4, upper: 0.6, n: 10 }] }),
  ];
  it("starts its value axis at zero and has one value axis", () => {
    for (const s of all) {
      const { scales, indexAxis } = made(s).options;
      expect(Object.keys(scales).sort()).toEqual(["x", "y"]);
      expect(scales[indexAxis === "y" ? "x" : "y"].beginAtZero).toBe(true);
    }
  });
  it("has a key that follows its data and nothing else, so the same numbers are not drawn twice", () => {
    expect(timeSeries({ labels: LABELS, series: TWO, format: money }).key).toBe(timeSeries({ labels: [...LABELS], series: TWO.map((s) => ({ ...s })) }).key);
    expect(timeSeries({ labels: LABELS, series: TWO }).key).not.toBe(timeSeries({ labels: LABELS, series: [TWO[0]!] }).key);
    expect(new Set(all.map((s) => s.key)).size).toBe(all.length);
  });
  it("puts every text in a text colour, never a series colour", () => {
    for (const s of all) expect(JSON.stringify(made(s).options)).not.toMatch(/"color":"--series/);
  });
});

describe("timeSeries", () => {
  it("gives series the palette's order, or their own colour", () => {
    const c = made(timeSeries({ labels: LABELS, series: [TWO[0]!, { ...TWO[1]!, colour: "--sev-high" }] }));
    expect(c.type).toBe("line");
    expect(c.data.datasets.map((d: Any) => d.borderColor)).toEqual(["--series-1", "--sev-high"]);
    expect(c.data.datasets[1].data).toEqual([1, 2, null]); // nothing stays nothing
  });
  it("shows a legend only for two or more series, and names up to four lines at their ends", () => {
    const one = made(timeSeries({ labels: LABELS, series: [TWO[0]!] }));
    expect(one.options.plugins.legend.display).toBe(false);
    expect(one.plugins).toEqual([]);
    const two = made(timeSeries({ labels: LABELS, series: TWO }));
    expect(two.options.plugins.legend.display).toBe(true);
    expect(two.plugins.map((p: Any) => p.id)).toEqual(["endLabels"]);
    const five = made(timeSeries({ labels: LABELS, series: [1, 2, 3, 4, 5].map((n) => ({ label: `s${n}`, values: [n] })) }));
    expect(five.plugins).toEqual([]);
  });
  it("starts at zero unless told the changes matter more than the size", () => {
    expect(made(timeSeries({ labels: LABELS, series: TWO, zero: false })).options.scales.y.beginAtZero).toBe(false);
  });
  it("says a value with the page's format, and nothing as a dash", () => {
    const label = made(timeSeries({ labels: LABELS, series: TWO, format: money })).options.plugins.tooltip.callbacks.label;
    expect(label({ dataset: { label: "Found" }, parsed: { y: 3 } })).toBe(" Found: $3.00");
    expect(label({ dataset: { label: "Fixed" }, parsed: { y: null } })).toBe(" Fixed: —");
  });
});

describe("stackedBars", () => {
  it("folds series past eight into one grey Other", () => {
    const many = Array.from({ length: 10 }, (_, i) => ({ label: `s${i}`, values: [i, null, 1] }));
    const c = made(stackedBars({ labels: LABELS, series: many }));
    expect(c.data.datasets).toHaveLength(9);
    const other = c.data.datasets[8];
    expect(other.label).toBe("Other (2)");
    expect(other.data).toEqual([17, null, 2]);
    expect(other.backgroundColor).toBe(neutral());
  });
  it("stacks both axes, and its tooltip adds a bar's parts up", () => {
    const c = made(stackedBars({ labels: LABELS, series: TWO, format: money, tick: (n) => `$${n}` }));
    expect([c.options.scales.x.stacked, c.options.scales.y.stacked]).toEqual([true, true]);
    expect(c.options.scales.y.ticks.callback(20)).toBe("$20");
    const { footer, label } = c.options.plugins.tooltip.callbacks;
    expect(label({ dataset: { label: "Found" }, parsed: { y: 3 } })).toBe(" Found: $3.00");
    expect(footer([{ parsed: { y: 3 } }, { parsed: { y: 1.5 } }])).toBe("Total $4.50");
  });
  it("lies down with a row per label and a height that fits them", () => {
    const s = stackedBars({ labels: LABELS, series: TWO, horizontal: true });
    const c = made(s);
    expect(c.options.indexAxis).toBe("y");
    expect(c.options.scales.x.stacked).toBe(true);
    expect(s.height).toBeGreaterThan(LABELS.length * 24);
    expect(stackedBars({ labels: LABELS, series: TWO }).height).toBeUndefined();
  });
});

describe("rankedBars", () => {
  const rows = [{ label: "b", value: 2 }, { label: "a", value: 9 }, { label: "c", value: 5 }, { label: "d", value: 1 }];
  it("draws the largest first, whatever order it was given", () => {
    const c = made(rankedBars({ rows }));
    expect(c.data.labels).toEqual(["a", "c", "b", "d"]);
    expect(c.data.datasets[0].data).toEqual([9, 5, 2, 1]);
    expect(c.options.indexAxis).toBe("y");
    expect(c.options.plugins.legend.display).toBe(false);
  });
  it("adds the tail up as one grey row, last, and never changes what it was given", () => {
    expect(ranked(rows, 2)).toEqual([{ label: "a", value: 9 }, { label: "c", value: 5 }, { label: "Other (2)", value: 3, colour: "--neutral" }]);
    expect(ranked(rows, 4)).toHaveLength(4);
    expect(rows[0]).toEqual({ label: "b", value: 2 });
  });
  it("keeps the order it is told to keep, and cuts a long name short", () => {
    expect(made(rankedBars({ rows, keepOrder: true })).data.labels).toEqual(["b", "a", "c", "d"]);
    expect(cut("pack_loop · pack:lantern", 16)).toBe("pack_loop · pac…");
    expect(cut("forge", 16)).toBe("forge");
  });
  it("is one colour unless a row has its own", () => {
    const c = made(rankedBars({ rows: [{ label: "a", value: 2 }, { label: "b", value: 1, colour: "--series-5" }] }));
    expect(c.data.datasets[0].backgroundColor).toEqual(["--series-1", "--series-5"]);
  });
  it("cuts a row's name to the room its axis has, so a phone never clips the start of it", () => {
    // every character 7px wide; the axis keeps 16px of its width for the tick mark and the padding
    const width = (s: string) => s.length * 7;
    const axis = (maxWidth: number | undefined, name: string) => ({
      maxWidth, getLabelForValue: () => name,
      chart: { options: {}, ctx: { font: "", save() {}, restore() {}, measureText: (s: string) => ({ width: width(s) }) } },
    });
    const name = "pack_loop · pack:lantern";
    for (const preset of [rankedBars({ rows }), stackedBars({ labels: LABELS, series: TWO, horizontal: true }), dotInterval({ rows: [] }),
      divergingBars({ labels: LABELS, positive: { label: "New", values: [1] }, negative: { label: "Gone", values: [1] }, horizontal: true })]) {
      const { callback } = made(preset).options.scales.y.ticks;
      const narrow = callback.call(axis(138, name), 0) as string; // half of a phone's chart
      expect(width(narrow)).toBeLessThanOrEqual(138 - 16);
      expect(narrow).toMatch(/^pack_loop · .*…$/);
      expect(callback.call(axis(400, name), 0)).toBe(name);
      expect(callback.call(axis(undefined, name), 0)).toBe(name); // not laid out yet
      expect(callback.call(axis(900, "x".repeat(60)), 0)).toBe(`${"x".repeat(39)}…`); // never longer than 40
    }
  });
});

describe("divergingBars", () => {
  const c = made(divergingBars({ labels: LABELS, positive: { label: "New", values: [4, 2, 0] }, negative: { label: "Gone", values: [1, 5, 0] }, format: (n) => `${n}` }));
  it("draws one side up and the other down from one baseline, in the diverging colours", () => {
    expect(c.data.datasets.map((d: Any) => d.data)).toEqual([[4, 2, 0], [-1, -5, -0]]);
    expect(c.data.datasets.map((d: Any) => d.backgroundColor)).toEqual(["--div-6", "--div-2"]);
    expect(new Set(c.data.datasets.map((d: Any) => d.stack)).size).toBe(1);
  });
  it("reads sizes without a sign, and says what is left of one after the other", () => {
    expect(c.options.scales.y.ticks.callback(-5)).toBe("5");
    const { label, footer } = c.options.plugins.tooltip.callbacks;
    expect(label({ dataset: { label: "Gone" }, parsed: { y: -5 } })).toBe(" Gone: 5");
    expect(footer([{ parsed: { y: 2 } }, { parsed: { y: -5 } }])).toBe("Net −3");
    expect(footer([{ parsed: { y: 4 } }, { parsed: { y: -1 } }])).toBe("Net +3");
    expect(footer([{ parsed: { y: 0 } }, { parsed: { y: -0 } }])).toBe("Net 0");
  });
});

describe("dotInterval", () => {
  const rows = [{ label: "forge", rate: 0.82, lower: 0.71, upper: 0.9, n: 61 }, { label: "orchard", rate: null, lower: null, upper: null, n: 0 }];
  const s = dotInterval({ rows, max: 1, reference: { value: 0.7, label: "Target" } });
  const c = made(s);
  it("draws the rate as a dot over its interval, and nothing for a row not measured", () => {
    expect(c.data.labels).toEqual(["forge · n 61", "orchard · n 0"]);
    expect(c.data.datasets[0].data).toEqual([0.82, null]);
    expect(c.data.datasets[1].data).toEqual([[0.71, 0.9], null]);
    expect(c.options.scales.x.max).toBe(1);
  });
  it("says the rate, its interval and the sample in the tooltip", () => {
    const { label } = c.options.plugins.tooltip.callbacks;
    expect(label({ dataIndex: 0 })).toBe(" 82% (71% to 90%), n = 61");
    expect(label({ dataIndex: 1 })).toBe(" not measured, n = 0");
  });
  it("draws a reference line only when given one", () => {
    expect(c.plugins.map((p: Any) => p.id)).toEqual(["referenceLine"]);
    expect(made(dotInterval({ rows })).plugins).toEqual([]);
  });
});

describe("a count's axis", () => {
  const value = (s: { make: () => unknown }) => { const { scales, indexAxis } = made(s).options; return scales[indexAxis === "y" ? "x" : "y"]; };
  it("has whole ticks only, so one or two of a thing never read 0.5", () => {
    for (const s of [timeSeries({ labels: LABELS, series: TWO, format: int }), stackedBars({ labels: LABELS, series: TWO, format: int }),
      stackedBars({ labels: LABELS, series: TWO, format: int, horizontal: true }), rankedBars({ rows: [{ label: "a", value: 1 }], format: int }),
      divergingBars({ labels: LABELS, positive: { label: "New", values: [1, 2, 0] }, negative: { label: "Gone", values: [0, 1, 2] }, format: int }),
      divergingBars({ labels: LABELS, positive: { label: "New", values: [1, 2, 0] }, negative: { label: "Gone", values: [0, 1, 2] }, format: int, horizontal: true })]) {
      expect(value(s).ticks.precision).toBe(0);
    }
  });
  it("is left to the chart for money and shares", () => {
    expect(value(timeSeries({ labels: LABELS, series: TWO, format: money })).ticks.precision).toBeUndefined();
    expect(value(stackedBars({ labels: LABELS, series: TWO })).ticks.precision).toBeUndefined();
  });
});

describe("stackedBars with top", () => {
  it("keeps the first labels as given and adds the rest up, part by part, as a last Other", () => {
    const t = topped(["a", "b", "c", "d"], [{ label: "x", values: [4, 3, 2, 1] }, { label: "y", values: [1, null, null, 5] }], 2);
    expect(t.labels).toEqual(["a", "b", "Other (2)"]);
    expect(t.series.map((s) => s.values)).toEqual([[4, 3, 3], [1, null, 5]]);
    const c = made(stackedBars({ labels: ["a", "b", "c", "d"], series: [{ label: "x", values: [4, 3, 2, 1] }], top: 2, horizontal: true }));
    expect(c.data.labels).toEqual(["a", "b", "Other (2)"]);
    expect(c.data.datasets[0].data).toEqual([4, 3, 3]);
  });
  it("changes nothing when every label fits", () => {
    expect(made(stackedBars({ labels: LABELS, series: TWO, top: 3 })).data.labels).toEqual(LABELS);
  });
  it("leaves a fully-missing tail as null, not zero", () => {
    const t = topped(["a", "b", "c", "d"], [{ label: "x", values: [4, 3, null, null] }, { label: "y", values: [1, 2, 0, null] }], 2);
    expect(t.series.map((s) => s.values)).toEqual([[4, 3, null], [1, 2, 0]]);
    const c = made(stackedBars({ labels: ["a", "b", "c", "d"], series: [{ label: "x", values: [4, 3, null, null] }], top: 2, horizontal: true }));
    expect(c.data.datasets[0].data).toEqual([4, 3, null]);
  });
});

describe("dotInterval's reference inside its scale", () => {
  it("keeps a reference line beyond every rate in the scale when no max is given", () => {
    const c = made(dotInterval({ reference: { value: 0.1, label: "Tolerance" }, rows: [{ label: "a", rate: 0.02, lower: 0.01, upper: 0.03, n: 50 }] }));
    expect(c.options.scales.x.max).toBeUndefined();
    expect(c.options.scales.x.suggestedMax).toBe(0.1);
  });
});

describe("dotInterval at the end of its scale", () => {
  it("draws a dot at 100% whole: the dots are not cut at the plot's edge", () => {
    const c = made(dotInterval({ max: 1, rows: [{ label: "a", rate: 1, lower: 0.8, upper: 1, n: 10 }] }));
    expect(c.data.datasets[0].clip).toBe(false);
    expect(c.options.scales.x.max).toBe(1);
  });
});

describe("aligned", () => {
  it("gives the value axis the same room on every chart of a stack", () => {
    const scale = { width: 31 };
    made(aligned(stackedBars({ labels: LABELS, series: TWO }))).options.scales.y.afterFit(scale);
    expect(scale.width).toBe(52);
  });
});

