"use client";
import "../findings.css";
import type { ChartConfiguration, Plugin } from "chart.js";
import { useCallback, useMemo } from "react";
import { AppLink } from "@/components/AppLink";
import { Chart, token } from "@/components/Chart";
import { Card, Delta, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int, plural, SEVERITIES, when } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { findingsUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { FindingFlow } from "./FindingFlow";
import { change, packWork, type Point, series } from "./series";

const FILTERS = { run_id: "", repo: "" };
const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "—");
const signed = (n: number) => (n > 0 ? `+${int(n)}` : n < 0 ? `−${int(-n)}` : "±0");

/** The severity's colour under diagonal lines of the surface. */
function hatched(color: string, gap: string): CanvasPattern | string {
  const tile = document.createElement("canvas");
  tile.width = tile.height = 6;
  const c = tile.getContext("2d");
  if (!c) return color;
  c.fillStyle = color;
  c.fillRect(0, 0, 6, 6);
  c.strokeStyle = gap;
  c.lineWidth = 1.6;
  c.beginPath();
  for (const x of [-3, 3, 9]) { c.moveTo(x - 1, 7); c.lineTo(x + 7, -1); }
  c.stroke();
  return c.createPattern(tile, "repeat") ?? color;
}

/** Each column's total above it, where there is room, and always on the last one. */
const totals = (points: Point[]): Plugin => ({
  id: "totals",
  afterDatasetsDraw(chart) {
    const { ctx, scales: { x, y } } = chart;
    if (!x || !y) return;
    const roomy = x.width / points.length >= 34;
    ctx.save();
    ctx.fillStyle = token("--text-secondary");
    ctx.textAlign = "center";
    ctx.font = `600 11px ${getComputedStyle(document.body).fontFamily}`;
    points.forEach((p, i) => { if (p.total && (roomy || i === points.length - 1)) ctx.fillText(int(p.total), x.getPixelForValue(i), y.getPixelForValue(p.total) - 5); });
    ctx.restore();
  },
});

function chartOf(points: Point[], resolved: Record<string, number>, open: (p: Point) => void): ChartConfiguration {
  const surface = token("--surface-1");
  const last = points.length - 1;
  // Of the last run only, the part of each severity an agent has already resolved is a hatched segment of its own.
  const done = (s: string, i: number) => (i === last ? Math.min(points[i]?.sev[s] ?? 0, resolved[s] ?? 0) : 0);
  const edge = { borderColor: surface, borderWidth: { top: 2 }, borderSkipped: false as const, maxBarThickness: 44, stack: "runs" };
  const datasets = SEVERITIES.flatMap((s) => {
    const color = token(`--sev-${s.toLowerCase()}`);
    const parts = [{ ...edge, label: s as string, data: points.map((p, i) => (p.sev[s] ?? 0) - done(s, i)), backgroundColor: color as string | CanvasPattern }];
    if (done(s, last)) parts.push({ ...edge, label: `${s} resolved`, data: points.map((_, i) => done(s, i)), backgroundColor: hatched(color, surface) });
    return parts;
  });
  return {
    type: "bar",
    data: { labels: points.map((p) => day(p.started_at)), datasets },
    plugins: [totals(points)],
    options: {
      layout: { padding: { top: 18 } },
      interaction: { mode: "index", intersect: false },
      onClick: (_, hits) => { const p = points[hits[0]?.index ?? -1]; if (p) open(p); },
      scales: { x: { stacked: true, grid: { display: false } }, y: { stacked: true, beginAtZero: true, ticks: { precision: 0 } } },
      plugins: {
        legend: { display: false },
        tooltip: {
          filter: (item) => !item.dataset.label?.endsWith(" resolved"),
          callbacks: {
            title: (items) => { const p = points[items[0]?.dataIndex ?? -1]; return p ? [when(p.started_at), p.run_id] : ""; },
            label: (item) => {
              const s = item.dataset.label ?? "", p = points[item.dataIndex], q = points[item.dataIndex - 1];
              const n = p?.sev[s] ?? 0, d = q ? n - (q.sev[s] ?? 0) : 0;
              return ` ${s.toLowerCase()}: ${int(n)}${d ? ` (${signed(d)})` : ""}`;
            },
            footer: (items) => {
              const i = items[0]?.dataIndex ?? -1, p = points[i], q = points[i - 1];
              if (!p) return "";
              const all = Object.values(resolved).reduce((a, b) => a + b, 0);
              return [
                `total: ${int(p.total)}${q ? ` (${signed(change(p, q))})` : ""}`,
                ...(q && p.fresh.length ? [`+${int(p.added)} from ${plural(p.fresh.length, "repo")} scanned for the first time`] : []),
                ...(p.blind ? [`partial: ${plural(p.blind, "file")} not reviewed`] : []),
                ...(i === last && all ? [`${int(all)} resolved by agents, waiting for a rescan`] : []),
                `${plural(p.scanned_repos.length, "repo")} scanned in this run`,
              ];
            },
          },
        },
      },
    },
  };
}

const Added = ({ p }: { p: Point }) => (p.fresh.length
  ? <span className="muted" title={p.fresh.join(", ")}>+{int(p.added)} from {plural(p.fresh.length, "repo")} scanned for the first time</span> : null);

export function TrendsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const answer = useApi("/audit/findings/trends.json", { query: { run_id: f.run_id } });
  const data = useKept(answer);
  const points = useMemo(() => series(data?.history ?? [], f.repo), [data, f.repo]);
  const work = useMemo(() => packWork(data?.pack_matrix ?? {}, f.repo), [data, f.repo]);
  const listUrl = useCallback((p: Point) => findingsUrl({ run_id: p.run_id, ...(f.repo ? { repo: f.repo } : {}) }), [f.repo]);
  const make = useCallback(() => chartOf(points, work.resolved, (p) => { window.location.assign(listUrl(p)); }), [points, work, listUrl]);
  if (!data) return <><PageHead title="Findings over time" /><Waiting error={answer.error} /></>;

  const repos = [...new Set(data.history.flatMap((p) => Object.keys(p.by_repo)))].sort();
  const last = points.at(-1), before = points.at(-2);
  const s = work.status;
  const inHand = (s.claimed ?? 0) + (s.in_progress ?? 0), active = (s.open ?? 0) + inHand;
  const scope = f.repo || "all repos";
  return (
    <div className="findings">
      <PageHead title="Findings over time" sub={data.run && <>up to <a className="mono" href={runUrl(data.run.run_id)}>{data.run.run_id}</a> · {ago(data.run.started_at)}</>}>
        <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo })} options={Object.fromEntries(repos.map((r) => [r, null]))} />
      </PageHead>
      <StaleNote error={answer.error} />
      {!last ? <Empty>No history yet.</Empty> : (
        <>
          <Card title={`Open findings · ${scope}`}>
            <div className="headline">
              <span className="big">{int(last.total)}</span>
              {before && <span><Delta n={change(last, before)} /> <span className="muted">since the previous run ({when(before.started_at)}){!!last.fresh.length && ", in repos it also scanned · "}</span><Added p={last} /></span>}
            </div>
            <p className="muted">{[
              s.resolved && `${int(s.resolved)} resolved by agents, waiting for a rescan`,
              active && `${int(active)} open or being worked on${inHand ? ` (${int(inHand)} claimed or in progress)` : ""}`,
              s.unverified && `${int(s.unverified)} fixed but unverified (no test proves the fix)`,
              s.wontfix && `${int(s.wontfix)} wontfix`,
            ].filter(Boolean).join(" · ")}</p>
            <Chart make={make} height={280} label={`Findings per run for ${scope}, by severity: ${points.map((p) => int(p.total)).join(", ")}`} />
            <div className="legend">
              {SEVERITIES.map((x) => <span key={x}><i style={{ background: `var(--sev-${x.toLowerCase()})` }} />{x.toLowerCase()}</span>)}
              {!!s.resolved && <span><i className="hatch" />resolved, waiting for a rescan</span>}
            </div>
            <p className="hint">
              After each run every repo counts with its latest audit, so a run that scanned one repo moves only that repo.
              Hatching marks findings whose pack an agent has resolved: they leave the count once the next scan of{" "}
              <span className="mono">dev</span> no longer reports them. Click a column to open that run&apos;s findings.
            </p>
          </Card>
          <Card title="Run by run">
            <div className="table-wrap"><table>
              <thead><tr><th>When</th>{SEVERITIES.map((x) => <th key={x} className="num">{x.toLowerCase()}</th>)}<th className="num">Total</th><th className="num">Change</th><th>Run</th></tr></thead>
              <tbody>{points.map((p, i) => ({ p, q: points[i - 1] })).reverse().map(({ p, q }) => (
                <tr key={p.run_id}>
                  <td><AppLink href={listUrl(p)}>{when(p.started_at)}</AppLink></td>
                  {SEVERITIES.map((x) => <td key={x} className="num">{int(p.sev[x])}</td>)}
                  <td className="num"><b>{int(p.total)}</b></td>
                  <td className="num">{q ? <Delta n={change(p, q)} /> : "—"}{q && !!p.fresh.length && <div><Added p={p} /></div>}
                    {!!p.blind && <div className="muted" title="Over budget, or not in the cache: findings there are missing, not fixed">partial: {plural(p.blind, "file")} not reviewed</div>}</td>
                  <td><a className="mono" href={runUrl(p.run_id)}>{p.run_id}</a></td>
                </tr>
              ))}</tbody>
            </table></div>
          </Card>
        </>
      )}
      <FindingFlow />
    </div>
  );
}
