"use client";
// A chart in a card with its numbers one click away: the picture on the page, the table behind "View data" with
// CSV and JSON downloads. Use it for every chart, so no chart ships without its data.
import type { ReactNode } from "react";
import { aligned, type ChartSpec } from "@/lib/charts";
import { Chart } from "./Chart";
import { Card, Empty, type TipProps } from "./ui";
import { type TableData, ViewData } from "./ViewData";

/** `chart` is a preset from lib/charts.ts; `label` says what the picture shows, for a screen reader; `data` is the
 *  table behind it (its `id` goes in the address as `?data=<id>`). With no rows it shows `empty` and draws nothing.
 *  `children` sit under the chart, left of the link: a total, a note on what the picture leaves out. `above` sits
 *  over it: a key, a switch. `id` is the card's, for a link to it. */
export function ChartCard<T>({ id, title, hint, term, info, span, className, chart, label, height, data, empty = "Nothing to show yet.", above, children }: TipProps & {
  id?: string; title: string; hint?: ReactNode; span?: 3 | 4 | 5 | 6 | 7 | 8 | 12; className?: string;
  chart: ChartSpec; label: string; height?: number; data: TableData<T>; empty?: ReactNode; above?: ReactNode; children?: ReactNode;
}) {
  return (
    <Card id={id} title={title} hint={hint} term={term} info={info} span={span} className={className}>
      {!data.rows.length ? <Empty>{empty}</Empty> : (
        <>
          {above}
          <Chart spec={chart} height={height} label={`${label}. The same numbers are in the table behind “View data”.`} />
          <div className="chart-foot"><div>{children}</div><ViewData title={title} {...data} /></div>
        </>
      )}
    </Card>
  );
}

export type ChartRow = { title: ReactNode; chart: ChartSpec; label: string; height?: number };

/** Two or more charts over the same labels, one under the other, with one table behind them: each measure gets its
 *  own chart and its own axis (never two scales on one), and the value axes take the same room so a day's marks
 *  line up down the card. It goes inside a card; `children` sit left of the "View data" link. */
export function ChartRows<T>({ rows, data, children }: { rows: readonly ChartRow[]; data: TableData<T>; children?: ReactNode }) {
  return (
    <div className="chart-rows">
      {rows.map((r, i) => (
        <div key={i}>
          <h3>{r.title}</h3>
          <Chart spec={aligned(r.chart)} height={r.height} label={`${r.label}. The same numbers are in the table behind “View data”.`} />
        </div>
      ))}
      <div className="chart-foot"><div>{children}</div><ViewData {...data} /></div>
    </div>
  );
}

