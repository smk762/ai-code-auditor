"use client";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Card, Delta, Empty, Grid, Kpi, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, SEVERITIES, when } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import type { Column } from "@/lib/table";
import { repoWork } from "../marks";
import { PackPanel, PackStatus, place, PrLink } from "../packs";
import { RepoPick, useRepo } from "../repo";
import { GROUP_LABEL, GROUP_TOKEN, OPEN_WORK } from "../show";
import { backlogChange, day, openOf, OUTCOMES, recent, totalOf } from "./trend";
import "../work.css";

type History = Json<"/audit/work/history.json">;
const CLOSED = "resolved,wontfix,duplicate,obsolete";
const FILTERS = { outcome: "", offset: "0" };
const LIMIT = 50;

type Closed = Json<"/audit/work/queue.json">["rows"][number];
/** A severity as a number, critical highest, so a heading sorts by how bad and not by the alphabet. */
const level = (s: string | null | undefined) => { const i = (SEVERITIES as readonly string[]).indexOf(String(s).toUpperCase()); return i < 0 ? null : SEVERITIES.length - i; };
const closedColumns = (panel: ListPanel): Column<Closed>[] => [
  { key: "status_updated_at", label: "Moved", className: "nowrap", info: "When the pack moved to the status it closed with.",
    render: (r) => <span className="muted" title={when(r.status_updated_at)}>{ago(r.status_updated_at)}</span> },
  { key: "outcome", label: "Outcome", className: "nowrap", info: "How the pack closed: resolved with a fix that showed its evidence, wontfix by a decision, a duplicate of another pack, or obsolete because the scanners stopped reporting it.",
    value: (r) => (r.group === "duplicate" ? "duplicate" : r.status),
    render: (r) => <>{r.group === "duplicate" ? <span className="muted">duplicate</span> : <PackStatus value={r.status} />}<PrLink url={r.draft_pr_url} /></> },
  { key: "title", label: "Pack", term: "pack", className: "title", render: (r) => <><RowLink panel={panel} id={r.id}>{r.title}</RowLink><div className="muted mono">{r.id}</div></> },
  { key: "severity", label: "Severity", term: "severity", sort: (r) => level(r.severity), render: (r) => (r.severity ? <Severity value={r.severity} /> : <span className="muted">—</span>) },
  { key: "kind_label", label: "Kind", term: "kind" },
  { key: "location", label: "Location", className: "loc", value: place, render: (r) => <span className="mono">{place(r)}</span> },
];

export function HistoryPage() {
  const [repo, choose] = useRepo();
  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/work/history.json", { query: { repo } });
  const list = useApi("/audit/work/queue.json", { query: { repo, show: f.outcome || CLOSED, sort: "updated", limit: LIMIT, offset } }, { skip: !repo });
  const panel = useListPanel("work-history", list.data?.rows.map((r) => r.id), packUrl);
  const pickRepo = (r: string) => { panel.close(); set({ outcome: "", offset: "" }); choose(r); };

  return (
    <div className="work-page">
      <PageHead title="Work history" sub={data?.trend_at ? `Trend counted ${ago(data.trend_at)}, once a night` : undefined}>
        <div className="toolbar"><RepoPick repos={data?.repos ?? []} value={repo} onChange={pickRepo} /></div>
      </PageHead>
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section>
        : !repo ? <Grid><Repos repos={data.repos} /></Grid>
          : <Trend data={data} />}
      {repo && (
        <Grid>
          <Card title="Closed packs" hint="Last moved first.">
            <div className="toolbar" role="group" aria-label="Filters">
              <Pick label="Outcome" value={f.outcome} onChange={(outcome) => set({ outcome, offset: "" })}
                options={Object.fromEntries(CLOSED.split(",").map((g) => [g, list.data?.counts[g as "resolved"] ?? null]))} />
            </div>
            {list.data && <StaleNote error={list.error} />}
            {!list.data ? <Waiting error={list.error} /> : !list.data.rows.length ? <Empty>No closed packs{f.outcome ? " with this outcome" : ""}.</Empty> : (
              <DataTable tableClass="rows" label="Closed packs" filter={false} columns={closedColumns(panel)} rows={list.data.rows} keyOf={(r) => r.id} row={(r) => rowProps(panel, r.id)} />
            )}
            {list.data && <Pager offset={offset} limit={LIMIT} total={list.data.total} go={(o) => { panel.close(); set({ offset: String(o) }); }} />}
          </Card>
        </Grid>
      )}
      {repo && <SidePanel panel={panel} label="Pack">{(id) => <PackPanel id={id} />}</SidePanel>}
    </div>
  );
}

/** With no repo picked: where the open work is, and the way to a repo's own history. */
function Repos({ repos }: { repos: History["repos"] }) {
  const by = repoWork(repos, { href: (r) => `/ui/work/history?repo=${encodeURIComponent(r)}` });
  return (
    <ChartCard title="Open work by repo" hint="Pick a repo above for its trend and its closed packs." empty="No packs yet: the nightly audit writes them."
      info="Packs still to close in each repo: to do, in flight and unverified, as the pack index has them now."
      label={by.label} chart={by.chart} data={{ id: "repos", columns: by.columns, rows: by.rows, keyOf: (r) => r.repo, note: "Open packs, the repo with the most first" }} />
  );
}

type Week = History["closed"][number];
type Night = History["backlog"][number];
const WEEK: Column<Week>[] = [
  { key: "week", label: "Week of", render: (w) => day(w.week) },
  { key: "resolved", label: "Resolved", num: true, term: "resolved" },
  { key: "wontfix", label: "Wontfix", num: true, term: "wontfix" },
  { key: "obsolete", label: "Obsolete", num: true, term: "obsolete" },
  { key: "total", label: "Total", num: true, value: totalOf },
];
const NIGHT: Column<Night>[] = [
  { key: "date", label: "Night", render: (n) => day(n.date) },
  { key: "todo", label: "To do", num: true, term: "todo" },
  { key: "in_flight", label: "In flight", num: true, term: "in_flight" },
  { key: "unverified", label: "Unverified", num: true, term: "unverified" },
  { key: "open", label: "Open", num: true, value: openOf },
];

function Trend({ data }: { data: History }) {
  const { closed, backlog, repo } = data;
  const four = recent(closed, 4);
  const change = backlogChange(backlog, 28);
  const now = backlog.at(-1);
  return (
    <>
      <Grid label="Headline numbers">
        <Kpi span={4} label="Resolved, last 4 weeks" value={int(four.resolved)} note="closed with a fix" term="resolved" />
        <Kpi span={4} label="Dismissed, last 4 weeks" value={int(four.wontfix + four.obsolete)} note="wontfix or obsolete"
          info="Packs closed without a fix: someone decided against fixing it (wontfix), or the scanners stopped reporting it (obsolete)." />
        <Kpi span={4} label="Open at the last count" value={now ? int(openOf(now)) : "—"}
          note={change ? <><Delta n={change.by} /> since {day(change.since)}</> : "to do, in flight and unverified"}
          info="Packs still to close at the latest nightly count: to do, in flight and unverified together." />
      </Grid>
      <Grid>
        <ChartCard span={7} title="Closed per week" hint="Packs that left the backlog, by the week they moved and how they closed."
          info="Each bar is a week, named by the day it starts. A pack counts in the week it moved to resolved, wontfix or obsolete."
          empty="No closures recorded yet: the trend is written by the nightly trust refresh."
          label={`Packs closed per week in ${repo}, by outcome`}
          chart={stackedBars({ labels: closed.map((w) => day(w.week)), format: int, series: OUTCOMES.map((o) => ({ label: GROUP_LABEL[o], colour: GROUP_TOKEN[o], values: closed.map((w) => w[o]) })) })}
          data={{ id: "closed", columns: WEEK, rows: closed.toReversed(), keyOf: (w) => w.week, note: "Packs closed per week, the newest week first" }} />
        <ChartCard span={5} title="Open work over time" hint="The backlog each night, split by where its packs stand."
          info="Counted once a night. Packs never touched carry no date they were opened, so nights before the counting began aren't reconstructed."
          empty="Counted each night from the next trust refresh."
          label={`Open packs per night in ${repo}, split into to do, in flight and unverified`}
          chart={stackedBars({ labels: backlog.map((n) => day(n.date)), format: int, series: OPEN_WORK.map((g) => ({ label: GROUP_LABEL[g], colour: GROUP_TOKEN[g], values: backlog.map((n) => n[g as "todo"]) })) })}
          data={{ id: "backlog", columns: NIGHT, rows: backlog.toReversed(), keyOf: (n) => n.date, note: "Open packs per night, the newest night first" }}>
          {backlog.length === 1 && backlog[0] && `Counting since ${day(backlog[0].date)}: a trend shows from the second night.`}
        </ChartCard>
      </Grid>
    </>
  );
}
