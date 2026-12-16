"use client";
import type { ChartConfiguration } from "chart.js";
import { useCallback } from "react";
import { Chart, token } from "@/components/Chart";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Card, Delta, Empty, Grid, Kpi, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, when } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { PackPanel, PackStatus, place, PrLink } from "../packs";
import { RepoPick, RepoTable, useRepo } from "../repo";
import { backlogChange, day, openOf, OUTCOMES, recent, totalOf } from "./trend";
import "../work.css";

type History = Json<"/audit/work/history.json">;
const CLOSED = "resolved,wontfix,duplicate,obsolete";
const FILTERS = { outcome: "", offset: "0" };
const LIMIT = 50;

export function HistoryPage() {
  const [repo, choose] = useRepo();
  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/work/history.json", { query: { repo } });
  const list = useApi("/audit/work/queue.json", { query: { repo, show: f.outcome || CLOSED, sort: "updated", limit: LIMIT, offset } }, { skip: !repo });
  const panel = useListPanel("work-history", list.data?.rows.map((r) => r.id), packUrl);
  const pickRepo = (r: string) => { panel.close(); set({ outcome: "", offset: "" }); choose(r); };

  return (
    <div className="work-page">
      <PageHead title="Work history" sub={data?.trend_at ? `Trend counted ${ago(data.trend_at)}, once a night` : undefined}>
        <div className="toolbar"><RepoPick repos={data?.repos ?? []} value={repo} onChange={pickRepo} /></div>
      </PageHead>
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section>
        : !repo ? <section className="card">{data.repos.length ? <RepoTable repos={data.repos} onChange={pickRepo} /> : <Empty>No packs yet: the nightly audit writes them.</Empty>}</section>
          : <Trend data={data} />}
      {repo && (
        <Grid>
          <Card title="Closed packs" hint="Last moved first.">
            <div className="toolbar" role="group" aria-label="Filters">
              <Pick label="Outcome" value={f.outcome} onChange={(outcome) => set({ outcome, offset: "" })}
                options={Object.fromEntries(CLOSED.split(",").map((g) => [g, list.data?.counts[g as "resolved"] ?? null]))} />
            </div>
            {list.data && <StaleNote error={list.error} />}
            {!list.data ? <Waiting error={list.error} /> : !list.data.rows.length ? <Empty>No closed packs{f.outcome ? " with this outcome" : ""}.</Empty> : (
              <div className="table-wrap"><table className="rows">
                <thead><tr><th>Moved</th><th>Outcome</th><th>Pack</th><th>Severity</th><th>Kind</th><th>Location</th></tr></thead>
                <tbody>
                  {list.data.rows.map((r) => (
                    <tr key={r.id} {...rowProps(panel, r.id)}>
                      <td className="nowrap muted" title={when(r.status_updated_at)}>{ago(r.status_updated_at)}</td>
                      <td className="nowrap">{r.group === "duplicate" ? <span className="muted">duplicate</span> : <PackStatus value={r.status} />}<PrLink url={r.draft_pr_url} /></td>
                      <td className="title"><RowLink panel={panel} id={r.id}>{r.title}</RowLink><div className="muted mono">{r.id}</div></td>
                      <td>{r.severity ? <Severity value={r.severity} /> : <span className="muted">—</span>}</td>
                      <td>{r.kind_label}</td>
                      <td className="mono loc">{place(r)}</td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
            )}
            {list.data && <Pager offset={offset} limit={LIMIT} total={list.data.total} go={(o) => { panel.close(); set({ offset: String(o) }); }} />}
          </Card>
        </Grid>
      )}
      {repo && <SidePanel panel={panel} label="Pack">{(id) => <PackPanel id={id} />}</SidePanel>}
    </div>
  );
}

function Trend({ data }: { data: History }) {
  const { closed, backlog, repo } = data;
  const four = recent(closed, 4);
  const change = backlogChange(backlog, 28);
  const now = backlog.at(-1);

  const bars = useCallback((): ChartConfiguration => ({
    type: "bar",
    data: {
      labels: closed.map((w) => day(w.week)),
      datasets: OUTCOMES.map(([o, color]) => ({ label: o, data: closed.map((w) => w[o]), backgroundColor: token(color), maxBarThickness: 28 })),
    },
    options: {
      interaction: { mode: "index", intersect: false },
      scales: { x: { stacked: true, grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 14 } }, y: { stacked: true, beginAtZero: true, ticks: { precision: 0 } } },
      plugins: {
        legend: { position: "bottom", labels: { boxWidth: 10, boxHeight: 10 } },
        tooltip: { callbacks: { title: (i) => `Week of ${i[0]?.label ?? ""}`, footer: (i) => `total: ${int(i.reduce((a, x) => a + (x.parsed.y ?? 0), 0))}` } },
      },
    },
  }), [closed]);
  const line = useCallback((): ChartConfiguration => ({
    type: "line",
    data: {
      labels: backlog.map((n) => day(n.date)),
      datasets: [{ label: "open", data: backlog.map(openOf), borderColor: token("--series-7"), backgroundColor: token("--series-7"), borderWidth: 2, pointRadius: 2 }],
    },
    options: {
      interaction: { mode: "index", intersect: false },
      scales: { x: { grid: { display: false }, ticks: { maxRotation: 0, autoSkipPadding: 14 } }, y: { beginAtZero: true, ticks: { precision: 0 } } },
      plugins: {
        legend: { display: false },
        tooltip: { callbacks: { afterBody: (i) => {
          const n = backlog[i[0]?.dataIndex ?? -1];
          return n ? [`to do: ${int(n.todo)}`, `in flight: ${int(n.in_flight)}`, `unverified: ${int(n.unverified)}`] : [];
        } } },
      },
    },
  }), [backlog]);

  return (
    <>
      <Grid label="Headline numbers">
        <Kpi span={4} label="Resolved, last 4 weeks" value={int(four.resolved)} note="closed with a fix" />
        <Kpi span={4} label="Dismissed, last 4 weeks" value={int(four.wontfix + four.obsolete)} note="wontfix or obsolete" />
        <Kpi span={4} label="Open at the last count" value={now ? int(openOf(now)) : "—"}
          note={change ? <><Delta n={change.by} /> since {day(change.since)}</> : "to do, in flight and unverified"} />
      </Grid>
      <Grid>
        <Card span={7} title="Closed per week" hint="Packs that moved to resolved, wontfix or obsolete, by the week they moved.">
          {!closed.length ? <Empty>No closures recorded yet: the trend is written by the nightly trust refresh.</Empty> : (
            <>
              <Chart make={bars} label={`Packs closed per week in ${repo}, by outcome`} />
              <details className="tbl"><summary>Show as table</summary><div className="table-wrap"><table>
                <thead><tr><th>Week of</th>{OUTCOMES.map(([o]) => <th key={o} className="num">{o}</th>)}<th className="num">Total</th></tr></thead>
                <tbody>{closed.toReversed().map((w) => <tr key={w.week}><td>{day(w.week)}</td>{OUTCOMES.map(([o]) => <td key={o} className="num">{int(w[o])}</td>)}<td className="num"><b>{int(totalOf(w))}</b></td></tr>)}</tbody>
              </table></div></details>
            </>
          )}
        </Card>
        <Card span={5} title="Open work over time" hint="To do, in flight and unverified, counted each night.">
          {backlog.length < 2 ? (
            <Empty>{backlog[0] ? `Counting since ${day(backlog[0].date)}: the line starts after the second night.` : "Counted each night from the next trust refresh."} Packs
              never touched carry no date they were opened, so earlier nights aren&apos;t reconstructed.</Empty>
          ) : <Chart make={line} label={`Open packs per night in ${repo}`} />}
          {!!backlog.length && (
            <details className="tbl"><summary>Show as table</summary><div className="table-wrap"><table>
              <thead><tr><th>Night</th><th className="num">To do</th><th className="num">In flight</th><th className="num">Unverified</th><th className="num">Open</th></tr></thead>
              <tbody>{backlog.toReversed().map((n) => <tr key={n.date}><td>{day(n.date)}</td><td className="num">{int(n.todo)}</td><td className="num">{int(n.in_flight)}</td><td className="num">{int(n.unverified)}</td><td className="num"><b>{int(openOf(n))}</b></td></tr>)}</tbody>
            </table></div></details>
          )}
        </Card>
      </Grid>
    </>
  );
}
