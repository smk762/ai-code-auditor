// The runs list as a time series: one line per pipeline over the runs' start times, a failed run drawn as a cross
// (a shape as well as a colour) and left out of its pipeline's line. No preset in lib/charts.ts places points by
// time or marks single points, so this builds its own config the way they do.
import type { ChartConfiguration } from "chart.js";
import type { ChartSpec } from "@/lib/charts";
import { series, status, token, type Token } from "@/lib/palette";

export type RunPoint = { at: number; pipeline: string; failed: boolean; value: number | null; name: string };

/** A pipeline's colour: its place in the full list of pipelines, so a filter doesn't repaint the one that stays. */
export const pipelineToken = (pipeline: string, all: readonly string[]): Token => series([...all].sort().indexOf(pipeline));

const dayOf = (ms: number) => new Date(ms).toLocaleDateString(undefined, { day: "numeric", month: "short" });
const clockOf = (ms: number) => new Date(ms).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
const timeOf = (ms: number) => new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

const HOUR = 3_600_000, DAY = 24 * HOUR;

/** The time axis for points at `times`: its two ends, and where its ticks go. A number axis left to itself puts its
 *  ticks at round numbers of milliseconds, which names one day several times over when the runs span a few days, and
 *  around a single run it reaches years either way. So the ends sit just outside the runs (half a day either side of
 *  a single one), and the ticks fall on the reader's midnights, a whole number of days apart; over less than three
 *  days they fall on whole hours, each named by its time and a midnight by its day. */
export function timeAxis(all: readonly number[], most = 6): { min: number; max: number; ticks: number[]; label: (ms: number) => string } {
  const times = all.filter(Number.isFinite); // a start time that can't be read places no point
  if (!times.length) return { min: 0, max: DAY, ticks: [], label: dayOf };
  const lo = Math.min(...times), hi = Math.max(...times);
  const pad = hi > lo ? (hi - lo) * 0.04 : DAY / 2;
  const min = lo - pad, max = hi + pad, span = max - min;
  const hours = span < 3 * DAY;
  const steps = hours ? [1, 2, 3, 6, 12] : [1, 2, 7, 14, 30, 90, 180, 365];
  const step = steps.find((n) => span / (n * (hours ? HOUR : DAY)) <= most) ?? steps[steps.length - 1] ?? 1;
  const ticks: number[] = [];
  const at = new Date(min);
  at.setHours(0, 0, 0, 0);
  if (!hours && at.getTime() < min) at.setDate(at.getDate() + 1); // days count from the first midnight on the axis
  // by the calendar, not by adding milliseconds: a day is 23 or 25 hours long when the clocks change
  for (; at.getTime() <= max; hours ? at.setHours(at.getHours() + step) : at.setDate(at.getDate() + step)) if (at.getTime() >= min) ticks.push(at.getTime());
  return { min, max, ticks, label: (ms) => (hours && new Date(ms).getHours() !== 0 ? clockOf(ms) : dayOf(ms)) };
}

type Tip = { raw: unknown; dataset: { label?: string } };

/** `points` in any order; `pipelines` is every pipeline there is (for the colours). `format` says a value in words. */
export function runSeries(o: { points: readonly RunPoint[]; pipelines: readonly string[]; format: (n: number) => string; tick?: (n: number) => string }): ChartSpec {
  const shown = [...new Set(o.points.map((p) => p.pipeline))].sort();
  const of = (pipeline: string, failed: boolean) => o.points.filter((p) => p.pipeline === pipeline && p.failed === failed && p.value != null && Number.isFinite(p.at))
    .sort((a, b) => a.at - b.at).map((p) => ({ x: p.at, y: p.value as number, name: p.name }));
  const axis = timeAxis(o.points.filter((p) => p.value != null).map((p) => p.at));
  const make = () => ({
    type: "line",
    data: {
      datasets: shown.flatMap((p) => {
        const colour = token(pipelineToken(p, o.pipelines));
        const ok = of(p, false), bad = of(p, true);
        return [
          { label: p, data: ok, borderColor: colour, backgroundColor: colour, borderWidth: 2, borderJoinStyle: "round" as const, tension: 0,
            pointRadius: ok.length > 40 ? 0 : 3, pointHoverRadius: 5, pointHitRadius: 10, pointBorderWidth: 0 },
          ...(bad.length ? [{ label: `${p}, failed`, data: bad, showLine: false, pointStyle: "crossRot" as const, pointRadius: 5, pointHoverRadius: 7, pointHitRadius: 10,
            borderColor: token(status("critical")), backgroundColor: token(status("critical")), pointBorderWidth: 2.5 }] : []),
        ];
      }),
    },
    options: {
      interaction: { mode: "nearest" as const, intersect: false },
      scales: {
        x: { type: "linear" as const, grid: { display: false }, min: axis.min, max: axis.max,
          afterBuildTicks(scale: { ticks: { value: number }[] }) { scale.ticks = axis.ticks.map((value) => ({ value })); },
          ticks: { maxRotation: 0, callback: (v: string | number) => axis.label(Number(v)) } },
        y: { beginAtZero: true, border: { display: false }, ticks: { maxTicksLimit: 5, callback: (v: string | number) => (o.tick ?? o.format)(Number(v)) } },
      },
      plugins: {
        legend: { display: false }, // the card names the pipelines and the cross in words under the chart
        tooltip: {
          callbacks: {
            title: (items: Tip[]) => { const r = items[0]?.raw as { x: number; name: string } | undefined; return r ? `${r.name} · ${timeOf(r.x)}` : ""; },
            label: (c: Tip) => ` ${c.dataset.label}: ${o.format((c.raw as { y: number }).y)}`,
          },
        },
      },
    },
  });
  return { key: `runs:${JSON.stringify([o.points, o.pipelines])}`, make: make as unknown as () => ChartConfiguration };
}
