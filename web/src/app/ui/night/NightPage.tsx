"use client";
import "./night.css";
import { Fragment, type MouseEvent } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { ChartRows } from "@/components/ChartCard";
import { type Part, StackBar } from "@/components/StackBar";
import { type Column, DataTable } from "@/components/DataTable";
import { Card, Empty, Grid, InfoTip, Kpi, PageHead, Severity, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, money, plural } from "@/lib/format";
import { neutral, series, status, type Token } from "@/lib/palette";
import { findingsUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { olderThan } from "./age";
import { byTrouble, countParts, missionCounts, type Night, type Session, statusLabel, statusTone, topFindings, troubleRank } from "./night";
import { ClassCoverage } from "./ClassCoverage";

const when = (iso: string | null) =>
  iso ? new Date(iso).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "—";
const cut = (s: string, n: number) => (s.length > n ? `${s.slice(0, n)}…` : s);

function Counts({ of }: { of: Record<string, number> }) {
  const parts = countParts(of);
  return !parts.length ? "none" : parts.map((p, i) => <Fragment key={p.status}>{i > 0 && " · "}<span className={`status ${statusTone(p.status)}`}>{p.text}</span></Fragment>);
}

/** How a mission ended, in a fixed order and colour: a state's colour for the three states, and the purple this page
 *  gives whatever waits on a person. Each is named in words wherever it is drawn. */
const MISSION_PARTS: (Part & { color: Token })[] = [
  { key: "COMPLETED", label: "completed", color: status("ok") }, { key: "PARTIAL", label: "partial", color: status("warn") },
  { key: "ESCALATE", label: "escalated", color: series(6) }, { key: "FAILED", label: "failed", color: status("critical") },
];
/** A mission that ended as none of the four (one that left no result, say): grey, and drawn only where there is one,
 *  so a bar's parts still add up to the night's missions. */
const MISSION_OTHER: Part & { color: Token } = { key: "OTHER", label: "other", color: neutral() };
const missionParts = (other: boolean) => (other ? [...MISSION_PARTS, MISSION_OTHER] : MISSION_PARTS);

function Headline({ s }: { s: Session }) {
  const counts = missionCounts(s.mission_counts);
  return (
    <Grid label="Headline numbers">
      <Kpi label="Missions completed" term="mission" value={<>{int(counts.COMPLETED)}<span className="muted"> / {int(s.missions_total)}</span></>}
        note={<><StackBar parts={missionParts(!!counts.OTHER)} counts={counts} /><Counts of={s.mission_counts} /></>} />
      <Kpi label="Findings" term="night_checked" value={int(s.confirmed ?? s.findings_reported)} note={
        <>{s.confirmed != null ? `confirmed · ${int(s.dismissed)} dismissed · ${int(s.manual_review)} for manual review` : "reported by missions"}
          {!!s.scanner_errors.length && <> · <span className="status warn">{plural(s.scanner_errors.length, "scanner error")}: static scan incomplete</span></>}
          {!!s.scanner_repeated.length && <> · <span className="status warn">{s.scanner_repeated.join(", ")} failed two nights running</span></>}</>} />
      <Kpi label="Draft PRs" info="Pull requests the session opened as drafts for confirmed fixes. A fix is held back when the agent's rank allows a report only, or when its worker could not finish checking it." value={int(s.draft_prs.length)} note={
        <>{s.decisions_needed ? <span className="status warn">{plural(s.decisions_needed, "decision")} needed</span> : "no decisions needed"}
          {!!s.autonomy_held.length && ` · ${int(s.autonomy_held.length)} held at rank report`}
          {!!s.unverified_held.length && ` · ${int(s.unverified_held.length)} unverified (pack only)`}</>} />
      <Kpi label="Spend" term="conductor" value={s.spend ? money(s.spend.usd) : "—"}
        note={s.spend ? `${int(s.spend.calls)} conductor calls · ${int(s.spend.input_tokens)} in / ${int(s.spend.output_tokens)} out` : "ledger unavailable"} />
    </Grid>
  );
}

function ProblemItem({ p }: { p: Session["problems"][number] }) {
  if (p.kind === "mission") {
    const ids = p.missions ?? [];
    return <li className="failed">{p.text}<div className="ids">{plural(ids.length, "mission")}: {ids.join(", ")}</div></li>;
  }
  const again = p.repeated?.length ? ` · ${p.repeated.join(", ")} failed two nights running` : "";
  const what = p.kind === "decision" ? `Decision${p.repo ? ` · ${p.repo}` : ""}` : p.kind === "scanner" ? `Static scan incomplete${again}` : `Pack loop skipped ${p.repo ?? ""}`;
  return <li className={p.kind === "decision" ? "decision" : undefined}><b>{what}:</b> {p.text}{p.id && <div className="ids">{p.id}</div>}</li>;
}

function Top({ s }: { s: Session }) {
  const top = topFindings(s);
  if (!top.length) return <Empty>No findings this night.</Empty>;
  return (
    <div className="table-wrap"><table><tbody>
      {top.map((f, i) => (
        <tr key={i}><td><Severity value={f.severity} /></td>
          <td><ExtLink href={f.pr_url}>{f.title}</ExtLink>{f.repo && <div className="muted"><AppLink href={findingsUrl({ repo: f.repo })}>{f.repo}</AppLink></div>}</td></tr>
      ))}
    </tbody></table></div>
  );
}

type Outcome = { repo: string; title: string | null; url?: string | null; state: string; why: string };
const OUTCOME: Column<Outcome>[] = [
  { key: "repo", label: "Repo" },
  { key: "title", label: "Fix", className: "fix", render: (r) => (r.url !== undefined ? <ExtLink href={r.url}>{r.title}</ExtLink> : r.title) },
  { key: "state", label: "Outcome", info: "A draft pull request, or why there is none: held at rank report (the agent's rank allows a report only) or unverified (its worker could not finish checking it, so it stays a pack)." },
  { key: "why", label: "Why", className: "why", render: (r) => (r.why ? cut(r.why, 400) : "—") },
];

/** What became of the confirmed fixes: the draft PRs, and why the others have none. */
function Outcomes({ s }: { s: Session }) {
  const rows: Outcome[] = [
    ...s.draft_prs.map((p) => ({ repo: p.repo, title: p.title, url: p.url, state: `draft PR: ${p.action}`,
      why: [p.autonomy, p.code_review && `code review (${p.code_review.intensity}): ${p.code_review.status}, ${plural(p.code_review.findings_count, "finding")}`].filter(Boolean).join(" · ") })),
    ...s.autonomy_held.map((h) => ({ repo: h.repo, title: h.title, state: "held at rank report", why: `${h.scope}: ${h.reason}` })),
    ...s.unverified_held.map((h) => ({ repo: h.repo, title: h.title, state: "unverified: pack only", why: h.reason })),
  ];
  if (!rows.length) return null;
  return (
    <Card title="Draft PRs and fixes held back" term="held_at_report" hint="A confirmed finding is always a pack. It gets a draft PR only when its worker finished checking it and the agent's rank allows one.">
      <DataTable label="Fixes" columns={OUTCOME} rows={rows} />
    </Card>
  );
}

type Mission = Session["missions"][number];
const why = (m: Mission) => m.escalate_reason || m.summary;
/** A status sorts from what went wrong to what went well, as the list opens. */
const MISSION: Column<Mission>[] = [
  { key: "repo", label: "Repo", render: (m) => <AppLink href={findingsUrl({ repo: m.repo })}>{m.repo}</AppLink> },
  { key: "mission", label: "Mission", term: "mission" },
  { key: "status", label: "Status", info: "Completed, partial (it ran out of turns or time with some of the work done), escalated (handed back for a person to judge) or failed.",
    value: (m) => statusLabel(m.status), sort: (m) => troubleRank(m.status), render: (m) => <span className={`status ${statusTone(m.status)}`}>{statusLabel(m.status)}</span> },
  { key: "findings", label: "Findings", num: true, value: (m) => m.findings.length, render: (m) => int(m.findings.length) },
  { key: "why", label: "Summary / reason", className: "why", value: why, render: (m) => (
    <>
      {why(m) ? cut(why(m) ?? "", 400) : <span className="muted">no summary</span>}
      {!!m.findings.length && (
        <details><summary>{plural(m.findings.length, "finding")}</summary>
          <ul>{m.findings.map((f, i) => <li key={i}><Severity value={f.severity} /> {f.title}{f.recommendation && <div className="muted">{cut(f.recommendation, 300)}</div>}</li>)}</ul>
        </details>
      )}
    </>
  ) },
];

function Missions({ s }: { s: Session }) {
  if (!s.missions.length) return <Empty>No mission files in this session.</Empty>;
  return <DataTable label="Missions" columns={MISSION} rows={[...s.missions].sort(byTrouble)} keyOf={(m) => m.id} />;
}

type NightRow = Night["history"][number];
const found = (h: NightRow) => h.confirmed ?? h.findings_reported;
const NIGHT: Column<NightRow>[] = [
  { key: "started_at", label: "Started", render: (h) => when(h.started_at) },
  { key: "run_id", label: "Session" },
  { key: "missions_total", label: "Missions", num: true, term: "mission" },
  ...missionParts(true).map((p): Column<NightRow> => ({ key: p.key.toLowerCase(), label: p.label.charAt(0).toUpperCase() + p.label.slice(1), num: true, value: (h) => missionCounts(h.mission_counts)[p.key] ?? 0,
    ...(p === MISSION_OTHER ? { info: "Missions that ended as none of the four: one that left no result, or a status this page has no name for." } : {}) })),
  { key: "findings", label: "Findings", num: true, term: "night_checked", value: found },
  { key: "scanner_errors", label: "Scanner errors", num: true, term: "scanner_error", value: (h) => h.scanner_errors.length },
  { key: "draft_prs", label: "Draft PRs", num: true, value: (h) => h.draft_prs.length },
  { key: "decisions_needed", label: "Decisions", num: true, info: "Questions the session left for a person." },
  { key: "spend_usd", label: "Spend", num: true, value: (h) => h.spend?.usd ?? null, render: (h) => (h.spend ? money(h.spend.usd) : "—") },
];

/** The list under the charts: fewer columns than the download, and a session's id opens its night. */
const nightList = (shown: string, go: (id: string) => (e: MouseEvent) => void): Column<NightRow>[] => [
  { key: "started_at", label: "Started", render: (h) => when(h.started_at) },
  { key: "findings", label: "Findings", num: true, term: "night_checked", value: found, render: (h) => int(found(h)) },
  { key: "scanner_errors", label: "Scanner errors", num: true, term: "scanner_error", value: (h) => h.scanner_errors.length,
    render: (h) => (h.scanner_errors.length ? <span className="status warn">{int(h.scanner_errors.length)}</span> : "0") },
  { key: "draft_prs", label: "Draft PRs", num: true, value: (h) => h.draft_prs.length, render: (h) => int(h.draft_prs.length) },
  { key: "decisions_needed", label: "Decisions", num: true, info: "Questions the session left for a person.",
    render: (h) => (h.decisions_needed ? <span className="status warn">{int(h.decisions_needed)}</span> : "0") },
  { key: "run_id", label: "Session", render: (h) => <a className="mono" href={`/ui/night?run=${encodeURIComponent(h.run_id)}`} aria-current={h.run_id === shown ? "true" : undefined} onClick={go(h.run_id)}>{h.run_id}</a> },
];

/** The nights as a series, oldest on the left: how each night's missions ended, and what it spent, one chart under
 *  the other on one time axis (two measures never share an axis). The list under them opens a night. */
function History({ nights, shown, open }: { nights: Night["history"]; shown: string; open: (id: string) => void }) {
  const go = (id: string) => (e: MouseEvent) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    open(id);
  };
  const byNight = [...nights].reverse();
  const labels = byNight.map((h) => (h.started_at ? new Date(h.started_at).toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short" }) : h.run_id));
  const priced = byNight.some((h) => h.spend);
  const ended = byNight.map((h) => missionCounts(h.mission_counts));
  return (
    <>
      {byNight.length > 1 && (
        <ChartRows
          rows={[
            { title: "Missions, by how they ended", height: 170, label: `Missions per night, stacked by how they ended, for the last ${int(byNight.length)} nights`,
              chart: stackedBars({ labels, format: int, series: missionParts(ended.some((c) => c.OTHER)).map((p) => ({ label: p.label, colour: p.color, values: ended.map((c) => c[p.key] ?? 0) })) }) },
            ...(priced ? [{
              title: <>Conductor spend<InfoTip label="About conductor spend">The conductor lane of the spend ledger between one session&apos;s start and the next.</InfoTip></>,
              height: 110, label: "Conductor spend per night",
              chart: stackedBars({ labels, format: money, series: [{ label: "Spend", colour: neutral(), values: byNight.map((h) => h.spend?.usd ?? null) }] }),
            }] : []),
          ]}
          data={{ id: "nights", title: "Recent nights", columns: NIGHT, rows: nights, keyOf: (h) => h.run_id, note: "Newest first" }}>
          <p>{int(byNight.length)} nights, the oldest on the left.</p>
        </ChartRows>
      )}
      <DataTable label="Nights" columns={nightList(shown, go)} rows={nights} keyOf={(h) => h.run_id} row={(h) => ({ "data-open": h.run_id === shown || undefined })} />
    </>
  );
}

const RUN = { run: "" };

export function NightPage() {
  const { state, push } = useUrlState(RUN);
  const { data, error, loading } = useApi("/audit/night.json", { query: { run: state.run } }, { poll: 300_000 });
  const s = data?.session;
  const newest = data?.history[0];
  const open = (run: string) => { push({ run }); window.scrollTo(0, 0); };
  return (
    <div className="night">
      <PageHead title="Night summary" sub={s && (
        <>{when(s.started_at)} ({ago(s.started_at)}) · <span className="mono">{s.run_id}</span>
          {s.window && ` · window ${s.window.start}–${s.window.end} ${s.window.timezone}`}{s.ended_reason && ` · ended: ${s.ended_reason.replace(/_/g, " ")}`}
          {s.headline && <span className="muted headline">Reported as: “{s.headline}”</span>}</>)} />
      {!data ? (loading ? <div className="empty" role="status">Reading the night&apos;s reports and its spend. This can take a few seconds…</div> : <Waiting error={error} />)
        : !s ? <Empty>No rest sessions recorded yet (reports/conductor/ is empty).</Empty> : (
          <>
            <StaleNote error={error} />
            {newest && s.run_id !== newest.run_id
              ? <p role="status">An earlier night. <a href="/ui/night">Open the latest</a> ({when(newest.started_at)}).</p>
              : olderThan(s.started_at, 36) && <p className="status warn" role="status">⚠ The latest night on record started {ago(s.started_at)}: no session has run since. See <AppLink href="/ui/timers?open=ai-audit-rest">its timer</AppLink>.</p>}
            <Headline s={s} />
            <Grid>
              <Card span={6} title="Needs attention" info="Mission failures grouped by reason, scanners that didn't run, repos the pack loop skipped, and decisions the session left for you.">
                {s.problems.length ? <ul className="problems">{s.problems.map((p, i) => <ProblemItem key={i} p={p} />)}</ul>
                  : <p className="muted">Nothing: every mission completed, every scanner ran and no decisions are pending.</p>}
              </Card>
              <Card span={6} title="Top findings" hint="Confirmed by the session, most severe first."><Top s={s} /></Card>
              <Outcomes s={s} />
              <Card title="Missions" term="mission" hint="One row per mission, from its own result file, what went wrong first."><Missions s={s} /></Card>
              <ClassCoverage />
              <Card title="Recent nights" term="conductor" hint="Open a night from the list to see it above.">
                <History nights={data.history} shown={s.run_id} open={open} />
              </Card>
            </Grid>
          </>
        )}
    </div>
  );
}
