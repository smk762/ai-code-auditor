"use client";
import { AppLink, ExtLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { Crumbs } from "@/components/Crumbs";
import { DataTable } from "@/components/DataTable";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, Kpi, RunStatus, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, SEVERITIES, words } from "@/lib/format";
import { findingUrl, openPacksUrl, packsUrl, packUrl, prsUrl, repoUrl, runUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { severity } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { STATUS_PARTS, WORK_PARTS } from "./marks";
import { FindingsAge, findingsOf, highFindings, RepoFacts, RepoHead, workOf } from "./RepoDetail";

type Data = Json<"/audit/repos/{repo}/page.json">;
type Trends = Json<"/audit/findings/trends.json">;
type History = Json<"/audit/work/history.json">;
type Night = History["backlog"][number];

const MOST = 30; // the most runs or nights a trend draws: the newest
const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" });
/** A night's date ("2026-12-21") names a calendar day, not a moment: read as a moment it is midnight UTC, which is
 *  the day before anywhere west of it. It is shown as the day it says. */
const night = (date: string) => new Date(date).toLocaleDateString(undefined, { day: "numeric", month: "short", timeZone: "UTC" });
const title = (s: string) => s.charAt(0) + s.slice(1).toLowerCase();

/** A severity's level, critical highest: what its column sorts by. */
const level = (s: string) => { const i = (SEVERITIES as readonly string[]).indexOf(s.toUpperCase()); return i < 0 ? null : SEVERITIES.length - i; };

const PACK: Column<Data["top_packs"][number]>[] = [
  { key: "severity", label: "Severity", term: "severity", sort: (p) => level(p.severity), render: (p) => <Severity value={p.severity} /> },
  { key: "title", label: "Pack to do", value: (p) => `${p.title} ${p.path}`, render: (p) => <><a href={packUrl(p.id)}>{p.title}</a><div className="muted mono">{p.path}</div></> },
  { key: "status", label: "Status", info: "Open, or claimed by an agent already.", value: (p) => words(p.status) },
];
const FINDING: Column<Data["top_findings"][number]>[] = [
  { key: "severity", label: "Severity", term: "severity", sort: (f) => level(f.severity), render: (f) => <Severity value={f.severity} /> },
  { key: "title", label: "Finding", value: (f) => `${f.title} ${f.path}${f.line ? `:${f.line}` : ""}`,
    render: (f) => <><a href={findingUrl(f.id)}>{f.title}</a><div className="muted mono">{f.path}{f.line ? `:${f.line}` : ""}</div></> },
];
const PR: Column<Data["prs"][number]>[] = [
  { key: "number", label: "#", render: (p) => <ExtLink href={p.url}>#{p.number}</ExtLink> },
  { key: "title", label: "Pull request and its next step", value: (p) => `${p.title} ${p.next_action}`,
    render: (p) => <><AppLink href={prsUrl({ open: p.ref })}>{p.title}</AppLink><div className="muted">{p.next_action}</div></> },
  { key: "state", label: "State", info: "Ready to merge, blocked, or waiting on something: the pull requests page says on what.",
    sort: (p) => (p.state === "blocked" ? 0 : p.state === "ready" ? 2 : 1),
    render: (p) => <span className={`status ${p.state === "blocked" ? "critical" : p.state === "ready" ? "ok" : ""}`}>{p.state}</span> },
  { key: "idle_days", label: "Idle", num: true, info: "Days since the pull request last changed.", render: (p) => (p.idle_days < 1 ? "<1d" : `${int(Math.round(p.idle_days))}d`) },
];
const AUDIT: Column<Data["audits"][number]>[] = [
  { key: "run_id", label: "Run", render: (a) => <a className="mono" href={runUrl(a.run_id)}>{a.run_id}</a> },
  { key: "status", label: "Ended", render: (a) => <RunStatus value={a.status} /> },
  { key: "pipeline", label: "Pipeline", render: (a) => <span className="muted">{a.pipeline} · {ago(a.at)}</span> },
];

type Run = { run_id: string; started_at: string | null; scanned: boolean; sev: Record<string, number>; total: number };
const RUN: Column<Run>[] = [
  { key: "run_id", label: "Run" },
  { key: "started_at", label: "Started" },
  { key: "scanned", label: "Scanned this repo", info: "A run that left the repo out repeats its last count." },
  ...SEVERITIES.map((s): Column<Run> => ({ key: s, label: title(s), num: true, value: (r) => r.sev[s] ?? 0 })),
  { key: "total", label: "Total", num: true },
];

/** The repo's findings at each run, by severity. A second request: while it loads or when it fails the card says so
 *  and the rest of the page stands. */
function FindingsTrend({ repo, trends, error }: { repo: string; trends?: Trends; error?: string }) {
  const history = trends?.history ?? [];
  // The API lists a repo at a run only while it has findings. From the first run that counts it, a run without it is
  // the repo at zero (scanned clean, or still clean), not a run to leave out: left out, the trend would end on the
  // last run that found something.
  const first = history.findIndex((h) => h.scanned_repos.includes(repo) || Object.hasOwn(h.by_repo, repo));
  const runs = (first < 0 ? [] : history.slice(first)).map((h): Run => {
    const sev = h.by_repo[repo] ?? {};
    return { run_id: h.run_id, started_at: h.started_at, scanned: h.scanned_repos.includes(repo), sev, total: Object.values(sev).reduce((a, b) => a + b, 0) };
  }).slice(-MOST);
  return (
    <ChartCard span={6} title="Findings per run" term="finding" hint={<>By severity, oldest run first · <AppLink href="/ui/findings/trends">trends</AppLink></>}
      label={`Findings in ${repo} per run by severity, over the last ${runs.length} runs: ${int(runs[0]?.total)} at the first, ${int(runs.at(-1)?.total)} at the newest`}
      height={220} empty={error ? `Could not load the trend: ${error}` : trends ? "No run has counted this repo yet." : "Loading…"}
      chart={stackedBars({ labels: runs.map((r) => (r.started_at ? day(r.started_at) : r.run_id)),
        series: SEVERITIES.map((s) => ({ label: title(s), colour: severity(s), values: runs.map((r) => r.sev[s] ?? 0) })) })}
      data={{ id: "runs", columns: RUN, rows: [...runs].reverse(), keyOf: (r) => r.run_id, note: "The newest run first" }} />
  );
}

const NIGHT: Column<Night>[] = [
  { key: "date", label: "Night" },
  { key: "todo", label: "To do", num: true, term: "todo" },
  { key: "in_flight", label: "In flight", num: true, term: "in_flight" },
  { key: "unverified", label: "Unverified", num: true, term: "unverified" },
  { key: "open", label: "Open", num: true, value: (n) => n.todo + n.in_flight + n.unverified },
];

/** The repo's open packs counted each night, split as the list's bars are. */
function Backlog({ repo, history, error }: { repo: string; history?: History; error?: string }) {
  const nights = (history?.backlog ?? []).slice(-MOST);
  const open = (n?: Night) => (n ? n.todo + n.in_flight + n.unverified : 0);
  return (
    <ChartCard span={6} title="Open packs per night" term="pack" hint={<>To do, in flight and unverified · <AppLink href={`/ui/work/history?repo=${encodeURIComponent(repo)}`}>closed per week</AppLink></>}
      label={`Open packs in ${repo} per night, over the last ${nights.length} nights: ${int(open(nights[0]))} at the first, ${int(open(nights.at(-1)))} at the newest`}
      height={220} empty={error ? `Could not load the trend: ${error}` : history ? "No night has counted this repo's packs yet." : "Loading…"}
      chart={stackedBars({ labels: nights.map((n) => night(n.date)),
        series: WORK_PARTS.map((p) => ({ label: p.label, colour: p.color as `--${string}`, values: nights.map((n) => n[p.key as "todo" | "in_flight" | "unverified"]) })) })}
      data={{ id: "nights", columns: NIGHT, rows: [...nights].reverse(), keyOf: (n) => n.date, note: "The newest night first" }} />
  );
}

function Body({ d }: { d: Data }) {
  const { repo: r } = d;
  const { packs, findings, github } = r;
  const run = findings?.run;
  const { data: trends, error: trendsError } = useApi("/audit/findings/trends.json");
  const { data: history, error: historyError } = useApi("/audit/work/history.json", { query: { repo: r.name } });
  return (
    <div className="repo-page">
      {!!d.errors.length && <p className="err" role="alert">Some data is missing: {d.errors.join("; ")}</p>}
      <Grid label="Headline numbers">
        <Kpi label="Open packs" term="pack" value={<AppLink href={openPacksUrl({ repo: r.name })}>{int(packs.open)}</AppLink>}
          note={<AppLink href={openPacksUrl({ repo: r.name, severity: "CRITICAL,HIGH" })}>{int(packs.open_high)} high+</AppLink>} />
        <Kpi label="Findings" term="finding" value={findings ? <AppLink href={findingsOf(r)}>{int(findings.total)}</AppLink> : "—"}
          note={findings ? <><AppLink href={findingsOf(r, { change: "new" })}>{int(findings.new)} new</AppLink> · {int(highFindings(r))} high+{!findings.has_baseline && " · no baseline for “new”"}<FindingsAge r={r} /></> : "no scan on record"} />
        <Kpi label="Pull requests" value={github ? <AppLink href={prsUrl({ repo: r.name })}>{int(github.prs.open)}</AppLink> : "—"}
          note={github ? <><AppLink href={prsUrl({ repo: r.name, state: "blocked" })}>{int(github.prs.blocked)} blocked</AppLink> · <ExtLink href={r.github_url && `${r.github_url}/pulls`}>on GitHub</ExtLink></> : "not read from GitHub yet"} />
        <Kpi label="Last audit" value={r.last_audit ? <a href={runUrl(r.last_audit.run_id)}><RunStatus value={r.last_audit.status} /></a> : "never"}
          note={r.last_audit ? `${r.last_audit.pipeline} · ${ago(r.last_audit.at)}` : ""} />
      </Grid>
      <Grid>
        <FindingsTrend repo={r.name} trends={trends} error={trendsError} />
        <Backlog repo={r.name} history={history} error={historyError} />
        <Card span={6} title="Packs" term="pack" hint={<>Every pack by status, then the most severe to do · <AppLink href={packsUrl({ repo: r.name })}>all packs</AppLink></>}>
          <StackBar parts={STATUS_PARTS} counts={{ ...workOf(r), resolved: packs.resolved, wontfix: packs.wontfix, obsolete: packs.obsolete }} legend />
          {!d.top_packs.length ? <Empty>No packs to do.</Empty> : (
            <DataTable label="Packs to do" columns={PACK} rows={d.top_packs} keyOf={(p) => p.id} />
          )}
        </Card>
        <Card span={6} title="Findings" term="finding" hint={run
          ? <>Most severe first, from <a className="mono" href={runUrl(run.run_id)}>{run.run_id}</a> ({ago(run.started_at)}){!findings?.latest && ": the newest run didn't scan this repo"} · <AppLink href={findingsOf(r)}>all findings</AppLink></>
          : "From the newest finished audit."}>
          {findings && <StackBar parts={SEVERITY_PARTS} counts={findings.by_severity} legend />}
          {!d.top_findings.length ? <Empty>{findings ? "No findings." : "No scan on record."}</Empty> : (
            <DataTable label="Most severe findings" columns={FINDING} rows={d.top_findings} keyOf={(f) => String(f.id)} />
          )}
        </Card>
        <Card span={6} title="Open pull requests" hint={<>As of {ago(d.pr_intel_at)} · <AppLink href={prsUrl({ repo: r.name })}>why each is stuck</AppLink></>}>
          {!d.prs.length ? <Empty>{github ? "None open." : "Not read from GitHub yet."}</Empty> : (
            <DataTable label="Open pull requests" columns={PR} rows={d.prs.slice(0, 10)} keyOf={(p) => p.ref} />
          )}
          {d.prs.length > 10 && <p className="hint">Showing 10 of {int(d.prs.length)}.</p>}
        </Card>
        <Card span={6} title="Recent audits" hint="Every pipeline, newest first.">
          {!d.audits.length ? <Empty>Never audited.</Empty> : (
            <DataTable label="Recent audits" columns={AUDIT} rows={d.audits} keyOf={(a) => a.run_id} />
          )}
        </Card>
        <Card title="State" hint={d.poll_updated_at ? `Dev tips polled ${ago(d.poll_updated_at)}.` : undefined}><RepoFacts r={r} work={false} /></Card>
      </Grid>
    </div>
  );
}

export function RepoPage() {
  const name = usePathIds("/ui/repos")[0] ?? "";
  const { data, error } = useApi("/audit/repos/{repo}/page.json", { path: { repo: name } }, { skip: !name });
  return (
    <>
      <Crumbs items={[{ label: "Repos", href: "/ui/repos" }, { label: name }]} list="repos" base="/ui/repos" id={name} urlOf={repoUrl} />
      {!data ? <Waiting error={error} /> : <><RepoHead r={data.repo} /><StaleNote error={error} /><Body d={data} /></>}
    </>
  );
}
