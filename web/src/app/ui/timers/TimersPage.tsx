"use client";
import "./timers.css";
import { AppLink } from "@/components/AppLink";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Card, Empty, Grid, InfoTip, Kpi, PageHead, StaleNote, Th, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, duration, int } from "@/lib/format";
import { olderThan } from "../night/age";
import { Down } from "./Down";
import { StandingAgents } from "./StandingAgents";
import { durations, HEALTH, jobUrl, nextUnit, readSchedule, resultTone, shortName, sitePath, type Snapshot, type Unit, untilRun } from "./timers";

const when = (iso: string) => (iso ? new Date(iso).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
const took = (s: number | null | undefined) => (s == null ? "—" : duration(s * 1000));
const Result = ({ value }: { value: string }) => <span className={`status ${resultTone(value)}`}>{value || "—"}</span>;

function Headline({ data }: { data: Snapshot }) {
  const { units } = data;
  const n = (h: Unit["health"]) => units.filter((u) => u.health === h).length;
  const runs = units.flatMap((u) => u.runs);
  const of = (r: string) => runs.filter((x) => x.result === r).length;
  const next = nextUnit(units);
  const look = n("fail") + n("warn");
  return (
    <Grid label="Headline numbers">
      <Kpi label="Need a look" term="job_health" value={<span className={`status ${n("fail") ? "critical" : look ? "warn" : "ok"}`}>{int(look)}</span>}
        note={look ? [n("fail") && `${int(n("fail"))} failed last run`, n("warn") && `${int(n("warn"))} off, or never ran`].filter(Boolean).join(" · ") : "nothing failing"} />
      <Kpi label="Next" value={next ? untilRun(next.next_run) : "—"} note={next ? shortName(next.unit) : "no timer scheduled"} />
      <Kpi label={`Runs, ${int(data.run_days)} days`} value={int(runs.length)} note={<><span className={of("failed") ? "status warn" : undefined}>{int(of("failed"))} failed</span> · {int(of("skipped"))} skipped</>} />
      <Kpi label="Jobs" value={int(units.length)} note={`${int(n("ok"))} ok · ${int(n("running"))} running${n("paused") ? ` · ${int(n("paused"))} paused on purpose` : ""}`} />
    </Grid>
  );
}

function LastRun({ u }: { u: Unit }) {
  const r = u.runs.find((x) => x.result !== "running");
  if (r) return <><Result value={r.result} /> {ago(r.ended_at || r.started_at)}<div className="muted">{took(r.duration_s)}</div></>;
  if (u.last_start) return <><span className={`status ${u.result === "success" ? "ok" : "critical"}`}>{u.result || "—"}</span> {ago(u.last_exit || u.last_start)}<div className="muted">not in the journal</div></>;
  return <span className="muted">never</span>;
}

const Schedule = ({ u }: { u: Unit }) => (u.schedule ? <>{readSchedule(u.schedule) && <div>{readSchedule(u.schedule)}</div>}<span className={`mono${readSchedule(u.schedule) ? " muted" : ""}`}>{u.schedule}</span></>
  : u.started_by ? <>by <span className="mono">{shortName(u.started_by)}</span>{u.started_when && <div className="muted">{u.started_when}</div>}</>
    : <span className="muted">manual</span>);

function Stats({ u }: { u: Unit }) {
  const { summary, link, at } = u.stats;
  const to = sitePath(link);
  return <>{summary || <span className="muted">—</span>}{to && <> <AppLink href={to}>more</AppLink></>}{at && <div className="muted">{ago(at)}</div>}</>;
}

/** How long the job's runs took, oldest on the left, against what it usually takes (the dashed line: the report's
 *  median). Drawn from zero, so a run twice as long stands twice as high. Nothing for fewer than two timed runs. */
function Took({ u }: { u: Unit }) {
  const values = durations(u);
  if (values.length < 2) return u.median_s != null ? <div className="muted">usually {took(u.median_s)}</div> : null;
  const w = 96, h = 24, top = Math.max(...values, u.median_s ?? 0, 1);
  const y = (v: number) => h - 2 - (v / top) * (h - 5);
  const xy = values.map((v, i) => [(i * w) / (values.length - 1), y(v)] as const);
  const last = xy[xy.length - 1], newest = values[values.length - 1];
  const said = `Run times, oldest first: ${values.map((v) => took(v)).join(", ")}${u.median_s != null ? `; usually ${took(u.median_s)}` : ""}`;
  return (
    <div className="took">
      <svg width={w} height={h} viewBox={`-3 0 ${w + 6} ${h}`} role="img" aria-label={said}>
        {u.median_s != null && <line x1={-3} x2={w + 3} y1={y(u.median_s)} y2={y(u.median_s)} className="usual" />}
        <polyline points={xy.map((p) => p.join(",")).join(" ")} />
        {last && <circle cx={last[0]} cy={last[1]} r="2.5" />}
      </svg>
      <span className="muted">{newest != null && <>last {took(newest)}</>}{u.median_s != null && <> · usually {took(u.median_s)}</>}</span>
    </div>
  );
}

/** One square per run, the oldest on the left. The counts beside it say the same in words. */
const Strip = ({ u }: { u: Unit }) => (
  <>
    <div className="runs" aria-hidden="true">{[...u.runs].reverse().map((r) => (
      <span key={r.started_at} className={`run ${r.result}`} title={[when(r.started_at), r.result, r.duration_s != null && took(r.duration_s), r.cpu && `${r.cpu} CPU`].filter(Boolean).join(" · ")} />
    ))}</div>
    <div className="muted">{int(u.counts.success)} ok{!!u.counts.failed && <> · <span className="status critical">{int(u.counts.failed)} failed</span></>}{!!u.counts.skipped && ` · ${int(u.counts.skipped)} skipped`}</div>
  </>
);

function Row({ u, panel }: { u: Unit; panel: ListPanel }) {
  const [label, tone] = HEALTH[u.health];
  return (
    <tr {...rowProps(panel, u.unit)}>
      <td><span className={`status ${tone}`}>{label}</span>{u.paused ? <div className="muted">{u.paused}</div> : !u.enabled && <div className="muted">not enabled</div>}</td>
      <td className="job-name"><RowLink panel={panel} id={u.unit}>{shortName(u.unit)}</RowLink><div className="muted">{u.description}</div></td>
      <td><LastRun u={u} /></td>
      <td title={when(u.next_run)}>{untilRun(u.next_run)}</td>
      <td><Stats u={u} /></td>
      <td><Strip u={u} /><Took u={u} /></td>
      <td><Schedule u={u} /></td>
    </tr>
  );
}

function JobDetail({ u, days }: { u: Unit; days: number }) {
  const [label, tone] = HEALTH[u.health];
  return (
    <div className="timers">
      <header className="page"><h1>{shortName(u.unit)}</h1><div className="sub">{u.description}</div></header>
      <Card>
        <dl className="facts">
          <dt>Health</dt><dd><span className={`status ${tone}`}>{label}</span>{u.paused && `: ${u.paused}`}{!u.paused && !u.enabled && " · not enabled"}</dd>
          <dt>Service</dt><dd className="mono">{u.unit}.service</dd>
          <dt>State</dt><dd>{u.state || "—"} · last result {u.result || "—"}{u.exit_status && ` (exit ${u.exit_status})`}</dd>
          <dt>Schedule</dt><dd><Schedule u={u} /></dd>
          <dt>Next run</dt><dd>{u.next_run ? `${when(u.next_run)} (${untilRun(u.next_run)})` : "—"}</dd>
          {u.last_trigger && <><dt>Last triggered</dt><dd>{when(u.last_trigger)}</dd></>}
          {u.median_s != null && <><dt>Usually takes</dt><dd>{took(u.median_s)}</dd></>}
          <dt>Results</dt><dd><Stats u={u} /></dd>
        </dl>
        {!u.runs.length ? <Empty>No runs in the journal in the last {int(days)} days.</Empty> : (
          <div className="table-wrap"><table>
            <thead><tr><th>Started</th><th>Result</th><th className="num">Took</th><th className="num">CPU</th></tr></thead>
            <tbody>{u.runs.map((r) => (
              <tr key={r.started_at}><td>{when(r.started_at)}</td><td><Result value={r.result} />{r.detail && <span className="muted"> {r.detail}</span>}</td><td className="num">{took(r.duration_s)}</td><td className="num">{r.cpu || "—"}</td></tr>
            ))}</tbody>
          </table></div>
        )}
      </Card>
    </div>
  );
}

export function TimersPage() {
  const { data, error } = useApi("/audit/timers.json", undefined, { poll: 300_000 });
  const panel = useListPanel("timers", data?.units.map((u) => u.unit), jobUrl);
  return (
    <div className="timers">
      <PageHead title="Timers" sub={data && <>The host&apos;s ai-audit timers and jobs · snapshot from {ago(data.generated_at)} (refreshed hourly by the watchdog<InfoTip term="watchdog" />, or <span className="mono">ai-audit timers</span>) · <a href="/audit/timers.json">JSON</a></>} />
      <Down />
      {!data ? (error.startsWith("404") ? <Empty>No snapshot yet: the hourly watchdog writes it, or run <code>ai-audit timers</code> on the host.</Empty> : <Waiting error={error} />) : (
        <>
          <StaleNote error={error} />
          {olderThan(data.generated_at, 3) && <p className="status warn" role="status">⚠ This snapshot is from {ago(data.generated_at)}: the watchdog that refreshes it hourly may have stopped, so next runs and health may be out of date.</p>}
          <Headline data={data} />
          <Grid>
            <Card title="Jobs" hint="Problems first, then by next run. Open a job for its runs.">
              <div className="legend">{["success", "failed", "skipped", "running", "unknown"].map((r) => <span key={r}><span className={`run ${r}`} />{r}</span>)}</div>
              {!data.units.length ? <Empty>The snapshot lists no jobs.</Empty> : (
                <div className="table-wrap"><table className="rows">
                  <thead><tr>
                    <Th term="job_health">Health</Th><Th>Job</Th><Th info="The newest finished run in the journal, the host's log of what each job did.">Last run</Th><Th>Next</Th>
                    <Th info="One line from the job's own report, where it writes one.">Results</Th>
                    <Th info={`One square per run in the last ${int(data.run_days)} days, and a line of how long the runs took: the dashed line is what the job usually takes.`}>Runs</Th>
                    <Th info="When the job starts, in the host's own time. The grey line is the timer as systemd writes it: weekday, then year-month-day, then the time, with * for every one. A job with no timer says which job starts it.">Schedule</Th>
                  </tr></thead>
                  <tbody>{data.units.map((u) => <Row key={u.unit} u={u} panel={panel} />)}</tbody>
                </table></div>
              )}
            </Card>
          </Grid>
          <SidePanel panel={panel} label="Job" full={null}>{(id) => {
            const u = data.units.find((x) => x.unit === id.split(",")[0]); // an old link may name several jobs
            return u ? <JobDetail u={u} days={data.run_days} /> : <Empty>No job called {id} in this snapshot.</Empty>;
          }}</SidePanel>
        </>
      )}
      <StandingAgents />
    </div>
  );
}
