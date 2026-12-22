"use client";
import "./usage.css";
import { useState } from "react";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { Bars, Dot } from "@/components/marks";
import { Card, Empty, Grid, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { rankedBars, stackedBars } from "@/lib/charts";
import { money } from "@/lib/format";
import { css, neutral, sequential, SEQUENTIAL } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { day, hourSpan, laneLabel, laneToken, NAMED_LANES, share } from "./format";
import { RangeHead, useRange } from "./parts";

type Lanes = Json<"/audit/usage/lanes.json">;
const NONE = "No spend recorded in this range yet.";
const dollars = (n: number) => `$${n.toLocaleString()}`;

/** Spend per day, stacked by lane. The table behind it has a column per lane, the unnamed ones too. */
function Daily({ data }: { data: Lanes }) {
  const spent = new Set(data.days.flatMap((d) => Object.keys(data.daily[d] ?? {})));
  const named = NAMED_LANES.filter((l) => spent.has(l));
  const rest = [...spent].filter((l) => !NAMED_LANES.includes(l)).sort();
  const all = [...named, ...rest];
  const of = (d: string, lanes: string[]) => lanes.reduce((a, l) => a + (data.daily[d]?.[l] ?? 0), 0);
  // lanes with no colour of their own are one grey series; the table names them
  const series = [...named.map((l) => ({ label: laneLabel(l), colour: laneToken(l), lanes: [l] })),
    ...(rest.length ? [{ label: rest.length === 1 ? laneLabel(rest[0] ?? "") : "Other lanes", colour: neutral(), lanes: rest }] : [])];
  const columns: Column<string>[] = [
    { key: "day", label: "Day", value: (d) => d, render: (d) => day(d, true) },
    ...all.map((l): Column<string> => ({ key: l, label: laneLabel(l), num: true, value: (d) => data.daily[d]?.[l] ?? 0, render: (d) => money(data.daily[d]?.[l] ?? 0) })),
    { key: "total", label: "Total", num: true, value: (d) => of(d, all), render: (d) => money(of(d, all)) },
  ];
  return (
    <ChartCard span={8} title="Spend per day, by lane" term="lane" hint="Which days were hungry, and which lane drove them." empty={NONE}
      label="Spend per day, stacked by lane" height={270}
      chart={stackedBars({ labels: data.days.map((d) => day(d)), series: series.map((s) => ({ label: s.label, colour: s.colour, values: data.days.map((d) => of(d, s.lanes)) })), format: money, tick: dollars })}
      data={{ id: "daily", columns, rows: spent.size ? [...data.days].reverse() : [], keyOf: (d) => d, note: "US dollars per day, the newest day first" }} />
  );
}

function Share({ data }: { data: Lanes }) {
  const lanes = data.lanes.filter((l) => l.cost > 0);
  const total = lanes.reduce((a, l) => a + l.cost, 0);
  if (!lanes.length) return <Empty>{NONE}</Empty>;
  return (
    <>
      <Bars rows={lanes.map((l) => ({ key: l.lane, label: laneLabel(l.lane), value: l.cost, token: laneToken(l.lane), amount: <>{money(l.cost)} · {share(l.cost, total)}</> }))} />
      <p><b>{money(total)}</b> total</p>
    </>
  );
}

type Process = Lanes["processes"][number];
const PROCESS: Column<Process>[] = [
  { key: "name", label: "Process", term: "process", wide: true },
  { key: "lane", label: "Lane", term: "lane", render: (p) => <><Dot token={laneToken(p.lane)} />{laneLabel(p.lane)}</> },
  { key: "cost", label: "Spend", num: true, render: (p) => money(p.cost) },
  { key: "calls", label: "Calls", num: true },
  { key: "per_call", label: "$/call", num: true, info: "Spend divided by calls: what one call of this process cost on average.",
    value: (p) => (p.calls ? p.cost / p.calls : null), render: (p) => money(p.calls ? p.cost / p.calls : null) },
  { key: "input_tokens", label: "Input tokens", num: true },
  { key: "output_tokens", label: "Output tokens", num: true },
];

/** The most expensive processes as bars in their lane's colour; calls and tokens are in the table behind. */
function Processes({ rows }: { rows: Lanes["processes"] }) {
  return (
    <ChartCard title="Hungriest processes" term="process" empty={NONE}
      hint="Lane · repo or conductor mission, the most expensive first; the rest are added up in the last row. Calls, cost per call and tokens are behind “View data”."
      label={`Spend per process, the most expensive first${rows[0] ? `: ${rows[0].name}, ${money(rows[0].cost)}` : ""}`}
      chart={rankedBars({ keepOrder: true, rows: rows.map((p) => ({ label: p.name, value: p.cost, colour: laneToken(p.lane) })), format: money, tick: dollars })}
      data={{ id: "processes", columns: PROCESS, rows, keyOf: (p) => p.name }} />
  );
}

const HOURS = Array.from({ length: 24 }, (_, h) => h);

function Heat({ data }: { data: Lanes }) {
  const [at, setAt] = useState<{ d: string; h: number } | null>(null);
  const days = [...data.days].reverse();
  const max = Math.max(0, ...days.flatMap((d) => data.heatmap[d] ?? []));
  const colour = (v: number) => { const t = max > 0 ? sequential(v / max) : undefined; return t && css(t); };
  const said = at && `${day(at.d, true)}, ${hourSpan(at.h)}`;
  return (
    <>
      <div className="table-wrap">
        <div className="heat" role="img" aria-label={`Spend by day and hour, at most ${money(max)} in an hour; the hungriest hours are listed on this page`} onMouseLeave={() => setAt(null)}>
          <div />{HOURS.map((h) => <div key={h} className="h">{h % 3 ? "" : String(h).padStart(2, "0")}</div>)}
          {days.map((d) => [
            <div key={d} className="d">{day(d, true)}</div>,
            ...HOURS.map((h) => <div key={`${d}:${h}`} className="c" style={{ background: colour(data.heatmap[d]?.[h] ?? 0) }} onMouseEnter={() => setAt({ d, h })} onClick={() => setAt({ d, h })} />),
          ])}
        </div>
      </div>
      <div className="heat-foot">
        <span className="scale"><span>$0</span>{SEQUENTIAL.map((t) => <i key={t} style={{ background: css(t) }} />)}<span>{money(max)}/hour</span></span>
        <span>{at ? <>{said}: <b>{money(data.heatmap[at.d]?.[at.h] ?? 0)}</b></> : "Point at an hour for its spend."}</span>
      </div>
    </>
  );
}

type Hour = Lanes["top_hours"][number];
const HOUR: Column<Hour>[] = [
  { key: "when", label: "When", value: (h) => `${h.date} ${String(h.hour).padStart(2, "0")}:00`, render: (h) => `${day(h.date)} ${String(h.hour).padStart(2, "0")}:00` },
  { key: "top_lane", label: "Mostly", info: "The lane that spent the most in that hour.", render: (h) => <><Dot token={laneToken(h.top_lane)} />{laneLabel(h.top_lane)}</> },
  { key: "calls", label: "Calls", num: true },
  { key: "cost", label: "Spend", num: true, render: (h) => money(h.cost) },
];

const TopHours = ({ rows }: { rows: Lanes["top_hours"] }) =>
  (!rows.length ? <Empty>{NONE}</Empty> : <DataTable columns={HOUR} rows={rows} keyOf={(h) => `${h.date}:${h.hour}`} />);

export function LanesPage() {
  const [range, setRange] = useRange();
  const { data, error } = useApi("/audit/usage/lanes.json", { query: { range } }, { poll: 60_000 });
  return (
    <div className="usage">
      <RangeHead title="Spend by lane" data={data} range={range} setRange={setRange} />
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Grid>
            <Daily data={data} />
            <Card span={4} title="Share by lane" hint="Of the spend in the selected range."><Share data={data} /></Card>
            <Processes rows={data.processes} />
            <Card span={7} title="Spend by hour of day" hint="Darker is more spend in that hour (the server's local time). Spikes line up with the 00:30 conductor, the 00:45 batch review and the hourly merge audits."><Heat data={data} /></Card>
            <Card span={5} title="Hungriest hours" hint="The 10 most expensive single hours in the range."><TopHours rows={data.top_hours} /></Card>
          </Grid>
        </>
      )}
    </div>
  );
}
