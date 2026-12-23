"use client";
import "./runs.css";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Dot } from "@/components/marks";
import { Pager } from "@/components/Pager";
import { Empty, Grid, PageHead, Pick, RunStatus, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, duration, int, when, words } from "@/lib/format";
import { runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import type { Column } from "@/lib/table";
import { pipelineToken, runSeries } from "./charts";
import { RunDetail } from "./RunDetail";

type Run = Json<"/audit/runs.json">["runs"][number];
const FILTERS = { pipeline: "", status: "", limit: "100", offset: "0" };
/** A run stopped at its time cap did not finish either: it is a cross too, never a point on the line. */
const FAILED = ["failed", "timed_out"];
/** A run still going has stored only part of its findings: it is in the list and the data, and on no line. */
const GOING = ["pending", "running"];
const minutes = (m: number) => `${int(m)} min`;

const RUN: Column<Run>[] = [
  { key: "started_at", label: "Started", render: (r) => when(r.started_at) },
  { key: "pipeline", label: "Pipeline", term: "pipeline" },
  { key: "status", label: "Status" },
  { key: "duration_s", label: "Duration (s)", num: true, value: (r) => (r.duration_ms == null ? null : Math.round(r.duration_ms / 1000)), render: (r) => duration(r.duration_ms) },
  { key: "repos", label: "Repos", num: true, value: (r) => r.scanned_repos.length },
  { key: "findings_stored", label: "Findings stored", num: true, term: "findings_stored" },
  { key: "findings", label: "Findings counted", num: true, info: "What the pipeline itself counted as it ended." },
  { key: "violations", label: "Violations", num: true, term: "violation" },
  { key: "run_id", label: "Run" },
];

/** The list on screen: fewer columns than the data behind the charts, and a link in each row. */
const listColumns = (panel: ListPanel): Column<Run>[] => [
  { key: "started_at", label: "Started", render: (r) => <span title={r.started_at ?? ""}>{when(r.started_at)} <span className="muted">· {ago(r.started_at)}</span></span> },
  { key: "pipeline", label: "Pipeline", term: "pipeline" },
  { key: "status", label: "Status", value: (r) => words(r.status), render: (r) => <RunStatus value={r.status} /> },
  { key: "duration_ms", label: "Duration", num: true, render: (r) => duration(r.duration_ms) },
  { key: "repos", label: "Repos", num: true, value: (r) => r.scanned_repos.length, render: (r) => int(r.scanned_repos.length) },
  { key: "findings_stored", label: "Findings", num: true, term: "findings_stored", render: (r) => (
    <>
      {int(r.findings_stored)}
      {!!r.findings && r.findings !== r.findings_stored && <span className="muted" title="counted by the pipeline"> / {int(r.findings)}</span>}
    </>
  ) },
  { key: "violations", label: "Violations", num: true, term: "violation", render: (r) => int(r.violations) },
  { key: "run_id", label: "Run", render: (r) => <RowLink panel={panel} id={r.run_id} className="mono">{r.run_id}</RowLink> },
];

/** The loaded runs as two pictures. They show this page of the list and no more, and say so. */
function Trends({ runs, pipelines, total }: { runs: Run[]; pipelines: string[]; total: number }) {
  const timed = runs.filter((r) => r.started_at);
  const point = (r: Run, value: number | null) => ({ at: Date.parse(r.started_at ?? ""), pipeline: r.pipeline, failed: FAILED.includes(r.status), value: GOING.includes(r.status) ? null : value, name: r.run_id });
  const shown = [...new Set(timed.map((r) => r.pipeline))].sort();
  const failed = timed.filter((r) => FAILED.includes(r.status)).length;
  const scope = total > runs.length ? `Only the ${int(runs.length)} runs loaded on this page, of ${int(total)}` : `All ${int(runs.length)} runs that match`;
  const key = (
    <p className="run-key">
      {shown.map((p) => <span key={p}><Dot token={pipelineToken(p, pipelines)} />{p}</span>)}
      {!!failed && <span><b className="cross" aria-hidden="true">✕</b>failed run ({int(failed)})</span>}
    </p>
  );
  const data = (id: string) => ({ id, columns: RUN, rows: timed, keyOf: (r: Run) => r.run_id, note: `${scope}, newest first` });
  return (
    <Grid>
      <ChartCard span={8} title="Findings per run" term="findings_stored" hint={`${scope}. A run that failed or timed out is a cross, and its pipeline's line skips it; a run still going is not drawn.`}
        label={`Findings stored per run over time, one line per pipeline; ${int(failed)} failed runs are marked with a cross`} height={200}
        chart={runSeries({ points: timed.map((r) => point(r, r.findings_stored)), pipelines, format: (n) => `${int(n)} findings`, tick: int })}
        data={data("findings")}>{key}</ChartCard>
      <ChartCard span={4} title="Duration" hint="How long each of the same runs took." label="Duration per run over time, one line per pipeline" height={200}
        chart={runSeries({ points: timed.map((r) => point(r, r.duration_ms == null ? null : r.duration_ms / 60_000)), pipelines, format: (m) => duration(m * 60_000), tick: minutes })}
        data={data("durations")}>{key}</ChartCard>
    </Grid>
  );
}

export function RunsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const limit = Math.min(500, Math.max(1, Number(f.limit) || 100));
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/runs.json", { query: { pipeline: f.pipeline, status: f.status, limit, offset } }, { poll: 30_000 });
  const panel = useListPanel("runs", data?.runs.map((r) => r.run_id), runUrl);
  // a changed filter starts again at the first page
  const filter = (patch: Partial<typeof FILTERS>) => set({ ...patch, offset: "" });

  return (
    <div className="runs-page">
      <PageHead title="Audit runs" sub={data ? `${int(data.total)} run${data.total === 1 ? "" : "s"} · newest first` : undefined} />
      <div className="toolbar" role="group" aria-label="Filters">
        <Pick label="Pipeline" value={f.pipeline} onChange={(v) => filter({ pipeline: v })} options={data?.pipelines ?? {}} />
        <Pick label="Status" value={f.status} onChange={(v) => filter({ status: v })} options={data?.statuses ?? {}} />
        <Pick label="Show" value={f.limit} onChange={(v) => filter({ limit: v })} options={{ 50: null, 100: null, 200: null }} all={null} />
      </div>
      {!!data?.runs.length && <Trends runs={data.runs} pipelines={Object.keys(data.pipelines)} total={data.total} />}
      <section className="card">
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.runs.length ? <Empty>No runs match these filters.</Empty> : (
          <DataTable tableClass="rows" label="Runs" filter={false} columns={listColumns(panel)} rows={data.runs} keyOf={(r) => r.run_id} row={(r) => rowProps(panel, r.run_id)} order={panel.order} />
        )}
        {data && <Pager offset={offset} limit={limit} total={data.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
      <SidePanel panel={panel} label="Run">{(id) => <RunDetail id={id} compact />}</SidePanel>
    </div>
  );
}
