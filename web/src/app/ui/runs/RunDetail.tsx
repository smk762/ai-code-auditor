"use client";
import { useEffect, useRef } from "react";
import { AppLink } from "@/components/AppLink";
import { Badge, Card, Delta, Empty, Grid, Kpi, RunStatus, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, duration, int, SEVERITIES, when, words } from "@/lib/format";
import { findingsUrl, findingUrl, runUrl } from "@/lib/links";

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
        <Kpi span={kpi} label="Findings" value={<AppLink href={of()}>{int(findings.stored)}</AppLink>}
          note={delta ? (
            <>
              <AppLink href={of({ change: "new" })}>{int(delta.new)} new</AppLink> · <AppLink href={of({ change: "fixed" })}>{int(delta.fixed)} fixed</AppLink>
              {!!delta.not_reviewed && <> · <span title="gone, but in files this run didn't review all of (over budget, or not in the cache): not known to be fixed">{int(delta.not_reviewed)} not reviewed</span></>}
              {!!delta.reworded && <> · <span title="same repo, file and type, title reworded by the model">{int(delta.reworded)} reworded</span></>}
            </>
          ) : findings.stored ? "no baseline run" : run.findings ? `${int(run.findings)} counted, none stored` : "none stored"} />
      </Grid>

      <Grid>
        <Card span={compact ? 12 : 6} title="Findings by severity" hint="Compared with the previous run of this pipeline over the same repos.">
          <table>
            <thead><tr><th>Severity</th><th className="num">This run</th><th className="num">Change</th></tr></thead>
            <tbody>
              {SEVERITIES.map((s) => (
                <tr key={s}><td><Severity value={s} /></td><td className="num">{int(findings.by_severity[s])}</td>
                  <td className="num">{delta ? <Delta n={delta.by_severity[s] ?? 0} /> : "—"}</td></tr>
              ))}
            </tbody>
          </table>
        </Card>
        <Card span={compact ? 12 : 6} title="New since previous run"
          hint={delta && delta.new > delta.new_findings.length
            ? <>Showing {int(delta.new_findings.length)} of {int(delta.new)}, most severe first · <AppLink href={of({ change: "new" })}>all</AppLink></>
            : "Most severe first."}>
          <Findings list={delta?.new_findings} none="None." />
        </Card>
        {!compact && (
          <>
            <Card span={6} title="Per-repo results" hint="Status and attempts as recorded during the run; findings stored per repo.">
              {!rows.length ? <Empty>No per-repo rows recorded.</Empty> : (
                <div className="table-wrap"><table>
                  <thead><tr><th>Repo</th><th>Status</th><th className="num">Attempts</th><th className="num">Findings</th></tr></thead>
                  <tbody>
                    {rows.map((r) => {
                      const n = Object.values(findings.by_repo[r.name] ?? {}).reduce((a, b) => a + b, 0);
                      return (
                        <tr key={r.name}>
                          <td>{r.name}{r.error && <div className="err mono">{r.error.slice(0, 300)}</div>}</td>
                          <td>{r.status ? <RunStatus value={r.status} /> : "—"}</td>
                          <td className="num">{r.attempts ?? "—"}</td>
                          <td className="num">{n ? <AppLink href={of({ repo: r.name })}>{int(n)}</AppLink> : "0"}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table></div>
              )}
            </Card>
            <Card span={6} title="Fixed since previous run"
              hint={delta && delta.fixed > delta.fixed_findings.length
                ? <>Showing {int(delta.fixed_findings.length)} of {int(delta.fixed)} · <AppLink href={of({ change: "fixed" })}>all</AppLink></>
                : "In the previous run, gone in this one, which reviewed all of the file."}>
              <Findings list={delta?.fixed_findings} none="None." />
            </Card>
            <Card span={6} title="Stages" hint="Pipeline stages in order, with timings.">
              {!stages.length ? <Empty>No stage timings recorded.</Empty> : (
                <table>
                  <thead><tr><th>Stage</th><th>Status</th><th className="num">Time</th></tr></thead>
                  <tbody>
                    {stages.map((s) => (
                      <tr key={s}>
                        <td>{words(s)}{active && s === run.current_stage && <> <span className="live">now</span></>}</td>
                        <td>{run.stage_status[s] ? <RunStatus value={run.stage_status[s]} /> : "—"}</td>
                        <td className="num">{duration(run.stage_timings_ms[s])}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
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
