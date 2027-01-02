"use client";
// The tasks worth a daytime session (GET /audit/work/triage, MCP triage_list), each picked up through the hand-off.
import { useMemo, useState } from "react";
import { AppLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { DataTable } from "@/components/DataTable";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Dot } from "@/components/marks";
import { Pager } from "@/components/Pager";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Empty, Grid, InfoTip, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, plural, severityLevel, until, when } from "@/lib/format";
import { define, type Term } from "@/lib/glossary";
import { decisionUrl, packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { series, type Token } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { unfence } from "@/lib/untrusted";
import { Defs } from "../marks";
import { REPORTED } from "../reported";
import "../work.css";

type Triage = Json<"/audit/work/triage">;
type Task = Triage["tasks"][number];
/** A task with its text out of the blocks an agent reads it in. */
const plain = (t: Task): Task => ({ ...t, path: unfence(t.path), title: unfence(t.title), asked: unfence(t.asked) });
type Kind = Task["kind"];

const LIMIT = 50;
const KINDS: readonly (readonly [Kind, string, string])[] = [
  ["urgent", "Urgent", "one critical or high pack"],
  ["file", "One file, many packs", "several packs that one PR could clear"],
  ["person", "Needs a person", "the nightly loop may not change these, so they wait for you"],
  ["decide", "Needs your decision", "agents refused these, and wait for you to choose"],
];
const NAME = Object.fromEntries(KINDS.map(([k, label]) => [k, label])) as Record<Kind, string>;
// a kind's colour (the same in the chart and on its switch) and its glossary term
const TOKEN: Record<Kind, Token> = { urgent: series(0), file: series(1), person: series(2), decide: series(3) };
const TERM: Record<Kind, Term> = { urgent: "task_urgent", file: "task_file", person: "task_person", decide: "task_decide" };
const KIND_DEFS = KINDS.map(([k, label]) => ({ name: label, token: TOKEN[k], text: define(TERM[k]) }));

type RepoTasks = Triage["repos"][number];
const tasksOf = (r: RepoTasks) => r.urgent + r.file + r.person + r.decide;
const REPO_COLUMNS: Column<RepoTasks>[] = [
  { key: "repo", label: "Repo", render: (r) => <a href={`/ui/work/triage?repo=${encodeURIComponent(r.repo)}`}>{r.repo}</a> },
  ...KINDS.map(([k, label]): Column<RepoTasks> => ({ key: k, label, num: true, term: TERM[k] })),
  { key: "tasks", label: "Tasks", num: true, value: tasksOf },
];

/** The list's orders, as the route names them: "" is the most worth doing first. */
const SORTS = { "": "most worth doing", expires: "expires soonest", oldest: "oldest report" };
type Sort = keyof typeof SORTS;
export const isSort = (s: string): s is Sort => Object.hasOwn(SORTS, s);

const TOP_REPOS = 6; // drawn in the chart, as on the pack list; the table behind it has every repo

/** Which repos hold the tasks, and of which kinds: one bar per repo, the one with the most first. Past TOP_REPOS the
 *  rest are one last bar, so the chart never pushes the tasks under it off the screen. */
function ByRepo({ repos }: { repos: Triage["repos"] }) {
  const rows = [...repos].sort((a, b) => tasksOf(b) - tasksOf(a));
  return (
    <ChartCard title="Tasks by repo" info={<Defs rows={KIND_DEFS} />} hint="Where a daytime session is most worth it, by kind of task."
      label={`Triage tasks per repo, by kind${rows[0] ? `; the most are in ${rows[0].repo}, ${int(tasksOf(rows[0]))}` : ""}`}
      chart={stackedBars({ horizontal: true, top: TOP_REPOS, labels: rows.map((r) => r.repo), format: int, series: KINDS.map(([k, label]) => ({ label, colour: TOKEN[k], values: rows.map((r) => r[k]) })) })}
      data={{ id: "repos", columns: REPO_COLUMNS, rows, keyOf: (r) => r.repo, note: "Tasks per repo, whatever the filters below" }}>
      {rows.length > TOP_REPOS && `The ${TOP_REPOS} repos with the most tasks; the rest are added up.`}
    </ChartCard>
  );
}

const taskColumns = (busy: boolean, handOff: (ids: string[], repo: string, named: boolean) => unknown): Column<Task>[] => [
  { key: "severity", label: "Severity", info: "The severity of the task's most severe pack.", first: "desc", sort: (t) => severityLevel(t.severity), render: (t) => (t.severity ? <Severity value={t.severity} /> : "—") },
  { key: "task", label: "Task", className: "title", value: (t) => [t.packs === 1 ? t.title : t.path, t.repo, t.why].filter(Boolean).join(" · "), render: (t) => (
    <><TaskName task={t} />
      <div className="muted mono">{t.repo}{t.path && t.packs === 1 && <> · {t.path}</>}</div>
      {t.why && <div className="muted">{t.why}</div>}
      {t.reported.length > 0 && <div className="muted">Agents refused it: {t.reported.map((c) => REPORTED[c] ?? c).join("; ")}</div>}
      {t.asked && <div>{t.asked}</div>}
      {t.kind === "decide" && <AppLink href={decisionUrl(t.ids[0] ?? "")}>Decide it</AppLink>}</>
  ) },
  { key: "kind", label: "Kind", className: "wide", info: <Defs rows={KIND_DEFS} />, value: (t) => NAME[t.kind] },
  { key: "packs", label: "Packs", num: true, className: "packs", info: "How many open packs the task holds. For a task of several, the bar splits them by severity.",
    render: (t) => <>{int(t.packs)}{t.packs > 1 && <StackBar parts={SEVERITY_PARTS} counts={t.by_severity} />}</> },
  { key: "seen", label: "Reported", className: "wide nowrap", info: "When a scan or review last reported the finding. For a task of several packs, the one reported longest ago.",
    value: (t) => t.seen_at || null, render: (t) => <span title={when(t.seen_at)}>{ago(t.seen_at)}</span> },
  { key: "expires", label: "Expires", className: "nowrap", info: "When the first of the task's packs may be closed for age, unless it is reported again. A dash: age closes none of them, or they wait for your decision, which stops the clock.",
    value: (t) => t.expires_at || null, render: (t) => (t.expires_at ? <span title={when(t.expires_at)}>{until(t.expires_at)}</span> : "—") },
  { key: "pick", label: "Pick up", className: "nowrap", sort: false, value: () => null, render: (t) => (
    <button type="button" className="secondary" disabled={busy}
      aria-label={`Hand over ${t.packs === 1 ? t.ids[0] : t.path}`}
      onClick={() => { void handOff(t.ids, t.repo, t.kind === "decide"); window.scrollTo(0, 0); }}>
      {t.packs > t.ids.length ? `Hand over the first ${int(t.ids.length)}` : "Hand over"}</button>
  ) },
];
export const isKind = (k: string): k is Kind => KINDS.some(([key]) => key === k);

export function TriagePage() {
  const { state: f, set } = useUrlState({ repo: "", kind: "", sort: "", offset: "0" });
  const kind = isKind(f.kind) ? f.kind : "";
  const sort = isSort(f.sort) ? f.sort : "";
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/work/triage", { query: { repo: f.repo, kind, sort, limit: LIMIT, offset } });
  const { state: hand, handOff, close } = useHandoff();
  const go = (patch: { repo?: string; kind?: string; sort?: string; offset?: string }) => { close(); set({ offset: "", ...patch }); };
  // The repos are the same whatever the filters, so the last answer's stay while the next is on its way: the chart
  // over the switches would otherwise leave the page at every click and move them from under the pointer.
  const [last, setLast] = useState<Triage>();
  if (data && data !== last) setLast(data);
  const repos = (data ?? last)?.repos ?? [];
  const tasks = useMemo(() => data?.tasks.map(plain) ?? [], [data]);

  return (
    <div className="work-page">
      <PageHead title="Triage" sub="The tasks most worth a daytime session, so the nightly loop has less to do." />
      {repos.length > 1 && <Grid><ByRepo repos={repos} /></Grid>}
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <label>Repo{" "}
            <select value={f.repo} onChange={(e) => go({ repo: e.target.value })}>
              <option value="">all repos</option>
              {f.repo && !repos.some((r) => r.repo === f.repo) && <option value={f.repo}>{f.repo}</option>}
              {repos.map((r) => <option key={r.repo} value={r.repo}>{r.repo} ({plural(tasksOf(r), "task")})</option>)}
            </select>
          </label>
          {/* The headings sort the page in view; this sorts the whole list on the server. */}
          <Pick label="Order" value={sort} onChange={(v) => go({ sort: v })} options={{ "": null, expires: null, oldest: null }} names={SORTS} all={null} />
        </div>
        <div className="filters show" role="group" aria-label="Kinds of task">
          <span className="muted">Show<InfoTip label="About the kinds of task"><Defs rows={KIND_DEFS} /></InfoTip></span>
          {KINDS.map(([k, label]) => (
            <button key={k} type="button" aria-pressed={kind === k} onClick={() => go({ kind: kind === k ? "" : k })}>
              <Dot token={TOKEN[k]} />{label}{data && <span className="n"> {int(data.counts[k] ?? 0)}</span>}
            </button>
          ))}
        </div>
        <HandoffBox state={hand} close={close} />
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.tasks.length ? (
          <Empty>Nothing to triage here. <a href={`/ui/work${f.repo ? `?repo=${encodeURIComponent(f.repo)}` : ""}`}>The pack list</a> has any smaller packs.</Empty>
        ) : (
          <DataTable tableClass="rows" label="Tasks" filter={false} columns={taskColumns(hand.busy, handOff)} rows={tasks} keyOf={(t) => `${t.kind}:${t.ids[0]}`} />
        )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </section>
    </div>
  );
}

/** One pack by its title; several by the file they share, linking to them in the pack list. */
function TaskName({ task: t }: { task: Task }) {
  if (t.packs === 1) return <a href={packUrl(t.ids[0] ?? "")}>{t.title}</a>;
  return <a className="mono" href={`/ui/work?repo=${encodeURIComponent(t.repo)}&q=${encodeURIComponent(t.path)}`}>{t.path}</a>;
}
