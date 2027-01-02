"use client";
import { ExtLink } from "@/components/AppLink";
import { ChartCard } from "@/components/ChartCard";
import { CopyLine } from "@/components/Handoff";
import { DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, InfoTip, Kpi, PageHead, Severity, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { apiUrl, type Json, useApi } from "@/lib/api";
import { stackedBars } from "@/lib/charts";
import { ago, int, money, plural, severityLevel, when, words } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { neutral } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { STATUSES } from "../../packs/parts";
import { day, modelLabel, modelToken } from "../../usage/format";
import { PackPanel, PackStatus, PrLink } from "../packs";
import { RepoPick, useRepo } from "../repo";
import { GROUP_TOKEN, groupOf } from "../show";
import { useTyped } from "../typed";
import { acrossBilling, modelColours, modelsOf, nightsInOrder } from "./nights";
import { ProviderErrors } from "./ProviderErrors";
import "../work.css";

type Loop = Json<"/audit/pack-loop.json">;
type Run = NonNullable<Loop["last"]>;

export function PackLoopPage() {
  const { data, error } = useApi("/audit/pack-loop.json", undefined, { poll: 60_000 });
  const last = data?.last;
  const ids = last ? [...new Set(last.outcomes.map((o) => o.id).filter((id) => id !== null))] : undefined;
  const panel = useListPanel("pack-loop", ids, packUrl);
  return (
    <div className="work-page">
      <PageHead title="Pack loop" sub={<>The unattended loop that works packs most severe first, one paid session each · <a href="/ui/timers">when it runs</a> · <a href="/audit/pack-loop.json">JSON</a></>} />
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section> : !last ? <section className="card"><Empty>No run report yet.</Empty></section> : <LastRun run={last} panel={panel} />}
      <Grid>
        {data && <Nights days={data.days} />}
        <ProviderErrors />
      </Grid>
      <div className="part"><h2>Hand work to your own agent</h2><InfoTip term="work_handoff" label="About handing work to an agent" /></div>
      <Grid label="Agent hand-offs">
        <ClearPacks />
        <Unblock />
      </Grid>
      <SidePanel panel={panel} label="Pack">{(id) => <PackPanel id={id} />}</SidePanel>
    </div>
  );
}

type Outcome = Run["outcomes"][number];
type Skip = Run["preflight"][number];
type CiFix = Run["ci"][number];
const packCell = (id: string | null) => (id ? <a href={packUrl(id)} className="mono">{id}</a> : "—");
const SKIPPED: Column<Skip>[] = [
  { key: "id", label: "Pack", term: "pack", render: (s) => packCell(s.id) },
  { key: "repo", label: "Repo" },
  { key: "why", label: "Why it was skipped", wide: true, info: "The pre-flight's reason: the file or the cited lines are gone from dev, or the finding's scanner rule is no longer run or was held for the night." },
];
const CI: Column<CiFix>[] = [
  { key: "url", label: "PR", render: (c) => <ExtLink href={c.url}>{c.url ?? "—"}</ExtLink> },
  { key: "state", label: "CI was", info: "What the loop found on the pull request, such as red checks or a conflict with dev.", render: (c) => words(c.state) },
  { key: "action", label: "Did", info: "What the loop did about it.", render: (c) => words(c.action) },
  { key: "cost_usd", label: "Cost", num: true, render: (c) => money(c.cost_usd) },
];

const outcomeColumns = (panel: ListPanel): Column<Outcome>[] => [
  { key: "pack", label: "Pack", term: "pack", className: "title", value: (o) => [o.title || o.id, o.repo, o.model].filter(Boolean).join(" · "), render: (o) => (
    <>{o.id ? <RowLink panel={panel} id={o.id}>{o.title || o.id}</RowLink> : o.title || "—"}<div className="muted mono">{[o.repo, o.model, o.billing === "plan" ? "plan-billed" : ""].filter(Boolean).join(" · ")}</div></>
  ) },
  { key: "severity", label: "Severity", term: "severity", first: "desc", sort: (o) => severityLevel(o.severity), render: (o) => (o.severity ? <Severity value={o.severity} /> : "—") },
  { key: "status_after", label: "After", className: "nowrap", info: "The pack's status when its session ended. Only the server's check of the patch resolves a pack.",
    render: (o) => <><PackStatus value={o.status_after} /><PrLink url={o.pr_url} /></> },
  { key: "cost_usd", label: "Cost", num: true, info: "What the session cost. A plan-billed session's figure is the tool's own estimate, not money.", render: (o) => money(o.cost_usd) },
  { key: "minutes", label: "Min", num: true, info: "Minutes the session ran.", render: (o) => o.minutes },
  { key: "result", label: "Result", className: "why", info: "The session's own closing line, and under it any breach of the loop's rules on running tests, read from its transcript.",
    value: (o) => [o.result, ...o.breaches].filter(Boolean).join("; "),
    render: (o) => <div className="muted">{o.result}{!!o.breaches.length && <div className="status warn">{o.breaches.join("; ")}</div>}</div> },
];
type Blocked = Json<"/audit/work/unblock">["items"][number];
const BLOCKED: Column<Blocked>[] = [
  { key: "pr", label: "PR", value: (i) => `${i.repo}#${i.number}`, render: (i) => <span className="mono"><ExtLink href={i.url}>{`${i.repo}#${i.number}`}</ExtLink></span> },
  { key: "state", label: "Waits on", info: "What blocks the pull request: red checks, a conflict with dev, or only the pre-merge review.", render: (i) => words(i.state) },
  { key: "author", label: "Opened by", info: "The agent that opened the pull request.", render: (i) => <span className="mono">{i.author}</span> },
  { key: "lease", label: "Lease", term: "lease", value: (i) => (i.lease ? `${i.lease.agent} until ${i.lease.until}` : "free"),
    render: (i) => <span className="muted">{i.lease ? `${i.lease.agent} until ${when(i.lease.until)}` : "free"}</span> },
];

/** How the run's sessions left their packs, as one bar: the statuses in the order a pack moves through them. */
function OutcomeSplit({ outcomes }: { outcomes: readonly Outcome[] }) {
  const counts: Record<string, number> = {};
  for (const o of outcomes) counts[o.status_after || "unknown"] = (counts[o.status_after || "unknown"] ?? 0) + 1;
  const known = (STATUSES as readonly string[]).filter((st) => counts[st]);
  const parts = [...known, ...Object.keys(counts).filter((st) => !known.includes(st)).sort()].map((st) => {
    const group = groupOf(st);
    return { key: st, label: words(st).replace(/^./, (c) => c.toUpperCase()), color: group ? GROUP_TOKEN[group] : neutral() };
  });
  return <div className="split"><StackBar parts={parts} counts={counts} legend /></div>;
}

function LastRun({ run, panel }: { run: Run; panel: ListPanel }) {
  const resolved = run.outcomes.filter((o) => o.status_after === "resolved").length;
  const prs = run.outcomes.filter((o) => o.pr_url).length;
  return (
    <>
      <Grid label="Last run">
        <Kpi label="Last run" value={ago(run.started_at)} note={`stopped: ${run.stopped || "not recorded"}`}
          info="When the loop last started, and why it stopped: its pack limit, the night's budget, the deadline, nothing left to try, or too many sessions in a row ending without a decision." />
        <Kpi label="Packs worked" value={int(run.outcomes.length)} note={`of ${int(run.eligible)} it could take`} term="loop_eligible" />
        <Kpi label="Resolved" value={int(resolved)} note={`${plural(prs, "PR")} opened`} term="resolved" />
        <Kpi label="Spent" value={money(run.spent)} note={run.ci.length ? `${plural(run.ci.length, "CI fix session")} included` : "no CI fix sessions"}
          info="What the run's sessions cost, one paid session per pack. A plan-billed session's figure is the tool's own estimate, not money." />
      </Grid>
      <Grid>
        <Card title="What the last run did" hint={`Started ${when(run.started_at)}. One session per pack, in the order they ran.`}
          info="Each row is one session. The bar counts the packs by the status their session left them in.">
          {!run.outcomes.length ? <Empty>No session ran.</Empty> : (
            <>
              <OutcomeSplit outcomes={run.outcomes} />
              <DataTable tableClass="rows" label="Sessions" columns={outcomeColumns(panel)} rows={run.outcomes} keyOf={(o) => o.id ?? undefined} row={(o) => (o.id ? rowProps(panel, o.id) : undefined)} order={panel.order} />
            </>
          )}
          {(!!run.preflight.length || !!run.ci.length || !!run.held_back.length || !!run.cap_unknown.length) && (
            <ul className="more">
              {run.held_back.map((h) => (
                <li key={h.repo}>{plural(h.packs, "pack")} in {h.repo} waited for open pull requests<InfoTip term="open_pr_cap" label="About packs that waited" />: {h.why}</li>
              ))}
              {run.cap_unknown.map((u) => (
                <li key={`uncounted ${u.repo}`}>The open pull requests in {u.repo} weren&apos;t counted<InfoTip term="open_pr_cap" label="About open pull requests that weren't counted" />: {u.why}</li>
              ))}
              {!!run.preflight.length && (
                <li>{plural(run.preflight.length, "pack")} skipped at pre-flight, at no cost<InfoTip term="preflight" /> ·{" "}
                  <ViewData id="preflight" title="Skipped at pre-flight" label="View skipped packs" columns={SKIPPED} rows={run.preflight} note="Packs the last run skipped before a session, at no cost" /></li>
              )}
              {!!run.ci.length && (
                <li>{plural(run.ci.length, "CI fix session")}<InfoTip term="ci_fix_session" /> ·{" "}
                  <ViewData id="ci" title="CI fix sessions" label="View CI fix sessions" columns={CI} rows={run.ci} note="Sessions the last run started on agent pull requests" /></li>
              )}
            </ul>
          )}
        </Card>
      </Grid>
    </>
  );
}

const CLEAR = { severity: "all", count: "", named: "1" };

/** The hand-off for a person's own agent: both lines come from GET /audit/work/clear-packs. */
function ClearPacks() {
  const [repo, choose] = useRepo();
  const { state: f, set } = useUrlState(CLEAR);
  const [count, setCount] = useTyped(f.count, (text) => set({ count: text }));
  const named = f.named === "1" && !!repo;
  const repos = useApi("/audit/work/history.json");
  const query = { severity: f.severity, count: f.count.trim(), repo: named ? repo : "" };
  const { data, error } = useApi("/audit/work/clear-packs", { query });
  return (
    <Card span={6} title="Clear packs from your own agent" hint="An interactive agent (Claude Code, Cursor) works the repo's packs one at a time, critical and high ones first."
      info="It goes on until the count is reached or nothing is left. Each pack it clears is one the paid loop doesn't work.">
      <div className="toolbar" role="group" aria-label="Clear packs">
        <RepoPick repos={repos.data?.repos ?? []} value={repo} onChange={choose} />
        <label>Severity{" "}
          <select value={f.severity} onChange={(e) => set({ severity: e.target.value })}>
            <option value="all">all</option><option value="critical">critical</option><option value="high">high (critical and high)</option>
            <option value="medium">medium</option><option value="low">low (low and info)</option>
          </select>
        </label>
        <label>Count <input type="text" inputMode="numeric" placeholder="all" size={5} maxLength={10} aria-label="Packs to take, or all" value={count} onChange={(e) => setCount(e.target.value)} /></label>
        <label><input type="checkbox" checked={named} disabled={!repo} onChange={(e) => set({ named: e.target.checked ? "1" : "0" })} /> name the repo (else the agent takes its checkout&apos;s)</label>
      </div>
      {repos.error && <p className="err" role="alert">Could not load the repos: {repos.error}</p>}
      {error && <p className="err how" role="alert">{error}</p>}
      {!data ? !error && <Waiting /> : (
        <>
          <p className="label-line">In any agent, paste this line:</p>
          <CopyLine text={data.instruction} label="Agent instruction" />
          <p className="label-line">In Claude Code with the <a href="/ui/mcp">ai-audit MCP server</a> connected, type this in the repo&apos;s checkout:</p>
          <CopyLine text={data.slash} label="Slash command" rows={1} />
          <details className="tbl"><summary>What the agent will read</summary>
            <p className="hint">Served by <a href={apiUrl("/audit/work/clear-packs", { query: { ...query, format: "text" } })}>GET /audit/work/clear-packs</a>.</p>
            <div className="handoff"><textarea readOnly rows={14} value={data.prompt} aria-label="Full clear-packs instructions" /></div>
          </details>
        </>
      )}
    </Card>
  );
}

/** Blocked agent PRs and the hand-off that unblocks them: both come from GET /audit/work/unblock. */
function Unblock() {
  const { data, error } = useApi("/audit/work/unblock", undefined, { poll: 60_000 });
  return (
    <Card span={6} title="Unblock agent PRs" hint="Agent PRs that are red, conflict with dev, or wait only on the pre-merge review."
      info="A red or conflicting pull request is fixed only by the agent that opened it. One that waits only on the pre-merge review may be taken by any agent, though never by the session that wrote it.">
      {error && <p className="err" role="alert">{error}</p>}
      {!data ? !error && <Waiting /> : (
        <>
          <p className="label-line">In your agent, paste this line:</p>
          <CopyLine text={data.instruction} label="Unblock instruction" />
          {!data.items.length ? <Empty>No agent PR is blocked.</Empty> : (
            <DataTable label="Blocked PRs" columns={BLOCKED} rows={data.items} keyOf={(i) => i.url} />
          )}
          <details className="tbl"><summary>What the agent will read</summary>
            <p className="hint">Served by <a href={apiUrl("/audit/work/unblock", { query: { format: "text" } })}>GET /audit/work/unblock</a>.</p>
            <div className="handoff"><textarea readOnly rows={14} value={data.prompt} aria-label="Full unblock instructions" /></div>
          </details>
        </>
      )}
    </Card>
  );
}

type Day = Loop["days"][number];
const NIGHT: Column<Day>[] = [
  { key: "date", label: "Night", render: (d) => day(d.date, true) },
  { key: "sessions", label: "Sessions", num: true, info: "Sessions that ran and cost something, one per pack." },
  { key: "resolved", label: "Resolved", num: true, term: "resolved" },
  { key: "prs", label: "PRs", num: true, info: "Sessions that ended with a pull request open." },
  { key: "by_model", label: "Resolved by model", info: "For each model that ran that night: the sessions that resolved their pack, of the sessions it ran.",
    value: (d) => Object.entries(d.by_model).map(([m, t]) => `${modelLabel(m.split("/").at(-1) ?? m)} ${t.resolved}/${t.sessions}`).join(" · ") },
  { key: "spent", label: "Spent", num: true, render: (d) => money(d.spent) },
  { key: "preflight_skipped", label: "Skipped at pre-flight", num: true, term: "preflight" },
  { key: "attempts", label: "Attempts", num: true, info: "Sessions tried, counting the ones a plan refused for usage.", value: (d) => acrossBilling(d, "attempts") },
  { key: "limited", label: "Refused", num: true, info: "Plan-billed sessions the plan refused for usage.", value: (d) => acrossBilling(d, "limited") },
  { key: "errors", label: "Errors", num: true, info: "Sessions that ended in an error.", value: (d) => acrossBilling(d, "errors") },
  { key: "mean_min", label: "Mean minutes", info: "Minutes per session, for each way the night's sessions were billed.",
    value: (d) => Object.entries(d.by_billing).filter(([, b]) => b.mean_min != null).map(([k, b]) => `${k} ${b.mean_min}`).join(" · ") },
];
const TOP_MODELS = 7; // the palette has eight colours: past seven models the rest are one grey series

/** The last nights as two pictures on the same days: what the sessions achieved, and what they cost by model. */
function Nights({ days }: { days: Loop["days"] }) {
  const nights = nightsInOrder(days);
  const labels = nights.map((n) => day(n.date));
  const models = modelsOf(days);
  const named = models.slice(0, TOP_MODELS), rest = models.slice(TOP_MODELS);
  const colours = modelColours(named, modelToken);
  const spent = (d: Day | undefined, ms: readonly string[]) => (d ? ms.reduce((a, m) => a + (d.by_model[m]?.spent ?? 0), 0) : null);
  const newest = days.toSorted((a, b) => b.date.localeCompare(a.date));
  const gaps = nights.filter((n) => !n.night).length;
  const spendColumns: Column<Day>[] = [
    { key: "date", label: "Night", render: (d) => day(d.date, true) },
    ...models.map((m): Column<Day> => ({ key: m, label: modelLabel(m.split("/").at(-1) ?? m), num: true, value: (d) => d.by_model[m]?.spent ?? 0, render: (d) => money(d.by_model[m]?.spent ?? 0) })),
    { key: "spent", label: "Night's total", num: true, render: (d) => money(d.spent) },
  ];
  const missing = !!gaps && `${plural(gaps, "night")} with no bar never ran.`;
  return (
    <>
      <ChartCard span={7} title="Sessions per night" hint="How many paid sessions ran each night, and how many resolved their pack."
        info="A session is one paid agent run on one pack. Resolved means the server's check of the patch closed the pack; the rest ended with a PR still open, a pack judged wrong or blocked, or no decision."
        empty="No sessions in the last 14 days." label="Pack-loop sessions per night, split into those that resolved their pack and those that did not"
        chart={stackedBars({ labels, format: int, series: [
          { label: "Resolved", colour: GROUP_TOKEN.resolved, values: nights.map((n) => n.night?.resolved ?? null) },
          { label: "Not resolved", colour: neutral(), values: nights.map((n) => (n.night ? Math.max(0, n.night.sessions - n.night.resolved) : null)) },
        ] })}
        data={{ id: "nights", columns: NIGHT, rows: newest, keyOf: (d) => d.date, note: "Nights the loop ran, the newest first; a night that never ran has no row" }}>
        {missing}
      </ChartCard>
      <ChartCard span={5} title="Spend per night, by model" hint="What each night's sessions cost, by the model that ran them."
        info="A plan-billed session's figure is the tool's own estimate, not money. The night's total is in the table."
        empty="No sessions in the last 14 days." label="Pack-loop spend per night, stacked by model"
        chart={stackedBars({ labels, format: money, tick: (n) => `$${n.toLocaleString()}`, series: [
          ...named.map((m, i) => ({ label: modelLabel(m.split("/").at(-1) ?? m), colour: colours[i], values: nights.map((n) => spent(n.night, [m])) })),
          ...(rest.length ? [{ label: "Other models", colour: neutral(), values: nights.map((n) => spent(n.night, rest)) }] : []),
        ] })}
        data={{ id: "spend", columns: spendColumns, rows: newest, keyOf: (d) => d.date, note: "US dollars per night and model, the newest night first" }} />
    </>
  );
}
