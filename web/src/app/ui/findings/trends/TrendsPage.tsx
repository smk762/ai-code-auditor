"use client";
import "../findings.css";
import type { ChartConfiguration, Plugin } from "chart.js";
import { useCallback, useMemo } from "react";
import { AppLink } from "@/components/AppLink";
import { Chart } from "@/components/Chart";
import { Card, Delta, Empty, InfoTip, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { useApi } from "@/lib/api";
import { ago, int, plural, SEVERITIES, when } from "@/lib/format";
import { useKept } from "@/lib/kept";
import { findingsUrl, NOT_WONTFIX, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { css, neutral, series as seriesToken, severity as severityToken, type Token, token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { PackBar } from "../parts";
import { FindingFlow } from "./FindingFlow";
import { Wontfix } from "./Wontfix";
import { change, leftToDo, packWork, type Point, series } from "./series";

const FILTERS = { run_id: "", repo: "", by: "" };
const BY = { severity: "Severity", repo: "Repo" } as const;
type By = keyof typeof BY;
const day = (iso: string | null) => (iso ? new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" }) : "—");
const signed = (n: number) => (n > 0 ? `+${int(n)}` : n < 0 ? `−${int(-n)}` : "±0");
const sum = (o: Record<string, number> | undefined) => Object.values(o ?? {}).reduce((a, b) => a + b, 0);

/** One part of every column: a severity, or a repo. */
type Layer = { key: string; label: string; colour: Token; of: (p: Point) => number };

const SEVERITY_LAYERS: Layer[] = SEVERITIES.map((s) => ({ key: s, label: s.toLowerCase(), colour: severityToken(s), of: (p) => p.sev[s] ?? 0 }));

/** A layer per repo, each with its own colour whatever the others hold: the ones with the most findings in the
 *  newest run, and past seven the rest as one grey "other repos". */
function repoLayers(repos: string[], points: Point[]): Layer[] {
  const last = points.at(-1);
  const ranked = [...repos].sort((a, b) => sum(last?.by_repo[b]) - sum(last?.by_repo[a]) || a.localeCompare(b));
  const named = ranked.length > 8 ? ranked.slice(0, 7) : ranked, rest = ranked.slice(named.length);
  return [
    ...named.map((r, i): Layer => ({ key: r, label: r, colour: seriesToken(i), of: (p) => sum(p.by_repo[r]) })),
    ...(rest.length ? [{ key: "other", label: `other repos (${rest.length})`, colour: neutral(), of: (p: Point) => rest.reduce((a, r) => a + sum(p.by_repo[r]), 0) }] : []),
  ];
}

/** The colour under diagonal lines of the surface. */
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

/** Above each column: its total, where there is room, and always on the last one; and a hollow diamond over a run
 *  that didn't review every file, so its dip isn't read as a fix. */
const totals = (points: Point[]): Plugin => ({
  id: "totals",
  afterDatasetsDraw(chart) {
    const { ctx, scales: { x, y } } = chart;
    if (!x || !y) return;
    const roomy = x.width / points.length >= 34;
    ctx.save();
    ctx.fillStyle = ctx.strokeStyle = token("--text-secondary");
    ctx.textAlign = "center";
    ctx.font = `600 11px ${getComputedStyle(document.body).fontFamily}`;
    points.forEach((p, i) => {
      const cx = x.getPixelForValue(i), top = y.getPixelForValue(p.total);
      const said = !!p.total && (roomy || i === points.length - 1);
      if (said) ctx.fillText(int(p.total), cx, top - 5);
      if (p.blind) {
        const cy = top - (said ? 24 : 10);
        ctx.lineWidth = 1.5;
        ctx.beginPath(); ctx.moveTo(cx, cy - 5); ctx.lineTo(cx + 5, cy); ctx.lineTo(cx, cy + 5); ctx.lineTo(cx - 5, cy); ctx.closePath(); ctx.stroke();
      }
    });
    ctx.restore();
  },
});

function chartOf(points: Point[], layers: Layer[], resolved: Record<string, number>, open: (p: Point) => void): ChartConfiguration {
  const surface = token("--surface-1");
  const last = points.length - 1;
  // Of the last column only, the part of each severity an agent has already resolved is a hatched segment of its own.
  const done = (l: Layer, i: number) => { const p = points[i]; return p && i === last ? Math.min(l.of(p), resolved[l.key] ?? 0) : 0; };
  const edge = { borderColor: surface, borderWidth: { top: 2 }, borderSkipped: false as const, maxBarThickness: 44, stack: "runs" };
  const datasets = layers.flatMap((l) => {
    const color = token(l.colour);
    const parts = [{ ...edge, label: l.label, data: points.map((p, i) => l.of(p) - done(l, i)), backgroundColor: color as string | CanvasPattern }];
    if (done(l, last)) parts.push({ ...edge, label: `${l.label} resolved`, data: points.map((_, i) => done(l, i)), backgroundColor: hatched(color, surface) });
    return parts;
  });
  const layerOf = (label: string | undefined) => layers.find((l) => l.label === label);
  return {
    type: "bar",
    data: { labels: points.map((p) => day(p.started_at)), datasets },
    plugins: [totals(points)],
    options: {
      layout: { padding: { top: points.some((p) => p.blind) ? 34 : 18 } },
      interaction: { mode: "index", intersect: false },
      onClick: (_, hits) => { const p = points[hits[0]?.index ?? -1]; if (p) open(p); },
      onHover: (e, hits) => { const el = e.native?.target as HTMLElement | undefined; if (el) el.style.cursor = hits.length ? "pointer" : ""; },
      scales: { x: { stacked: true, grid: { display: false }, ticks: { maxRotation: 0 } }, y: { stacked: true, beginAtZero: true, border: { display: false }, ticks: { precision: 0, maxTicksLimit: 6 } } },
      plugins: {
        legend: { display: false },
        tooltip: {
          filter: (item) => !item.dataset.label?.endsWith(" resolved") && !!layerOf(item.dataset.label)?.of(points[item.dataIndex] as Point),
          callbacks: {
            title: (items) => { const p = points[items[0]?.dataIndex ?? -1]; return p ? [when(p.started_at), p.run_id] : ""; },
            label: (item) => {
              const l = layerOf(item.dataset.label), p = points[item.dataIndex], q = points[item.dataIndex - 1];
              if (!l || !p) return "";
              const n = l.of(p), d = q ? n - l.of(q) : 0;
              return ` ${l.label}: ${int(n)}${d ? ` (${signed(d)})` : ""}`;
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

type Row = { p: Point; q: Point | undefined };

export function TrendsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const answer = useApi("/audit/findings/trends.json", { query: { run_id: f.run_id } });
  const data = useKept(answer);
  const points = useMemo(() => series(data?.history ?? [], f.repo), [data, f.repo]);
  const work = useMemo(() => packWork(data?.pack_matrix ?? {}, f.repo), [data, f.repo]);
  const repos = useMemo(() => [...new Set((data?.history ?? []).flatMap((p) => Object.keys(p.by_repo)))].sort(), [data]);
  // One repo's columns have nothing to split by repo.
  const by: By = f.by === "repo" && !f.repo ? "repo" : "severity";
  const layers = useMemo(() => (by === "repo" ? repoLayers(repos, points) : SEVERITY_LAYERS), [by, repos, points]);
  const listUrl = useCallback((p: Point) => findingsUrl({ run_id: p.run_id, pack_status: NOT_WONTFIX, ...(f.repo ? { repo: f.repo } : {}) }), [f.repo]);
  const make = useCallback(() => chartOf(points, layers, by === "severity" ? work.resolved : {}, (p) => { window.location.assign(listUrl(p)); }),
    [points, layers, by, work, listUrl]);
  if (!data) return <><PageHead title="Findings over time" /><Waiting error={answer.error} /></>;

  const last = points.at(-1), before = points.at(-2);
  const s = work.status;
  const todo = leftToDo(s, last?.total ?? 0);
  const closed = Object.entries(todo.closed).filter(([, n]) => n).map(([k, n]) => `${int(n)} ${k}`);
  const scope = f.repo || "all repos";
  const partial = points.some((p) => p.blind);
  const columns: Column<Row>[] = [
    { key: "when", label: "When", value: ({ p }) => p.started_at, render: ({ p }) => <span className="nowrap"><AppLink href={listUrl(p)}>{when(p.started_at)}</AppLink></span> },
    ...layers.map((l): Column<Row> => ({ key: l.key, label: l.label, num: true, value: ({ p }) => l.of(p) })),
    { key: "total", label: "Total", num: true, value: ({ p }) => p.total, render: ({ p }) => <b>{int(p.total)}</b> },
    { key: "change", label: "Change", num: true, info: "Against the run before, without the repos this run counts for the first time: scanning more repos isn't findings appearing.",
      value: ({ p, q }) => (q ? change(p, q) : null), render: ({ p, q }) => (q ? <Delta n={change(p, q)} /> : "—") },
    { key: "first_scan", label: "From first scans", num: true, info: "Findings of repos this run counts for the first time in the runs shown: more scanned, not more found.", value: ({ p, q }) => (q ? p.added : 0),
      render: ({ p, q }) => (q && p.fresh.length ? <span className="nowrap" title={p.fresh.join(", ")}>+{int(p.added)} from {plural(p.fresh.length, "repo")}</span> : "—") },
    { key: "not_reviewed", label: "Files not reviewed", num: true, term: "not_reviewed", value: ({ p }) => p.blind,
      render: ({ p }) => (p.blind ? int(p.blind) : "—") },
    { key: "scanned", label: "Repos scanned", num: true, info: "How many repos this run scanned. After each run every repo counts with its latest audit, so the others keep their last numbers.",
      value: ({ p }) => p.scanned_repos.filter((r) => !f.repo || r === f.repo).length },
    { key: "run", label: "Run", value: ({ p }) => p.run_id, render: ({ p }) => <a className="mono" href={runUrl(p.run_id)}>{p.run_id}</a> },
  ];
  return (
    <div className="findings">
      <PageHead title="Findings over time" sub={data.run && <>up to <a className="mono" href={runUrl(data.run.run_id)}>{data.run.run_id}</a> · {ago(data.run.started_at)}</>}>
        <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo })} options={Object.fromEntries(repos.map((r) => [r, null]))} />
      </PageHead>
      <StaleNote error={answer.error} />
      {!last ? <Empty>No history yet.</Empty> : (
        <Card title={`Open findings · ${scope}`}
          info={<>After each run every repo counts with its latest audit, so a run that scanned one repo moves only that repo. A finding whose pack is closed as wontfix today is left out of every column, whenever that was decided; the table below lists them with the reason. The number above the columns also leaves out the last column&apos;s findings whose pack is already resolved or obsolete. Click a column to open that run&apos;s findings.</>}>
          <div className="headline">
            <span className="big">{int(todo.left)}</span>
            <span>left to do <span className="muted">of {int(last.total)} reported{!!closed.length && ` (${closed.join(", ")})`}</span></span>
            {before && <span><span className="muted">reported: </span><Delta n={change(last, before)} /> <span className="muted">since the previous run ({when(before.started_at)}){!!last.fresh.length && ", in repos it also scanned · "}</span><Added p={last} /></span>}
            {!f.repo && (
              <div className="filters" role="group" aria-label="Stack by">
                {(Object.keys(BY) as By[]).map((k) => <button key={k} type="button" aria-pressed={by === k} onClick={() => set({ by: k === "severity" ? "" : k })}>{BY[k]}</button>)}
              </div>
            )}
          </div>
          <Chart make={make} height={280} label={`Findings per run for ${scope}, by ${by}: ${points.map((p) => int(p.total)).join(", ")}. The same numbers are in the table behind “View data”.`} />
          <div className="legend">
            {layers.map((l) => <span key={l.key}><i style={{ background: css(l.colour) }} />{l.label}</span>)}
            {by === "severity" && !!sum(work.resolved) && (
              <span><i className="hatch" />resolved, waiting for a rescan
                <InfoTip label="About hatching">Findings of the last column whose pack an agent has resolved. They leave the count once the next scan of <span className="mono">dev</span> no longer reports them.</InfoTip></span>
            )}
            {partial && <span><i className="diamond" />partial scan<InfoTip term="partial_scan" /></span>}
          </div>
          <div className="chart-foot">
            <div>Click a column to open that run&apos;s findings.</div>
            <ViewData id="runs" title="Run by run" columns={columns} rows={points.map((p, i) => ({ p, q: points[i - 1] })).reverse()} keyOf={({ p }) => p.run_id}
              note={`${scope}, without wontfix, the newest run first`} />
          </div>
          <PackBar counts={{ ...s, wontfix: 0 }} of="the last column's findings, without wontfix" />
        </Card>
      )}
      <Wontfix runId={f.run_id} repo={f.repo} />
      <FindingFlow />
    </div>
  );
}
