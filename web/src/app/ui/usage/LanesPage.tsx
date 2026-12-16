"use client";
import "./usage.css";
import { useCallback, useState } from "react";
import { Chart, token } from "@/components/Chart";
import { Card, Empty, Grid, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, money } from "@/lib/format";
import { day, hourSpan, laneLabel, laneToken, NAMED_LANES, share } from "./format";
import { Bars, Dot, RangeHead, TableView, useRange } from "./parts";

type Lanes = Json<"/audit/usage/lanes.json">;
const NONE = "No spend recorded in this range yet.";

type Drawing = { days: string[]; series: { label: string; colour: string; values: number[] }[] };

/** Takes what it draws as JSON, so an answer with the same numbers doesn't draw it again. */
function DailyChart({ drawing }: { drawing: string }) {
  const make = useCallback(() => {
    const { days, series: drawn } = JSON.parse(drawing) as Drawing;
    return {
      type: "bar" as const,
      data: {
        labels: days.map((d) => day(d)),
        datasets: drawn.map((s) => ({
          label: s.label, data: s.values, backgroundColor: token(s.colour), borderColor: token("--surface-1"),
          borderWidth: { top: 2 }, borderSkipped: "bottom" as const, borderRadius: 2, maxBarThickness: 24,
        })),
      },
      options: {
        interaction: { mode: "index" as const, intersect: false },
        scales: {
          x: { stacked: true, grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true } },
          y: { stacked: true, border: { display: false }, ticks: { callback: (v: string | number) => `$${v}` } },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            filter: (c: { parsed: { y: number | null } }) => !!c.parsed.y,
            callbacks: {
              label: (c: { dataset: { label?: string }; parsed: { y: number | null } }) => ` ${c.dataset.label}: ${money(c.parsed.y)}`,
              footer: (items: { parsed: { y: number | null } }[]) => `Total ${money(items.reduce((a, c) => a + (c.parsed.y ?? 0), 0))}`,
            },
          },
        },
      },
    };
  }, [drawing]);
  return <Chart make={make} height={250} label="Spend per day, stacked by lane; the same numbers are in the table below" />;
}

function Daily({ data }: { data: Lanes }) {
  const spent = new Set(data.days.flatMap((d) => Object.keys(data.daily[d] ?? {})));
  const named = NAMED_LANES.filter((l) => spent.has(l));
  const rest = [...spent].filter((l) => !NAMED_LANES.includes(l)).sort();
  const of = (d: string, lanes: string[]) => lanes.reduce((a, l) => a + (data.daily[d]?.[l] ?? 0), 0);
  // lanes with no colour of their own are one grey series; the table names them
  const series = [...named.map((l) => ({ label: laneLabel(l), colour: laneToken(l), lanes: [l] })),
    ...(rest.length ? [{ label: rest.length === 1 ? laneLabel(rest[0] ?? "") : "Other lanes", colour: "--neutral", lanes: rest }] : [])];
  const drawing: Drawing = { days: data.days, series: series.map((s) => ({ label: s.label, colour: s.colour, values: data.days.map((d) => of(d, s.lanes)) })) };
  if (!spent.size) return <Empty>{NONE}</Empty>;
  const all = [...named, ...rest];
  return (
    <>
      <DailyChart drawing={JSON.stringify(drawing)} />
      <div className="legend">{series.map((s) => <span key={s.label}><i style={{ background: `var(${s.colour})` }} />{s.label}</span>)}</div>
      <TableView>
        <table>
          <thead><tr><th>Day</th>{all.map((l) => <th key={l} className="num">{laneLabel(l)}</th>)}<th className="num">Total</th></tr></thead>
          <tbody>{[...data.days].reverse().map((d) => (
            <tr key={d}><td>{day(d, true)}</td>{all.map((l) => <td key={l} className="num">{money(data.daily[d]?.[l] ?? 0)}</td>)}<td className="num">{money(of(d, all))}</td></tr>
          ))}</tbody>
        </table>
      </TableView>
    </>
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

function Processes({ rows }: { rows: Lanes["processes"] }) {
  if (!rows.length) return <Empty>{NONE}</Empty>;
  const max = Math.max(...rows.map((p) => p.cost));
  return (
    <div className="table-wrap"><table>
      <thead><tr><th>Process</th><th className="num">Spend</th><th className="num">Calls</th><th className="num">$/call</th><th className="num">Input tokens</th><th className="num">Output tokens</th></tr></thead>
      <tbody>{rows.map((p) => (
        <tr key={p.name}>
          <td className="wide">{p.name}<span className="in-cell" style={{ width: `${max ? (p.cost / max) * 100 : 0}%`, background: `var(${laneToken(p.lane)})` }} /></td>
          <td className="num">{money(p.cost)}</td><td className="num">{int(p.calls)}</td><td className="num">{money(p.calls ? p.cost / p.calls : 0)}</td>
          <td className="num">{int(p.input_tokens)}</td><td className="num">{int(p.output_tokens)}</td>
        </tr>
      ))}</tbody>
    </table></div>
  );
}

const HOURS = Array.from({ length: 24 }, (_, h) => h);
const STEPS = [1, 2, 3, 4, 5, 6, 7];

function Heat({ data }: { data: Lanes }) {
  const [at, setAt] = useState<{ d: string; h: number } | null>(null);
  const days = [...data.days].reverse();
  const max = Math.max(0, ...days.flatMap((d) => data.heatmap[d] ?? []));
  const colour = (v: number) => (v <= 0 || max <= 0 ? undefined : `var(--seq-${Math.min(6, Math.floor((v / max) * 7 - 1e-9)) + 1})`);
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
        <span className="scale"><span>$0</span>{STEPS.map((s) => <i key={s} style={{ background: `var(--seq-${s})` }} />)}<span>{money(max)}/hour</span></span>
        <span>{at ? <>{said}: <b>{money(data.heatmap[at.d]?.[at.h] ?? 0)}</b></> : "Point at an hour for its spend."}</span>
      </div>
    </>
  );
}

const TopHours = ({ rows }: { rows: Lanes["top_hours"] }) => (!rows.length ? <Empty>{NONE}</Empty> : (
  <div className="table-wrap"><table>
    <thead><tr><th>When</th><th>Mostly</th><th className="num">Calls</th><th className="num">Spend</th></tr></thead>
    <tbody>{rows.map((h) => (
      <tr key={`${h.date}:${h.hour}`}><td>{day(h.date)} {String(h.hour).padStart(2, "0")}:00</td><td><Dot token={laneToken(h.top_lane)} />{laneLabel(h.top_lane)}</td>
        <td className="num">{int(h.calls)}</td><td className="num">{money(h.cost)}</td></tr>
    ))}</tbody>
  </table></div>
));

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
            <Card span={8} title="Spend per day, by lane" hint="Which days were hungry, and which lane drove them."><Daily data={data} /></Card>
            <Card span={4} title="Share by lane" hint="Of the spend in the selected range."><Share data={data} /></Card>
            <Card title="Hungriest processes" hint="Lane · repo or conductor mission, the most expensive first; the rest are added up in the last row."><Processes rows={data.processes} /></Card>
            <Card span={7} title="Spend by hour of day" hint="Darker is more spend in that hour (the server's local time). Spikes line up with the 00:30 conductor, the 01:30 batch review and the hourly merge audits."><Heat data={data} /></Card>
            <Card span={5} title="Hungriest hours" hint="The 10 most expensive single hours in the range."><TopHours rows={data.top_hours} /></Card>
          </Grid>
        </>
      )}
    </div>
  );
}
