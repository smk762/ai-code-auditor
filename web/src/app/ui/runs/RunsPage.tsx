"use client";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Empty, PageHead, Pick, RunStatus, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, duration, int, when } from "@/lib/format";
import { runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { RunDetail } from "./RunDetail";

const FILTERS = { pipeline: "", status: "", limit: "100", offset: "0" };

export function RunsPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const limit = Math.min(500, Math.max(1, Number(f.limit) || 100));
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/runs.json", { query: { pipeline: f.pipeline, status: f.status, limit, offset } }, { poll: 30_000 });
  const panel = useListPanel("runs", data?.runs.map((r) => r.run_id), runUrl);
  // a changed filter starts again at the first page
  const filter = (patch: Partial<typeof FILTERS>) => set({ ...patch, offset: "" });

  return (
    <>
      <PageHead title="Audit runs" sub={data ? `${int(data.total)} run${data.total === 1 ? "" : "s"} · newest first` : undefined} />
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <Pick label="Pipeline" value={f.pipeline} onChange={(v) => filter({ pipeline: v })} options={data?.pipelines ?? {}} />
          <Pick label="Status" value={f.status} onChange={(v) => filter({ status: v })} options={data?.statuses ?? {}} />
          <Pick label="Show" value={f.limit} onChange={(v) => filter({ limit: v })} options={{ 50: null, 100: null, 200: null }} all={null} />
        </div>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.runs.length ? <Empty>No runs match these filters.</Empty> : (
          <div className="table-wrap">
            <table className="rows">
              <thead><tr>
                <th>Started</th><th>Pipeline</th><th>Status</th><th className="num">Duration</th><th className="num">Repos</th>
                <th className="num">Findings</th><th className="num">Violations</th><th>Run</th>
              </tr></thead>
              <tbody>
                {data.runs.map((r) => (
                  <tr key={r.run_id} {...rowProps(panel, r.run_id)}>
                    <td title={r.started_at ?? ""}>{when(r.started_at)} <span className="muted">· {ago(r.started_at)}</span></td>
                    <td>{r.pipeline}</td>
                    <td><RunStatus value={r.status} /></td>
                    <td className="num">{duration(r.duration_ms)}</td>
                    <td className="num">{int(r.scanned_repos.length)}</td>
                    <td className="num">
                      {int(r.findings_stored)}
                      {!!r.findings && r.findings !== r.findings_stored && <span className="muted" title="counted by the pipeline"> / {int(r.findings)}</span>}
                    </td>
                    <td className="num">{int(r.violations)}</td>
                    <td><RowLink panel={panel} id={r.run_id} className="mono">{r.run_id}</RowLink></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {data && <Pager offset={offset} limit={limit} total={data.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
      <SidePanel panel={panel} label="Run">{(id) => <RunDetail id={id} compact />}</SidePanel>
    </>
  );
}
