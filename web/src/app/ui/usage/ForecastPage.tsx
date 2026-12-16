"use client";
import "./usage.css";
import { useCallback } from "react";
import { AppLink } from "@/components/AppLink";
import { Chart, token } from "@/components/Chart";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { builtAt, day, laneLabel, left } from "./format";
import { TableView } from "./parts";

type Burn = Json<"/audit/usage/burn.json">;
type Run = Json<"/audit/usage/forecast.json">["runs"][number];

function BurnChart({ data }: { data: Burn }) {
  const { month: m, cumulative: days } = data;
  const make = useCallback(() => {
    const line = token("--series-1"), ink = token("--text-secondary");
    const base = { borderWidth: 2, pointRadius: 0, pointHoverRadius: 4, borderColor: line, backgroundColor: line };
    return {
      type: "line" as const,
      data: {
        labels: days.map((d) => day(d.date)),
        datasets: [
          { ...base, label: "Spent", data: days.map((d) => d.actual) },
          { ...base, label: "Projected", data: days.map((d) => d.projected), borderDash: [5, 4] },
          ...(m.cap == null ? [] : [{ ...base, label: "Cap", data: days.map(() => m.cap), borderColor: ink, backgroundColor: ink, borderWidth: 1.5, borderDash: [6, 4], pointHoverRadius: 0 }]),
        ],
      },
      options: {
        interaction: { mode: "index" as const, intersect: false },
        scales: {
          x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
          y: { beginAtZero: true, border: { display: false }, ticks: { callback: (v: string | number) => `$${v}` } },
        },
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: (c: { dataset: { label?: string }; parsed: { y: number | null } }) => (c.parsed.y == null ? "" : ` ${c.dataset.label}: ${money(c.parsed.y)}`) } },
        },
      },
    };
  }, [days, m.cap]);
  const over = m.cap != null && m.projected >= m.cap;
  return (
    <>
      <p>
        <b>{money(m.spent)}</b> spent since {day(m.start)}. At {money(m.burn_per_day)} a day it reaches <b>{money(m.projected)}</b> by the {day(m.resets)} reset
        {m.cap == null ? ", with no total cap." : over ? <>, <span className="status critical">⚠ over the {money(m.cap)} cap</span>.</> : `, under the ${money(m.cap)} cap.`}
      </p>
      <Chart make={make} height={260} label={`Cumulative spend this budget month: ${money(m.spent)} so far, ${money(m.projected)} projected at the reset${m.cap == null ? "" : `, cap ${money(m.cap)}`}`} />
      <div className="legend">
        <span><i className="line-key" style={{ borderColor: "var(--series-1)" }} />Spent</span>
        <span><i className="line-key dashed" style={{ borderColor: "var(--series-1)" }} />Projected</span>
        {m.cap != null && <span><i className="line-key dashed" style={{ borderColor: "var(--text-secondary)" }} />Cap {money(m.cap)}</span>}
      </div>
      <TableView>
        <table>
          <thead><tr><th>Day</th><th className="num">Spent so far</th><th className="num">Projected</th></tr></thead>
          <tbody>{days.map((d) => <tr key={d.date}><td>{day(d.date, true)}</td><td className="num">{money(d.actual)}</td><td className="num">{money(d.projected)}</td></tr>)}</tbody>
        </table>
      </TableView>
    </>
  );
}

const RunRow = ({ run: r }: { run: Run }) => (
  <tr>
    <td className="when">{r.when}</td>
    <td>{r.job}</td>
    <td className="text">{r.stages.map((s) => (
      <div key={s.lane}>{s.stage}{s.expected_usd == null ? <>: <span className="muted">no history</span></> : <> {money(s.expected_usd)} <span className="muted">({s.basis})</span></>}</div>
    ))}</td>
    <td>{!r.hits.length ? (r.no_history.length ? <span className="status warn">unknown: no history for {r.no_history.map(laneLabel).join(", ")}</span> : <span className="muted">fits</span>) : r.hits.map((h) => (
      <div key={h.cap}><span className={`status ${r.warn ? "critical" : "warn"}`} title={h.label}>{h.key}</span> {left(h.left, h.cap.startsWith("credit:") ? "overdrawn" : "over")}{h.left < 0 ? "" : " left"}, needs {money(h.need + h.before)}</div>
    ))}</td>
  </tr>
);

const FILTER = { show: "" };

function Scheduled() {
  const { data, error } = useApi("/audit/usage/forecast.json", undefined, { poll: 600_000 });
  const { state, set } = useUrlState(FILTER);
  const short = data?.runs.filter((r) => r.hits.length) ?? [];
  const rows = state.show === "short" ? short : data?.runs ?? [];
  return (
    <Card title="Scheduled runs against the caps, next 7 days"
      hint={<>Each scheduled paid run, what it is expected to cost (the most its recent runs spent, plus {data ? `${data.margin_pct}%` : "a margin"}) and the caps that won&apos;t cover it. The hourly watchdog sends a notice once per run and cap for those due within {data ? `${data.warn_hours_before} hours` : "the warning window"}. When they run: <AppLink href="/ui/timers">timers</AppLink>. Same data: <a href="/audit/usage/forecast.json">JSON</a>.</>}>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!!data.problems.length && <p className="status warn" role="alert">⚠ {data.problems.join("; ")}</p>}
          {!!data.unmapped_lanes.length && <p className="status warn">⚠ Spent in the last 30 days by no scheduled job listed here: {data.unmapped_lanes.map(laneLabel).join(", ")}</p>}
          {!data.runs.length ? <Empty>{data.caps ? "No scheduled paid run in the next 7 days." : "Unknown: the forecast can't be made until the problem above is fixed."}</Empty> : (
            <>
              <div className="toolbar" role="group" aria-label="Runs shown">
                <label><input type="checkbox" checked={state.show === "short"} onChange={(e) => set({ show: e.target.checked ? "short" : "" })} /> Only runs short of a cap</label>
                <span className="muted">{int(short.length)} of {int(data.runs.length)} runs are short of a cap</span>
              </div>
              {!rows.length ? <Empty>No scheduled run is known to be short of a cap.</Empty> : (
                <div className="table-wrap"><table>
                  <thead><tr><th>When</th><th>Job</th><th>Expected (basis)</th><th>Short of</th></tr></thead>
                  <tbody>{rows.map((r) => <RunRow key={`${r.unit}:${r.at}`} run={r} />)}</tbody>
                </table></div>
              )}
            </>
          )}
        </>
      )}
    </Card>
  );
}

export function ForecastPage() {
  const { data, error } = useApi("/audit/usage/burn.json", undefined, { poll: 60_000 });
  return (
    <div className="usage">
      <PageHead title="Forecast" sub={data && `Claude spend to the ${day(data.month.resets)} reset · ${data.month.days_left} days left · updated ${builtAt(data.generated_at)}`} />
      <Grid>
        <Card title="Month burn against the cap" hint="Cumulative spend, projected at the recurring burn of the last 7 days (evals and baseline sweeps excluded).">
          {!data ? <Waiting error={error} /> : <><StaleNote error={error} /><BurnChart data={data} /></>}
        </Card>
        <Scheduled />
      </Grid>
    </div>
  );
}
