// The runs list as a time series: one line per pipeline over the runs' start times, a failed run drawn as a cross
// (a shape as well as a colour) and left out of its pipeline's line. No preset in lib/charts.ts places points by
// time or marks single points, so this builds its own config the way they do.
import type { Chart, ChartConfiguration } from "chart.js";
import type { ChartSpec } from "@/lib/charts";
import { series, status, token, type Token } from "@/lib/palette";

export type RunPoint = { at: number; pipeline: string; failed: boolean; value: number | null; name: string };

/** A pipeline's colour: its place in the full list of pipelines, so a filter doesn't repaint the one that stays. */
export const pipelineToken = (pipeline: string, all: readonly string[]): Token => series([...all].sort().indexOf(pipeline));

const dayOf = (ms: number) => new Date(ms).toLocaleDateString(undefined, { day: "numeric", month: "short" });
const timeOf = (ms: number) => new Date(ms).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

type Tip = { raw: unknown; dataset: { label?: string } };

/** `points` in any order; `pipelines` is every pipeline there is (for the colours). `format` says a value in words. */
export function runSeries(o: { points: readonly RunPoint[]; pipelines: readonly string[]; format: (n: number) => string; tick?: (n: number) => string }): ChartSpec {
  const shown = [...new Set(o.points.map((p) => p.pipeline))].sort();
  const of = (pipeline: string, failed: boolean) => o.points.filter((p) => p.pipeline === pipeline && p.failed === failed && p.value != null)
    .sort((a, b) => a.at - b.at).map((p) => ({ x: p.at, y: p.value as number, name: p.name }));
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
        x: { type: "linear" as const, grid: { display: false }, offset: true,
          ticks: { maxRotation: 0, maxTicksLimit: 6, callback(this: { chart: Chart }, v: string | number) { return dayOf(Number(v)); } } },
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
