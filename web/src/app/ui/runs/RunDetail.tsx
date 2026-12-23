"use client";
import { useEffect, useRef } from "react";
import "./runs.css";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { type Part, SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Badge, Card, Delta, Empty, Grid, InfoTip, Kpi, RunStatus, Severity, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, duration, int, SEVERITIES, severityLevel, when, words } from "@/lib/format";
import { findingsUrl, findingUrl, runUrl } from "@/lib/links";
import { neutral, series, severity } from "@/lib/palette";
import type { Column } from "@/lib/table";

type Summary = Json<"/audit/runs/{run_id}/summary.json">;
type Finding = NonNullable<Summary["findings"]["delta"]>["new_findings"][number];
const ACTIVE = ["pending", "running"];

/** While a run is going its event stream says when something changed; the summary is read again at most every 3 s. */
function useLive(id: string, active: boolean, reload: () => Promise<void>) {
  const last = useRef(0);
  useEffect(() => {
    if (!active) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const refresh = (wait: number) => {
      clearTimeout(timer);
      timer = setTimeout(() => { last.current = Date.now(); void reload(); }, wait);
    };
    const stream = new EventSource(`/audit/runs/${encodeURIComponent(id)}/stream`);
    stream.addEventListener("snapshot", () => refresh(Math.max(0, 3000 - (Date.now() - last.current))));
    stream.addEventListener("terminal", () => { stream.close(); refresh(0); });
    return () => { clearTimeout(timer); stream.close(); };
  }, [id, active, reload]);
}

function Findings({ list, none }: { list: Finding[] | undefined; none: string }) {
  if (!list) return <Empty>No baseline run to compare with.</Empty>;
  if (!list.length) return <Empty>{none}</Empty>;
  return (
    <div className="table-wrap"><table><tbody>
      {list.map((f) => (
        <tr key={f.id}>
          <td><Severity value={f.severity} /></td>
          <td><a href={findingUrl(f.id)}>{f.title}</a><div className="muted mono">{f.repo} · {f.path}{f.line ? `:${f.line}` : ""}</div></td>
        </tr>
      ))}
    </tbody></table></div>
  );
}

/** One bar split by the time each stage took. Its own bar and not <StackBar>, which says its parts as counts: these
 *  are times, so each part's words ("scan 2m 30s") say one. */
function StageBar({ parts, ms }: { parts: Part[]; ms: Record<string, number> }) {
  const timed = parts.filter((p) => (ms[p.key] ?? 0) > 0);
  const total = timed.reduce((a, p) => a + (ms[p.key] ?? 0), 0);
  if (!total) return null;
  return (
    <div className="track" role="img" aria-label={timed.map((p) => `${p.label} ${duration(ms[p.key])}`).join(", ")}>
      {timed.map((p) => <div key={p.key} className="fill" title={`${p.label}: ${duration(ms[p.key])}`} style={{ width: `${((ms[p.key] ?? 0) / total) * 100}%`, background: `var(${p.color})` }} />)}
    </div>
  );
}

type RepoRow = { name: string; status: string; attempts: number | null; error: string };

/** Each repo's findings as one bar stacked by severity, most first. What went wrong in a repo stays in words under it. */
function Repos({ rows, byRepo, link }: { rows: RepoRow[]; byRepo: Summary["findings"]["by_repo"]; link: (repo: string) => string }) {
  const total = (name: string) => Object.values(byRepo[name] ?? {}).reduce((a, b) => a + b, 0);
  const sorted = [...rows].sort((a, b) => total(b.name) - total(a.name) || a.name.localeCompare(b.name));
  const columns: Column<RepoRow>[] = [
    { key: "name", label: "Repo", render: (r) => (total(r.name) ? <AppLink href={link(r.name)}>{r.name}</AppLink> : r.name) },
    { key: "status", label: "Status", render: (r) => (r.status ? <RunStatus value={r.status} /> : "—") },
    { key: "attempts", label: "Attempts", num: true, info: "How many times the run tried this repo." },
    ...SEVERITIES.map((s): Column<RepoRow> => ({ key: s, label: s.charAt(0) + s.slice(1).toLowerCase(), num: true, value: (r) => byRepo[r.name]?.[s] ?? 0 })),
    { key: "findings", label: "Findings", num: true, value: (r) => total(r.name) },
    { key: "error", label: "Error", wide: true, value: (r) => r.error || null },
  ];
  const trouble = sorted.filter((r) => r.error || (r.status && r.status !== "success" && r.status !== "completed"));
  const notes = !!trouble.length && (
    <ul className="run-notes">
      {trouble.map((r) => <li key={r.name}><b>{r.name}</b> <RunStatus value={r.status} />{r.attempts != null && ` after ${int(r.attempts)} ${r.attempts === 1 ? "attempt" : "attempts"}`}{r.error && <span className="err mono"> {r.error.slice(0, 300)}</span>}</li>)}
    </ul>
  );
  const hint = "Findings stored per repo, by severity. Status and attempts are behind “View data”.";
  if (!sorted.some((r) => total(r.name))) {
    return (
      <Card span={6} title="Per-repo results" hint="Status and attempts as recorded during the run.">
        {!rows.length ? <Empty>No per-repo rows recorded.</Empty> : <DataTable columns={columns.filter((c) => !(SEVERITIES as readonly string[]).includes(c.key))} rows={sorted} keyOf={(r) => r.name} />}
      </Card>
    );
  }
  return (
    <ChartCard span={6} title="Per-repo results" hint={hint} label="Findings per repo, stacked by severity"
      chart={stackedBars({ horizontal: true, labels: sorted.map((r) => r.name), format: int,
        series: SEVERITIES.map((s) => ({ label: s.charAt(0) + s.slice(1).toLowerCase(), colour: severity(s), values: sorted.map((r) => byRepo[r.name]?.[s] ?? 0) })) })}
      data={{ id: "repos", columns, rows: sorted, keyOf: (r) => r.name }}>{notes}</ChartCard>
  );
}

/** One run. `compact` is the side panel's version: the numbers and what changed, without the run's plumbing. */
export function RunDetail({ id, compact = false }: { id: string; compact?: boolean }) {
  const { data, error, reload } = useApi("/audit/runs/{run_id}/summary.json", { path: { run_id: id } }, { skip: !id });
  const active = !!data && ACTIVE.includes(data.run.status);
  useLive(id, active, reload);
  if (!data) return <Waiting error={error} />;

  const { run, findings, previous, repos } = data;
  const delta = findings.delta;
  const of = (extra: Record<string, string> = {}) => findingsUrl({ run_id: run.run_id, ...extra });
  const rows = repos.length ? repos.map((r) => ({ name: r.repo_name, status: r.status, attempts: r.attempts, error: r.error_message }))
    : run.scanned_repos.map((name) => ({ name, status: "", attempts: null, error: "" }));
  const stages = [...new Set([...Object.keys(run.stage_timings_ms), ...Object.keys(run.stage_status)])];
  const kpi = compact ? 6 : 3;
  const severityColumns: Column<(typeof SEVERITIES)[number]>[] = [
    { key: "severity", label: "Severity", value: (x) => x, first: "desc", sort: (x) => severityLevel(x), render: (x) => <Severity value={x} /> },
    { key: "count", label: "This run", num: true, value: (x) => findings.by_severity[x] ?? 0 },
    { key: "change", label: "Change", num: true, info: "Against the previous run of this pipeline over the same repos.", value: (x) => (delta ? delta.by_severity[x] ?? 0 : null),
      render: (x) => (delta ? <Delta n={delta.by_severity[x] ?? 0} /> : "—") },
  ];
  // a stage keeps its place's colour; past the palette's eight the rest are grey and named in the legend
  const stageParts = stages.map((x, i) => ({ key: x, label: words(x), color: i < 8 ? series(i) : neutral() }));
  const stageColumns: Column<string>[] = [
    { key: "stage", label: "Stage", term: "stage", value: (x) => x, render: (x) => words(x) },
    { key: "status", label: "Status", value: (x) => run.stage_status[x] ?? null, render: (x) => (run.stage_status[x] ? <RunStatus value={run.stage_status[x]} /> : "—") },
    { key: "seconds", label: "Time (s)", num: true, value: (x) => (run.stage_timings_ms[x] == null ? null : Math.round(run.stage_timings_ms[x] / 1000)), render: (x) => duration(run.stage_timings_ms[x]) },
  ];

  return (
    <>
      <header className="page">
        <h1>{run.pipeline} <span className="muted mono">{run.run_id}</span></h1>
        {active && <span className="live">live</span>}
        <div className="sub">
          Started {when(run.started_at)} ({ago(run.started_at)})
          {previous ? <> · previous: <a className="mono" href={runUrl(previous.run_id)}>{previous.run_id}</a></> : " · no earlier run to compare"}
          {" · "}<a href={`/audit/runs/${encodeURIComponent(run.run_id)}`}>JSON</a>
        </div>
      </header>
      <StaleNote error={error} />
      <Grid label="Headline numbers">
        <Kpi span={kpi} label="Status" value={<RunStatus value={run.status} />}
          note={active ? `stage: ${words(run.current_stage) || "starting"}` : run.finished_at ? `finished ${ago(run.finished_at)}` : ""} />
        <Kpi span={kpi} label="Duration" value={duration(run.duration_ms)}
          note={active ? "so far" : `${int(run.code_units)} code units · ${int(run.scanned_files)} files`} />
        <Kpi span={kpi} label="Repos" value={int(run.repos_total || run.scanned_repos.length)}
          note={run.repos_total ? `${int(run.repos_completed)} of ${int(run.repos_total)} scanned` : `${int(run.scanned_repos.length)} scanned`} />
        <Kpi span={kpi} label="Findings" term="findings_stored" value={<AppLink href={of()}>{int(findings.stored)}</AppLink>}
          note={delta ? (
            <>
              <AppLink href={of({ change: "new" })}>{int(delta.new)} new</AppLink> · <AppLink href={of({ change: "fixed" })}>{int(delta.fixed)} fixed</AppLink>
              {!!delta.not_reviewed && <> · {int(delta.not_reviewed)} not reviewed<InfoTip term="not_reviewed" /></>}
              {!!delta.reworded && <> · {int(delta.reworded)} reworded<InfoTip label="About reworded">The same repo, file and type as a finding of the previous run, with its title reworded by the model: counted as neither new nor fixed.</InfoTip></>}
            </>
          ) : findings.stored ? "no baseline run" : run.findings ? `${int(run.findings)} counted, none stored` : "none stored"} />
      </Grid>

      <Grid>
        <Card span={compact ? 12 : 6} title="Findings by severity" term="severity" hint="The change is against the previous run of this pipeline over the same repos.">
          {!findings.stored ? <Empty>No findings stored.</Empty> : (
            <div className="run-split">
              <StackBar parts={SEVERITY_PARTS} counts={findings.by_severity} />
              <div className="legend">
                {SEVERITY_PARTS.map((p) => (
                  <span key={p.key} className={findings.by_severity[p.key] ? undefined : "off"}><i style={{ background: `var(${p.color})` }} />{p.label} <b>{int(findings.by_severity[p.key])}</b>
                    {delta && !!delta.by_severity[p.key] && <Delta n={delta.by_severity[p.key] ?? 0} />}</span>
                ))}
              </div>
            </div>
          )}
          <div className="chart-foot"><p>{delta ? "A signed number is the change since the previous run." : "No earlier run to compare with."}</p>
            <ViewData id="severity" title="Findings by severity" columns={severityColumns} rows={SEVERITIES} keyOf={(x) => x} /></div>
        </Card>
        <Card span={compact ? 12 : 6} title="New since previous run"
          hint={delta && delta.new > delta.new_findings.length
            ? <>Showing {int(delta.new_findings.length)} of {int(delta.new)}, most severe first · <AppLink href={of({ change: "new" })}>all</AppLink></>
            : "Most severe first."}>
          <Findings list={delta?.new_findings} none="None." />
        </Card>
        {!compact && (
          <>
            <Repos rows={rows} byRepo={findings.by_repo} link={(repo) => of({ repo })} />
            <Card span={6} title="Fixed since previous run"
              hint={delta && delta.fixed > delta.fixed_findings.length
                ? <>Showing {int(delta.fixed_findings.length)} of {int(delta.fixed)} · <AppLink href={of({ change: "fixed" })}>all</AppLink></>
                : "In the previous run, gone in this one, which reviewed all of the file."}>
              <Findings list={delta?.fixed_findings} none="None." />
            </Card>
            <Card span={6} title="Where the time went" term="stage" hint="Each part of the bar is one stage&apos;s share of the recorded time.">
              {!stages.length ? <Empty>No stage timings recorded.</Empty> : (
                <>
                  <div className="run-split">
                    <StageBar parts={stageParts} ms={run.stage_timings_ms} />
                    <div className="legend">
                      {stageParts.map((p) => (
                        <span key={p.key}><i style={{ background: `var(${p.color})` }} />{p.label} <b>{duration(run.stage_timings_ms[p.key])}</b>
                          {run.stage_status[p.key] && run.stage_status[p.key] !== "success" && <RunStatus value={run.stage_status[p.key]} />}
                          {active && p.key === run.current_stage && <span className="live">now</span>}</span>
                      ))}
                    </div>
                  </div>
                  <div className="chart-foot"><p>{duration(run.duration_ms)} in all{active && " so far"}</p>
                    <ViewData id="stages" title="Stages" columns={stageColumns} rows={stages} keyOf={(x) => x} /></div>
                </>
              )}
            </Card>
            <Card span={6} title="Reports" hint="Reports are overwritten by each run; a file written outside this run's window is marked.">
              {!data.reports.length ? <Empty>No report files on disk for this pipeline.</Empty> : (
                <ul>
                  {data.reports.map((r) => (
                    <li key={r.name}><AppLink href={r.url}>{r.name}</AppLink>{!r.from_this_run && <> <Badge title={`written ${r.modified_at}`}>from another run</Badge></>}</li>
                  ))}
                </ul>
              )}
              {data.combined_report_url && <p className="hint"><a href={data.combined_report_url}>Combined markdown</a> (raw, if this run&apos;s reports are still on disk).</p>}
              <h2 className="spaced">Errors</h2>
              {!run.errors.length ? <div className="muted">None.</div> : (
                <ul className="errors">{run.errors.map((e, i) => <li key={i}>{typeof e === "string" ? e : JSON.stringify(e)}</li>)}</ul>
              )}
            </Card>
          </>
        )}
      </Grid>
    </>
  );
}
