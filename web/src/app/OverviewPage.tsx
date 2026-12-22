"use client";
import { ChevronRight } from "lucide-react";
import { AppLink } from "@/components/AppLink";
import { Chart } from "@/components/Chart";
import { Dot, Meter } from "@/components/marks";
import { type Part, SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Card, Empty, FoldCard, Grid, InfoTip, Kpi, PageHead, RunStatus, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { timeSeries } from "@/lib/charts";
import { ago, duration, int, money, pct, plural, SEVERITIES } from "@/lib/format";
import { findingsUrl, openPacksUrl, prsUrl, runUrl } from "@/lib/links";
import { GROUPS } from "@/lib/nav";
import { neutral, PACK_STATES, type PackState, packState, packStatus, status } from "@/lib/palette";
import type { Column } from "@/lib/table";
import "./overview.css";

type Data = Json<"/audit/summary.json">;

type Trends = Json<"/audit/findings/trends.json">;
type Nights = Json<"/audit/trust/history.json">["history"];

// Packs by where they stand, in the palette's order and colours for pack states: a claimed pack and one in progress
// are both in flight, as on the Work pages.
const PACK_LABEL: Partial<Record<PackState, string>> = { todo: "to do", in_flight: "in flight", unverified: "unverified", resolved: "resolved", wontfix: "wontfix", obsolete: "obsolete" };
const PACK_PARTS: Part[] = PACK_STATES.flatMap((key) => (PACK_LABEL[key] ? [{ key, color: packStatus(key), label: PACK_LABEL[key] }] : []));
/** The API's counts per stored status, added up per state; a status the palette doesn't know is left out of the bar. */
function byPackState(counts: Record<string, number | undefined>): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [status, n] of Object.entries(counts)) { const s = packState(status); if (s) out[s] = (out[s] ?? 0) + (n ?? 0); }
  return out;
}
const PR_PARTS: Part[] = [
  { key: "ready", label: "Ready", color: status("ok") }, { key: "blocked", label: "Blocked", color: status("critical") },
  { key: "other", label: "Waiting, pending or draft", color: neutral() },
];
const RUNS = 30; // the most runs or nights a trend draws: the newest
const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" });

/** What each menu entry is for, by its label. An entry with no line here still shows. */
const ABOUT: Record<string, string> = {
  Repos: "Each repo's dev tip, last audit, findings, packs and readiness.",
  Runs: "Every audit run, with per-repo results and what changed.",
  Findings: "Severity by repo, with filters; new and fixed since the last run.",
  Packs: "Agent coding packs by status; move them along.",
  "Pull requests": "What is stuck, why, and the order to clear it.",
  Wiki: "Generated docs per repo; every claim cites the code it was checked against.",
  Usage: "Model API spend by provider, model, lane and hour.",
  "Pack savings": "Estimated tokens agents save by reading packs instead of code.",
  Night: "What the overnight conductor did: missions, findings, PRs, spend.",
  Topology: "How the packages and the services around them connect.",
  Architecture: "Violations, extraction candidates to approve, pattern proposals.",
};
const menu = (label: string, otherwise: string) =>
  GROUPS.flatMap((g) => g.items).find((i) => i.label === label)?.href ?? otherwise;
const USAGE = menu("Usage", "/ui/usage");

function target(kind: Data["attention"][number]["kind"], d: Data): string {
  switch (kind) {
    case "suspended": return "/ui/trust/gates#gates";
    case "run": return d.last_run ? runUrl(d.last_run.run_id) : "/ui/runs";
    case "spend": return USAGE;
    case "alert": return "/ui/timers#down";
    case "jobs": return menu("Timers", "/ui/timers");
    case "prs_p0": return prsUrl();
    case "prs_blocked": return prsUrl({ state: "blocked" });
    case "decisions": return menu("Night", "/ui/night");
    case "packs_high": return openPacksUrl({ severity: "CRITICAL,HIGH" });
    case "packs_unverified": return "/ui/work?show=unverified";
    case "merges_unproven":
    case "merges_unread": return menu("Timers", "/ui/timers"); // the watchdog's row counts it; the fix is in the item's text
  }
}

function Attention({ d }: { d: Data }) {
  return (
    <Card title="Needs attention" hint={d.night?.headline ? <>Last night: {d.night.headline} ({ago(d.night.generated_at)}) · <AppLink href={menu("Night", "/ui/night")}>night summary</AppLink></> : undefined}>
      {d.attention.length ? (
        <ul className="attention">
          {d.attention.map((a, i) => (
            <li key={`${a.kind}-${i}`}><AppLink href={target(a.kind, d)} data-level={a.level}>{a.text}<ChevronRight size={14} aria-hidden="true" /></AppLink></li>
          ))}
        </ul>
      ) : <Empty>{d.errors.length ? "Nothing in the data that loaded; some of it did not." : "Nothing needs you right now."}</Empty>}
    </Card>
  );
}

// What the two headline counts are, since they differ by an order of magnitude and are easy to read as the same thing.
const FINDING_INFO = "A finding is one problem a scan reported in a repo's code. This counts the newest run that stored " +
  "findings: a report, not work.";
const PACK_INFO = "A pack is one unit of agent work, usually made from one finding: a brief saying what to change and what " +
  "proves the fix. Packs build up across every scan until closed, so there are more of them than findings in one run.";

function Tiles({ d }: { d: Data }) {
  const { last_run: run, findings: f, packs: p, spend: s, prs } = d;
  const st = p?.status_counts ?? {};
  const flight = (st.claimed ?? 0) + (st.in_progress ?? 0);
  // the server says when spend needs a look (its line under "Needs attention"): the meter takes that level, never its own
  const spendLevel = d.attention.find((a) => a.kind === "spend")?.level;
  return (
    <Grid label="Headline numbers">
      <Kpi label="Last run" value={run ? <a href={runUrl(run.run_id)}><RunStatus value={run.status} /></a> : "—"}
        note={run ? `${run.pipeline} · ${ago(run.started_at)} · ${duration(run.duration_ms)}` : "no runs recorded"} />
      <Kpi label="Findings" info={FINDING_INFO} value={f ? <AppLink href="/ui/findings">{int(f.total)}</AppLink> : "—"}
        note={f ? (
          <>
            <AppLink href={findingsUrl({ severity: "CRITICAL" })}>{int(f.by_severity.CRITICAL)} critical</AppLink> · <AppLink href={findingsUrl({ severity: "HIGH" })}>{int(f.by_severity.HIGH)} high</AppLink> · {ago(f.started_at)}
          </>
        ) : "no run has findings stored yet"} />
      <Kpi label="Open packs" info={PACK_INFO} value={p ? <AppLink href="/ui/work">{int(st.open)}</AppLink> : "—"}
        note={p ? <>{int(flight)} in flight · {int(st.unverified)} unverified</> : "pack index unavailable"} />
      <Kpi label="Open pull requests" value={prs ? <AppLink href={prsUrl()}>{int(prs.open)}</AppLink> : "—"}
        note={prs ? (
          <>
            <StackBar parts={PR_PARTS} counts={{ ready: prs.ready, blocked: prs.blocked, other: Math.max(0, prs.open - prs.ready - prs.blocked) }} />
            <span className="split">
              <span><Dot token={status("ok")} /><AppLink href={prsUrl({ state: "ready" })}>{int(prs.ready)} ready</AppLink></span>
              <span><Dot token={status("critical")} /><AppLink href={prsUrl({ state: "blocked" })}>{int(prs.blocked)} blocked</AppLink></span>
              {!!prs.p0 && <span>{int(prs.p0)} P0<InfoTip term="p0" /></span>}
              {prs.generated_at && <span>read {ago(prs.generated_at)}</span>}
            </span>
          </>
        ) : "not read from GitHub yet"} />
      <Kpi label="Spend this month" value={s ? <AppLink href={USAGE}>{money(s.spent)}</AppLink> : "—"}
        note={!s ? "ledger unavailable" : s.cap ? (
          <>
            <Meter value={s.spent} of={s.cap} tone={spendLevel} label={`${pct(s.spent / s.cap)} of the ${money(s.cap)} cap is spent`} />
            <span className="split">{pct(s.spent / s.cap)} of {money(s.cap)} cap</span>
          </>
        ) : "no total cap"} />
    </Grid>
  );
}

type Run = { run_id: string; started_at: string | null; sev: Record<string, number>; total: number };
const RUN: Column<Run>[] = [
  { key: "run_id", label: "Run" },
  { key: "started_at", label: "Started" },
  ...SEVERITIES.map((s): Column<Run> => ({ key: s, label: s.charAt(0) + s.slice(1).toLowerCase(), num: true, value: (r) => r.sev[s] ?? 0 })),
  { key: "total", label: "Total", num: true },
];

/** Every repo's count at each run, added up by severity: a repo a run left out keeps its last count. */
function runsOf(history: Trends["history"]): Run[] {
  return history.slice(-RUNS).map((h) => {
    const sev: Record<string, number> = {};
    for (const counts of Object.values(h.by_repo)) for (const [s, n] of Object.entries(counts)) sev[s] = (sev[s] ?? 0) + n;
    return { run_id: h.run_id, started_at: h.started_at, sev, total: Object.values(sev).reduce((a, b) => a + b, 0) };
  });
}

/** The newest run's findings as one bar, and under it how the count moved over the last runs. The trend is a second
 *  request: when it fails or has one run, the card is the bar alone. */
function Findings({ d, trends }: { d: Data; trends?: Trends }) {
  const f = d.findings;
  const runs = runsOf(trends?.history ?? []);
  // repos a drawn run counts for the first time (the API names them): the line rises there because more was scanned
  const joined = new Set((trends?.history ?? []).slice(-RUNS).slice(1).flatMap((h) => h.new_repos));
  return (
    <Card span={6} title="Findings by severity" term="severity" hint={f
      ? <>Newest audit with findings: <a className="mono" href={runUrl(f.run_id)}>{f.run_id}</a> ({plural(f.repos, "repo")}), {ago(f.started_at)}.</>
      : "Newest finished audit that stored findings."}>
      {f?.total ? <StackBar parts={SEVERITY_PARTS} counts={f.by_severity} legend /> : <Empty>No findings to show.</Empty>}
      {runs.length > 1 && (
        <>
          <h3>All findings, over the last {int(runs.length)} runs<InfoTip label="About findings over the runs">Every repo&apos;s count at each run, added up: a repo a run left out keeps its last count, so this can differ from the newest run&apos;s own total above. The split by severity is behind “View data” and on the trends page.</InfoTip></h3>
          <Chart height={180} label={`Findings per run, over the last ${runs.length} runs: ${int(runs[0]?.total)} at the first, ${int(runs.at(-1)?.total)} at the newest. The same numbers are in the table behind “View data”.`}
            spec={timeSeries({ labels: runs.map((r) => (r.started_at ? day(r.started_at) : r.run_id)), series: [{ label: "Findings", values: runs.map((r) => r.total) }], area: true })} />
          <div className="chart-foot">
            <div>
              <AppLink href="/ui/findings/trends">Trends, per repo</AppLink>
              {joined.size > 0 && <> · {plural(joined.size, "repo")} first counted in these runs: a rise there is more scanned, not more found.</>}
            </div>
            <ViewData id="findings" title="Findings per run" columns={RUN} rows={[...runs].reverse()} keyOf={(r) => r.run_id}
              note="Every repo's count at each run, the newest run first; a repo a run left out keeps its last count" />
          </div>
        </>
      )}
    </Card>
  );
}

type Night = { at: string; open: number };
const NIGHT: Column<Night>[] = [
  { key: "at", label: "Night" },
  { key: "open", label: "Open finding packs", num: true },
];

/** Every pack by status as one bar, and under it the open finding packs counted each night (the trust metrics'
 *  history, a second request: without it the card is the bar alone). */
function Packs({ d, nights }: { d: Data; nights?: Nights }) {
  const p = d.packs;
  // The trust metrics can be built more than once in a day (a recompute by hand, a second batch): the history has a
  // row per build, and a point per row would count some days twice as "nights". The last build of a day stands for it.
  const byDay = new Map<string, Night>();
  for (const n of nights ?? []) if (n.open_finding_packs != null) byDay.set(new Date(n.at).toDateString(), { at: n.at, open: n.open_finding_packs });
  const trend = [...byDay.values()].slice(-RUNS);
  return (
    <Card span={6} title="Packs by status" term="pack" hint={p?.updated_at ? `Every pack, open and closed. Index updated ${ago(p.updated_at)}.` : "Every pack, open and closed."}>
      {p?.total ? <StackBar parts={PACK_PARTS} counts={byPackState(p.status_counts)} legend /> : <Empty>{p ? "No packs yet." : "The pack index could not be read."}</Empty>}
      {trend.length > 1 && (
        <>
          <h3>Open packs made from findings, per night<InfoTip label="About open packs per night">Counted by the nightly trust metrics. It leaves out packs of other kinds, such as guards, so it is lower than the open count above. The axis starts near the data: read the direction, not the height.</InfoTip></h3>
          <Chart height={180} label={`Open finding packs per night, over the last ${trend.length} nights: ${int(trend[0]?.open)} at the first, ${int(trend.at(-1)?.open)} at the newest. The same numbers are in the table behind “View data”.`}
            spec={timeSeries({ labels: trend.map((n) => day(n.at)), series: [{ label: "Open finding packs", values: trend.map((n) => n.open) }], zero: false })} />
          <div className="chart-foot">
            <div><AppLink href="/ui/work/history">Work history, per repo</AppLink></div>
            <ViewData id="packs" title="Open finding packs per night" columns={NIGHT} rows={[...trend].reverse()} keyOf={(n) => n.at} note="The newest night first" />
          </div>
        </>
      )}
    </Card>
  );
}

export function OverviewPage() {
  const { data: d, error } = useApi("/audit/summary.json", {}, { poll: 60_000, mine: true });
  // the two trends are extras: a failed read leaves its card without the chart, and nothing else changes
  const { data: trends } = useApi("/audit/findings/trends.json");
  const { data: nights } = useApi("/audit/trust/history.json");
  return (
    <div className="overview">
      <PageHead title="Overview" sub={d ? `Updated ${d.generated_at.slice(11, 16)}` : undefined} />
      {!d ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          {!!d.errors.length && <p className="err" role="alert">Some data is missing: {d.errors.join("; ")}</p>}
          <Grid><Attention d={d} /></Grid>
          <Tiles d={d} />
          <Grid>
            <Findings d={d} trends={trends} />
            <Packs d={d} nights={nights?.history} />
          </Grid>
        </>
      )}
      <Grid>
        <FoldCard panel="pages" title="All pages" className="pages" startClosed hint="What each page is for. The menu and the search (Ctrl K) reach them all.">
          {GROUPS.map((g) => (
            <section key={g.label}>
              <h3>{g.label}</h3>
              <ul>
                {g.items.filter((i) => i.href !== "/").map((i) => (
                  <li key={i.href}><AppLink href={i.href}>{i.label}</AppLink>{ABOUT[i.label] && <p>{ABOUT[i.label]}</p>}</li>
                ))}
              </ul>
            </section>
          ))}
        </FoldCard>
      </Grid>
    </div>
  );
}
