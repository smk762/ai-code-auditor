"use client";
// A chart in a card with its numbers one click away: the picture on the page, the table behind "View data" with
// CSV and JSON downloads. Use it for every chart, so no chart ships without its data.
import type { ReactNode } from "react";
import type { ChartSpec } from "@/lib/charts";
import { Chart } from "./Chart";
import { Card, Empty, type TipProps } from "./ui";
import { type TableData, ViewData } from "./ViewData";

/** `chart` is a preset from lib/charts.ts; `label` says what the picture shows, for a screen reader; `data` is the
 *  table behind it (its `id` goes in the address as `?data=<id>`). With no rows it shows `empty` and draws nothing.
 *  `children` sit under the chart, left of the link: a total, a note on what the picture leaves out. */
export function ChartCard<T>({ title, hint, term, info, span, className, chart, label, height, data, empty = "Nothing to show yet.", children }: TipProps & {
  title: string; hint?: ReactNode; span?: 3 | 4 | 5 | 6 | 7 | 8 | 12; className?: string;
  chart: ChartSpec; label: string; height?: number; data: TableData<T>; empty?: ReactNode; children?: ReactNode;
}) {
  return (
    <Card title={title} hint={hint} term={term} info={info} span={span} className={className}>
      {!data.rows.length ? <Empty>{empty}</Empty> : (
        <>
          <Chart spec={chart} height={height} label={`${label}. The same numbers are in the table behind “View data”.`} />
          <div className="chart-foot"><div>{children}</div><ViewData title={title} {...data} /></div>
        </>
      )}
    </Card>
  );
}
