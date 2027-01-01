// Chart presets: the few forms the pages draw, each a correct Chart.js config with the app's axes, number formats,
// tooltips, legend and colours. A page gives data and says what a number looks like (`format`); it writes no
// Chart.js options and picks no colour by name. Draw one with <ChartCard chart={…}> (or <Chart spec={…}>).
//
//   timeSeries     one or a few measures over time, as lines
//   stackedBars    parts of a total per category or per day; `horizontal` for long category names
//   rankedBars     one measure across things, largest first, the value at each bar's end
//   divergingBars  two opposite amounts around zero (new against gone, over against under)
//   dotInterval    a rate with its interval and sample size per row, on one scale
//
// Rules they keep, so a page need not: bars start at zero; one value axis; a legend only for two or more series;
// series colours in a fixed order (lib/palette.ts), a thing's own colour when the page gives one; text in the text
// colours, never a series colour.
import type { Chart, ChartConfiguration, Plugin } from "chart.js";
import { int, pct } from "./format";
import { DIVERGING, neutral, series as seriesToken, token, type Token } from "./palette";

/** A chart to draw. `key` changes when its data does: the chart is drawn again only then. */
export type ChartSpec = { key: string; make: () => ChartConfiguration; height?: number };

/** One measure across the chart's labels. `colour` is the thing's own token (lib/palette.ts) when it has one, so it
 *  keeps it on every chart; left out, series take the palette's order. A missing value is null, never 0. */
export type Series = { label: string; values: readonly (number | null)[]; colour?: Token };

/** How a value reads: `money`, `int`, `pct`, `compact` from lib/format.ts. Every preset takes `format` (the tooltip,
 *  a bar's end, and the axis) and `tick` for an axis that wants it shorter ("$20" beside a tooltip's "$20.00"). */
export type Format = (n: number) => string;
type Formats = { format?: Format; tick?: Format };

const plain: Format = (n) => n.toLocaleString();
const BAR = 24; // the thickest a bar gets, whatever room it has
const ROW = 30; // a horizontal bar's row
const colourOf = (s: { colour?: Token }, i: number) => token(s.colour ?? seriesToken(i));
const spec = (name: string, data: unknown, make: () => object, height?: number): ChartSpec =>
  ({ key: `${name}:${JSON.stringify(data)}`, make: make as () => ChartConfiguration, ...(height ? { height } : {}) });

const legend = (count: number) => ({
  display: count > 1, position: "bottom" as const, align: "start" as const,
  labels: { boxWidth: 10, boxHeight: 10, useBorderRadius: true, borderRadius: 3, padding: 14 },
});
/** The value axis. A count (`int`) gets whole ticks only: 0, 1, 2, never 0.5 printed as "1". */
const valueAxis = (format: Format, more: object = {}, whole = false) => ({
  beginAtZero: true, border: { display: false },
  ticks: { maxTicksLimit: 6, ...(whole ? { precision: 0 } : {}), callback: (v: string | number) => format(Number(v)) }, ...more,
});
const whole = (o: Formats) => o.format === int;
const categoryAxis = (more: object = {}) => ({ grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true }, ...more });
const NAME = 40; // the most characters of a row's name, whatever room it has
const BESIDE = 16; // what an axis keeps of its width beside the names: the tick mark, and the padding either side
/** The names down the side of a horizontal chart: every one shown, and a long one cut short rather than run off the
 *  card. The axis gets at most half the chart (`maxWidth`), so a name is measured against that: a count of
 *  characters alone still clips the start of a name on a phone. The tooltip has it in full. */
const rowAxis = (more: object = {}) => categoryAxis({
  ...more,
  ticks: {
    autoSkip: false,
    callback(this: { chart: Chart; maxWidth?: number; getLabelForValue: (v: number) => string }, v: string | number) {
      return fitted(this.chart, this.getLabelForValue(Number(v)), (this.maxWidth || Infinity) - BESIDE);
    },
  },
});
/** `name` in at most `max` characters, the last an ellipsis when it was longer. */
export const cut = (name: string, max: number) => (name.length > max ? `${name.slice(0, max - 1)}…` : name);
const textFont = (chart: Chart) => `${chart.options.font?.size ?? 12}px ${chart.options.font?.family ?? "sans-serif"}`;
/** `name` cut to at most NAME characters, and shorter until it is no wider than `room` pixels in the chart's font. */
function fitted(chart: Chart, name: string, room: number): string {
  const { ctx } = chart;
  ctx.save();
  ctx.font = textFont(chart);
  let most = Math.min(name.length, NAME);
  while (most > 2 && ctx.measureText(cut(name, most)).width > room) most -= 1;
  ctx.restore();
  return cut(name, most);
}
const textWidth = (words: readonly string[]) => Math.min(140, Math.max(0, ...words.map((w) => w.length)) * 7 + 12);

type Tip = { dataset: { label?: string }; parsed: { x: number | null; y: number | null }; dataIndex: number; datasetIndex: number };

// ── lines over time ─────────────────────────────────────────────────────

/** Each line's name at its end, when the ends sit apart and the chart has room; the legend names them all anyway. */
const endLabels = (names: readonly string[]): Plugin => ({
  id: "endLabels",
  afterDatasetsDraw(chart) {
    if (chart.width < 480) return;
    const ends = names.flatMap((name, i) => {
      const meta = chart.getDatasetMeta(i);
      const last = meta.hidden ? undefined : meta.data.findLast((p) => !(p as unknown as { skip?: boolean }).skip);
      return last ? [{ name, y: last.y }] : [];
    }).sort((a, b) => a.y - b.y);
    // two ends close enough to print over each other: name none, rather than some lines and not others
    if (ends.some((e, i) => i > 0 && e.y - (ends[i - 1]?.y ?? 0) < 14)) return;
    const { ctx } = chart;
    ctx.save();
    ctx.font = textFont(chart); ctx.fillStyle = token("--text-secondary"); ctx.textBaseline = "middle"; ctx.textAlign = "left";
    for (const e of ends) ctx.fillText(e.name, chart.chartArea.right + 8, e.y);
    ctx.restore();
  },
});

/** Lines over time: `labels` are the times in order, each series a line. With up to four series each line is also
 *  named at its end. `area` washes under a single line. `zero: false` lets the value axis start near the data, for a
 *  measure whose changes matter more than its size (say so in the card's hint). */
export function timeSeries(o: { labels: readonly string[]; series: readonly Series[]; zero?: boolean; area?: boolean } & Formats): ChartSpec {
  const format = o.format ?? plain;
  const direct = o.series.length > 1 && o.series.length <= 4;
  return spec("time", [o.labels, o.series, o.zero, o.area], () => ({
    type: "line",
    data: {
      labels: [...o.labels],
      datasets: o.series.map((s, i) => {
        const colour = colourOf(s, i);
        return {
          label: s.label, data: [...s.values], borderColor: colour, backgroundColor: o.area && o.series.length === 1 ? `${colour}1a` : colour,
          fill: !!o.area && o.series.length === 1, borderWidth: 2, borderJoinStyle: "round" as const, tension: 0,
          pointRadius: o.labels.length > 24 ? 0 : 3, pointHoverRadius: 5, pointHitRadius: 12, pointBackgroundColor: colour, pointBorderWidth: 0,
        };
      }),
    },
    options: {
      interaction: { mode: "index" as const, intersect: false },
      layout: { padding: (c: { chart: Chart }) => ({ right: direct && c.chart.width >= 480 ? textWidth(o.series.map((s) => s.label)) : 0 }) },
      scales: { x: categoryAxis(), y: valueAxis(o.tick ?? format, { beginAtZero: o.zero !== false }, whole(o)) },
      plugins: {
        legend: legend(o.series.length),
        tooltip: { callbacks: { label: (c: Tip) => ` ${c.dataset.label}: ${c.parsed.y == null ? "—" : format(c.parsed.y)}` } },
      },
    },
    plugins: direct ? [endLabels(o.series.map((s) => s.label))] : [],
  }));
}

// ── bars ────────────────────────────────────────────────────────────────

const MAX_STACK = 8; // series a stack shows before the rest are added up as one

/** The series as drawn: the first MAX_STACK, and past them the tail added up per label as one grey "Other (n)". */
export function foldSeries(series: readonly Series[], max = MAX_STACK): Series[] {
  if (series.length <= max) return [...series];
  const rest = series.slice(max);
  const values = (rest[0]?.values ?? []).map((_, j) => {
    const parts = rest.map((s) => s.values[j]).filter((v): v is number => v != null);
    return parts.length ? parts.reduce((a, v) => a + v, 0) : null;
  });
  return [...series.slice(0, max), { label: `Other (${rest.length})`, values, colour: neutral() }];
}

/** The first `top` labels as given, and the rest added up under one last "Other (n)" label, part by part. */
export function topped(labels: readonly string[], series: readonly Series[], top?: number): { labels: readonly string[]; series: readonly Series[] } {
  if (!top || labels.length <= top) return { labels, series };
  return {
    labels: [...labels.slice(0, top), `Other (${labels.length - top})`],
    series: series.map((s) => {
      const parts = s.values.slice(top).filter((v): v is number => v != null);
      return { ...s, values: [...s.values.slice(0, top), parts.length ? parts.reduce((a, v) => a + v, 0) : null] };
    }),
  };
}

/** Stacked bars: parts of a total per label. Upright for days and short names; `horizontal` for long names, one row
 *  each. The tooltip lists a bar's parts and their total. `top` keeps that many labels, in the order given (rank
 *  them first), and adds the rest up as "Other (n)"; the table behind the chart keeps every row. A series past the
 *  palette's eighth is grey: fold the tail into one "Other" series before handing them over. */
export function stackedBars(input: { labels: readonly string[]; series: readonly Series[]; horizontal?: boolean; top?: number } & Formats): ChartSpec {
  const o = { ...input, ...topped(input.labels, input.series, input.top) };
  const format = o.format ?? plain;
  const flat = !!o.horizontal;
  const value = (c: Tip) => (flat ? c.parsed.x : c.parsed.y);
  const series = foldSeries(o.series);
  return spec("stack", [o.labels, series, flat], () => ({
    type: "bar",
    data: {
      labels: [...o.labels],
      datasets: series.map((s, i) => ({
        label: s.label, data: [...s.values], backgroundColor: colourOf(s, i), maxBarThickness: BAR, borderRadius: 2,
        // a thin line of the card's colour between the parts, so neighbours read apart without an outline
        borderColor: token("--surface-1"), borderWidth: flat ? { right: 2 } : { top: 2 }, borderSkipped: flat ? ("left" as const) : ("bottom" as const),
      })),
    },
    options: {
      indexAxis: flat ? ("y" as const) : ("x" as const),
      interaction: { mode: "index" as const, axis: flat ? ("y" as const) : ("x" as const), intersect: false },
      scales: flat
        ? { x: valueAxis(o.tick ?? format, { stacked: true }, whole(o)), y: rowAxis({ stacked: true }) }
        : { x: categoryAxis({ stacked: true }), y: valueAxis(o.tick ?? format, { stacked: true }, whole(o)) },
      plugins: {
        legend: legend(series.length),
        tooltip: {
          filter: (c: Tip) => !!value(c),
          callbacks: {
            label: (c: Tip) => ` ${c.dataset.label}: ${format(value(c) ?? 0)}`,
            footer: (items: Tip[]) => (series.length > 1 ? `Total ${format(items.reduce((a, c) => a + (value(c) ?? 0), 0))}` : ""),
          },
        },
      },
    },
  }), flat ? o.labels.length * ROW + (series.length > 1 ? 84 : 48) : undefined);
}

/** A bar's value printed past its end, in the text colour. */
const tipLabels = (words: readonly string[]): Plugin => ({
  id: "tipLabels",
  afterDatasetsDraw(chart) {
    const { ctx } = chart;
    ctx.save();
    ctx.font = textFont(chart); ctx.fillStyle = token("--text-secondary"); ctx.textBaseline = "middle"; ctx.textAlign = "left";
    chart.getDatasetMeta(0).data.forEach((bar, i) => { if (words[i]) ctx.fillText(words[i], bar.x + 6, bar.y); });
    ctx.restore();
  },
});

export type Ranked = { label: string; value: number; colour?: Token };

/** The rows as they are drawn: largest first, and past `top` the rest added up as one grey "Other (n)" row, last. */
export function ranked(rows: readonly Ranked[], top?: number, keepOrder = false): Ranked[] {
  const sorted = keepOrder ? [...rows] : [...rows].sort((a, b) => b.value - a.value);
  if (!top || sorted.length <= top) return sorted;
  const rest = sorted.slice(top);
  return [...sorted.slice(0, top), { label: `Other (${rest.length})`, value: rest.reduce((a, r) => a + r.value, 0), colour: neutral() }];
}

/** One measure across things, as horizontal bars, largest first, each with its value at the bar's end. One colour,
 *  since the rows are one measure; give rows their own `colour` only when it is theirs on the page's other charts.
 *  `top` keeps that many and adds the rest up as "Other". `keepOrder` draws the rows as given, for a list the API
 *  already ranked (its own "other" row stays last). */
export function rankedBars(o: { rows: readonly Ranked[]; top?: number; keepOrder?: boolean } & Formats): ChartSpec {
  const format = o.format ?? plain;
  const rows = ranked(o.rows, o.top, o.keepOrder);
  const words = rows.map((r) => format(r.value));
  return spec("ranked", rows, () => ({
    type: "bar",
    data: {
      labels: rows.map((r) => r.label),
      datasets: [{ data: rows.map((r) => r.value), backgroundColor: rows.map((r) => token(r.colour ?? seriesToken(0))), maxBarThickness: BAR, borderRadius: 4 }],
    },
    options: {
      indexAxis: "y" as const,
      interaction: { mode: "index" as const, axis: "y" as const, intersect: false },
      layout: { padding: { right: textWidth(words) } },
      scales: { x: valueAxis(o.tick ?? format, {}, whole(o)), y: rowAxis() },
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c: Tip) => ` ${format(c.parsed.x ?? 0)}` } } },
    },
    plugins: [tipLabels(words)],
  }), rows.length * ROW + 48);
}

/** Two opposite amounts around zero, per label: `positive` grows up (or right), `negative` down (or left), both given
 *  as plain sizes. Orange against blue, which mean "more" and "fewer", not bad and good: name each side in its label.
 *  The tooltip gives both and what is left of one after the other. */
export function divergingBars(o: {
  labels: readonly string[]; positive: { label: string; values: readonly number[] }; negative: { label: string; values: readonly number[] };
  horizontal?: boolean;
} & Formats): ChartSpec {
  const format = o.format ?? plain;
  const flat = !!o.horizontal;
  const value = (c: Tip) => (flat ? c.parsed.x : c.parsed.y) ?? 0;
  const side = (label: string, values: readonly number[], sign: 1 | -1, colour: Token) => ({
    label, data: values.map((v) => sign * Math.abs(v)), backgroundColor: token(colour), maxBarThickness: BAR, borderRadius: 4, stack: "one",
  });
  const signed = valueAxis((v) => (o.tick ?? format)(Math.abs(v)), {
    stacked: true, grid: { color: (c: { tick: { value: number } }) => token(c.tick.value === 0 ? "--text-muted" : "--grid") },
  }, whole(o));
  return spec("diverging", [o.labels, o.positive, o.negative, flat], () => ({
    type: "bar",
    data: { labels: [...o.labels], datasets: [side(o.positive.label, o.positive.values, 1, DIVERGING.positive), side(o.negative.label, o.negative.values, -1, DIVERGING.negative)] },
    options: {
      indexAxis: flat ? ("y" as const) : ("x" as const),
      interaction: { mode: "index" as const, axis: flat ? ("y" as const) : ("x" as const), intersect: false },
      scales: flat ? { x: signed, y: rowAxis({ stacked: true }) } : { x: categoryAxis({ stacked: true }), y: signed },
      plugins: {
        legend: legend(2),
        tooltip: {
          callbacks: {
            label: (c: Tip) => ` ${c.dataset.label}: ${format(Math.abs(value(c)))}`,
            footer: (items: Tip[]) => { const net = items.reduce((a, c) => a + value(c), 0); return `Net ${net > 0 ? "+" : net < 0 ? "−" : ""}${format(Math.abs(net))}`; },
          },
        },
      },
    },
  }), flat ? o.labels.length * ROW + 84 : undefined);
}

// ── a rate with its interval ────────────────────────────────────────────

/** A dashed line across the plot at a value the server names (a tolerance, a target), with its name and number. */
const referenceLine = (value: number, words: string): Plugin => ({
  id: "referenceLine",
  afterDatasetsDraw(chart) {
    const x = chart.scales.x?.getPixelForValue(value);
    const { ctx, chartArea: area } = chart;
    if (x == null || x < area.left || x > area.right) return;
    ctx.save();
    ctx.strokeStyle = ctx.fillStyle = token("--text-secondary");
    ctx.lineWidth = 1.5; ctx.setLineDash([6, 4]);
    ctx.beginPath(); ctx.moveTo(x, area.top); ctx.lineTo(x, area.bottom); ctx.stroke();
    ctx.font = textFont(chart); ctx.textBaseline = "bottom";
    const left = x > (area.left + area.right) / 2;
    ctx.textAlign = left ? "right" : "left";
    ctx.fillText(words, x + (left ? -6 : 6), area.top - 4);
    ctx.restore();
  },
});

export type Interval = { label: string; rate: number | null; lower: number | null; upper: number | null; n: number };

/** A rate per row as a dot, with its interval as a thin bar behind it and its sample size beside its name, all on
 *  one scale from zero. A row with no rate (nothing measured) keeps its place and draws nothing. `reference` draws a
 *  dashed line at a value the API gave (never a number written in the app), named with `label`. `max` ends the
 *  scale (1 for a share). */
export function dotInterval(o: {
  rows: readonly Interval[]; max?: number; reference?: { value: number; label: string }; colour?: Token;
} & Formats): ChartSpec {
  const format = o.format ?? ((n: number) => pct(n));
  const said = (r: Interval) => (r.rate == null ? "not measured"
    : `${format(r.rate)}${r.lower != null && r.upper != null ? ` (${format(r.lower)} to ${format(r.upper)})` : ""}`);
  return spec("interval", [o.rows, o.max, o.reference, o.colour], () => ({
    type: "bar",
    data: {
      labels: o.rows.map((r) => `${r.label} · n ${r.n.toLocaleString()}`),
      datasets: [
        {
          type: "line" as const, label: "Rate", data: o.rows.map((r) => r.rate), showLine: false, order: 0,
          clip: false as const, // a dot at the end of the scale (a rate of 100%) is drawn whole, not cut at the plot's edge
          pointRadius: 5, pointHoverRadius: 6, pointHitRadius: 14, pointBackgroundColor: token(o.colour ?? seriesToken(0)),
          pointBorderColor: token("--surface-1"), pointBorderWidth: 2, // a ring of the card's colour keeps the dot clear of its bar
        },
        {
          label: "Interval", data: o.rows.map((r) => (r.lower != null && r.upper != null ? [r.lower, r.upper] : null)), order: 1,
          backgroundColor: token("--neutral"), barThickness: 4, borderRadius: 2, borderSkipped: false as const,
        },
      ],
    },
    options: {
      indexAxis: "y" as const,
      interaction: { mode: "index" as const, axis: "y" as const, intersect: false },
      layout: { padding: { top: o.reference ? 18 : 0 } },
      scales: { x: valueAxis(o.tick ?? format, o.max != null ? { max: o.max } : o.reference ? { suggestedMax: o.reference.value } : {}), y: rowAxis() },
      plugins: {
        legend: { display: false },
        tooltip: {
          filter: (c: Tip) => c.datasetIndex === 0,
          callbacks: { label: (c: Tip) => { const r = o.rows[c.dataIndex]; return r ? ` ${said(r)}, n = ${r.n.toLocaleString()}` : ""; } },
        },
      },
    },
    plugins: o.reference ? [referenceLine(o.reference.value, `${o.reference.label} ${format(o.reference.value)}`)] : [],
  }), o.rows.length * ROW + (o.reference ? 66 : 48));
}

/** The same room for the value axis on charts stacked in one card, so a day's bars stand one under the other
 *  whatever the widths of their axis labels. (Two measures never share an axis: each gets its own chart.) */
export function aligned(spec: ChartSpec, width = 52): ChartSpec {
  return { ...spec, make: () => {
    const config = spec.make();
    const y = (config.options as { scales?: { y?: { afterFit?: (scale: { width: number }) => void } } } | undefined)?.scales?.y;
    if (y) y.afterFit = (scale) => { scale.width = width; };
    return config;
  } };
}
