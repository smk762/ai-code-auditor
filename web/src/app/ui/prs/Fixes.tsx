"use client";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { DataTable } from "@/components/DataTable";
import { type Part, StackBar } from "@/components/StackBar";
import { Card, Kpi, PageHead, Pick, StaleNote } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { define } from "@/lib/glossary";
import { css, neutral, series, status } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { agentTokens } from "../agents/agent";
import { Code, NotYet, PrLink, Tag } from "../trust/parts";
import "./prs.css";

type Fixes = Json<"/audit/prs/fixes.json">;
type Fix = Fixes["fixes"][number];
type Outcome = Fix["outcome"];

const START = { days: "30", agent: "", outcome: "", offset: "0" };
const LIMIT = 50;
const WAS: Record<string, string> = { red: "red CI", conflict: "merge conflict", review: "review missing" };
const OUTCOME: Record<Outcome, { label: string; tone: "" | "ok" | "warn"; title: string }> = {
  cleared: { label: "unblocked", tone: "ok", title: "the PR merged, stayed green, or got as far as its review" },
  still_blocked: { label: "still blocked", tone: "warn", title: "the session finished, and the PR stayed blocked" },
  handed_over: { label: "needs a person", tone: "warn", title: "the session couldn't fix it" },
  failed: { label: "session failed", tone: "warn", title: "the session ended in an error" },
  closed: { label: "PR closed", tone: "", title: "the PR was closed without merging" },
  waiting: { label: "waiting for CI", tone: "", title: "pushed; CI hasn't finished" },
  unknown: { label: "not recorded", tone: "", title: "from before PR states were logged, or its provider refused the session" },
};
const pct = (x: number | null) => (x == null ? "—" : `${Math.round(x * 100)}%`);
/** A duration in hours: minutes below an hour, decided on the rounded minutes so 0.995 h reads "1.0 h", not "60 min". */
const hours = (h: number | null) => {
  if (h == null) return "—";
  const m = Math.round(h * 60);
  return m < 60 ? `${m} min` : `${h.toFixed(1)} h`;
};

function Result({ of: f }: { of: Fix }) {
  const o = OUTCOME[f.outcome];
  return <Tag tone={o.tone} title={o.title}>{o.label}</Tag>;
}

const BOT: Record<Fixes["bots"][number]["works"], string> = {
  conflict: "Conflict resolution bot", red: "Red CI bot", review: "Review bot", green: "Merge bot", issues: "Issues audit bot",
};

type Bot = Fixes["bots"][number];
const passCount = (b: Bot) => (b.last_pass ? `${int(b.last_pass.looked_at)}${b.last_pass.held ? ` (${int(b.last_pass.held)} held)` : ""}${b.last_pass.merged.length ? ` (${int(b.last_pass.merged.length)} merged)` : ""}${b.last_pass.closable.length ? ` (${int(b.last_pass.closable.length)} closable)` : ""}` : null);
const BOTS: Column<Bot>[] = [
  { key: "bot", label: "Bot", value: (b) => BOT[b.works] },
  { key: "status", label: "State", info: "On, or why it is off or held back.", render: (b) => <Tag tone={b.status === "ok" ? "ok" : b.enabled ? "warn" : ""} title={b.why}>{b.status === "ok" ? "on" : b.status}</Tag> },
  { key: "last_pass", label: "Last pass", value: (b) => b.last_pass?.started_at ?? null, render: (b) => (b.last_pass ? <span className="nowrap" title={b.last_pass.started_at}>{ago(b.last_pass.started_at)}</span> : "not yet") },
  { key: "looked_at", label: "PRs or issues", num: true, info: <>How many it looked at on its last pass. <b>Held</b>: another session has the pull request ({define("lease")}) <b>Closable</b>: {define("closable")}</>,
    value: (b) => b.last_pass?.looked_at ?? null, render: (b) => passCount(b) ?? "—" },
  { key: "why", label: "Started nothing because", wide: true, value: (b) => b.last_pass?.stopped || b.why || null, render: (b) => <span className="long">{b.last_pass?.stopped || b.why || "—"}</span> },
];
type Wait = { url: string; why: string; bot: string };
const WAITS: Column<Wait>[] = [
  { key: "url", label: "PR", render: (w) => <PrLink url={w.url} /> },
  { key: "bot", label: "Bot" },
  { key: "why", label: "Why it waits", wide: true, render: (w) => <span className="long">{w.why}</span> },
];

function Crew({ of: bots }: { of: Fixes["bots"] }) {
  const waiting = bots.flatMap((b) => (b.last_pass?.waiting ?? []).map((w) => ({ ...w, bot: BOT[b.works] })));
  return (
    <Card title="Cleanup crew" term="cleanup_crew" hint="Each bot's last pass, and the pull requests it left for later. The merge bot asks the server for each green PR; the server decides.">
      <DataTable id="crew" columns={BOTS} rows={bots} keyOf={(b) => b.bot} empty="No bots." />
      <DataTable id="waiting" columns={WAITS} rows={waiting} keyOf={(w) => `${w.bot} ${w.url}`} empty="No PR is waiting." />
    </Card>
  );
}

/** How the sessions ended, in a fixed order: a state's colour where it is one. Closed and not recorded say nothing
 *  about the session, so they share the grey and are told apart in the words under the bar. */
const ENDED: Part[] = [
  { key: "cleared", label: "unblocked", color: status("ok") }, { key: "still_blocked", label: "still blocked", color: status("warn") },
  { key: "handed_over", label: "needs a person", color: series(6) }, { key: "failed", label: "session failed", color: status("critical") },
  { key: "waiting", label: "waiting for CI", color: series(0) }, { key: "other", label: "PR closed or not recorded", color: neutral() },
];

const FIX: Column<Fix>[] = [
  { key: "pr", label: "PR", value: (f) => `${f.repo}#${f.number}`, render: (f) => <ExtLink href={f.url}>{f.repo}#{f.number}</ExtLink> },
  { key: "was", label: "Problem", info: "What blocked the pull request when the session was sent: red CI, a merge conflict or a missing review.", value: (f) => WAS[f.was] ?? f.was },
  { key: "outcome", label: "Result", info: <>What became of the pull request after the session. <b>Unblocked</b>: {define("fix_cleared")} <b>Needs a person</b>: {define("handed_over")}</>,
    value: (f) => OUTCOME[f.outcome].label, render: (f) => <Result of={f} /> },
  { key: "agent", label: "Agent", render: (f) => <Code>{f.agent}</Code> },
  { key: "started_at", label: "Started", render: (f) => <span className="nowrap" title={f.started_at}>{ago(f.started_at)}</span> },
  { key: "blocked_hours", label: "Blocked", num: true, info: "From when the pull request was first seen blocked to when it was green or merged.", render: (f) => hours(f.blocked_hours) },
  { key: "minutes", label: "Session (min)", num: true, render: (f) => `${Math.round(f.minutes)} min` },
  { key: "usd", label: "Cost", num: true, info: "What the API billed for the session. A session billed to a subscription plan says “plan”: no money was spent on it.",
    value: (f) => (f.billing === "plan" ? null : f.usd), render: (f) => (f.billing === "plan" ? "plan" : money(f.usd)) },
  { key: "result", label: "What it did", wide: true, render: (f) => <div className="long">{f.result}</div> },
];

type Agent = Fixes["agents"][number];
const AGENT: Column<Agent>[] = [
  { key: "agent", label: "Agent" },
  { key: "sessions", label: "Sessions", num: true },
  { key: "prs", label: "PRs", num: true },
  { key: "cleared", label: "Worked", num: true, term: "fix_cleared" },
  { key: "judged", label: "With a known result", num: true, info: "Sessions that ended unblocked, still blocked, handed to a person or failed. One still waiting for CI, or not recorded, is not counted either way." },
  { key: "cleared_rate", label: "Share that worked", num: true, render: (a) => pct(a.cleared_rate) },
  { key: "blocked_hours_median", label: "Median blocked (h)", num: true, render: (a) => hours(a.blocked_hours_median) },
  { key: "usd", label: "Cost", num: true, render: (a) => money(a.usd) },
  { key: "usd_per_cleared", label: "Per PR unblocked", num: true, render: (a) => (a.usd_per_cleared == null ? "—" : money(a.usd_per_cleared)) },
];

/** Each agent's sessions that worked, of those with a known result, as a filled share with the two counts in words:
 *  the report gives the counts and no interval, so none is drawn. */
function Worked({ agents }: { agents: Fixes["agents"] }) {
  const colour = agentTokens(agents.map((a) => a.agent));
  return (
    <div className="bars worked" id="agents">
      {agents.map((a) => (
        <div key={a.agent}>
          <div className="top"><span className="name mono">{a.agent}</span>
            <span className="amount">{a.judged ? <>{int(a.cleared)} of {int(a.judged)} worked · {pct(a.cleared_rate)}</> : "no session with a known result"}</span></div>
          <div className="track of-cap" role="img" aria-label={a.judged ? `${int(a.cleared)} of ${int(a.judged)} sessions worked` : "no session with a known result"}>
            <div className="fill" style={{ width: `${a.judged ? Math.min(1, a.cleared / a.judged) * 100 : 0}%`, background: css(colour[a.agent] ?? neutral()) }} />
          </div>
        </div>
      ))}
    </div>
  );
}

/** What agents did about blocked agent PRs, and whether it worked: Pull requests' third tab. */
export function FixesPage() {
  const { state, set } = useUrlState(START);
  const offset = Math.max(0, Number(state.offset) || 0);
  const days = [7, 30, 90].includes(Number(state.days)) ? Number(state.days) : 30;
  // `in` is true for inherited keys (constructor, toString, __proto__), so a ?outcome= of one of those would be sent.
  const outcome = Object.hasOwn(OUTCOME, state.outcome) ? (state.outcome as Outcome) : "";
  const { data: d, error } = useApi("/audit/prs/fixes.json", { query: { days, agent: state.agent, outcome, limit: LIMIT, offset } });
  return (
    <div className="trust pr-trust" id="pr-fixes">
      <PageHead title="PR fixes" sub="sessions sent to agent PRs with red CI, a merge conflict or no review">
        <Pick label="Period" value={String(days)} onChange={(v) => set({ days: v, offset: "0" })} all={null}
          options={{ 7: null, 30: null, 90: null }} names={{ 7: "7 days", 30: "30 days", 90: "90 days" }} />
      </PageHead>
      {!d ? <NotYet error={error} /> : (
        <div className="grid">
          {error && <div className="span-12"><StaleNote error={error} /></div>}
          <Kpi label="PRs unblocked" term="fix_cleared" value={int(d.blocked.cleared)} note={`${int(d.blocked.open)} blocked now · ${int(d.blocked.cleared_without_session)} unblocked without one of these sessions`} />
          <Kpi label="Median time blocked" value={hours(d.blocked.hours_median)} note="from first seen blocked to green or merged" />
          <Kpi label="Sessions that worked" info="Sessions that unblocked their pull request, of those with a known result. One still waiting for CI, or not recorded, counts neither way." value={pct(d.totals.cleared_rate)} note={`${int(d.totals.cleared)} of ${int(d.totals.judged)} with a known result`} />
          <Kpi label="API cost per PR unblocked" info="What the API billed for these sessions, divided by the pull requests they unblocked. Sessions billed to a subscription plan cost nothing here." value={d.totals.usd_per_cleared == null ? "—" : money(d.totals.usd_per_cleared)} note={`${money(d.totals.usd)} in all`} />
          <Card span={6} title="How the sessions ended" term="fix_cleared" hint={`${int(d.totals.sessions)} sessions in ${int(d.days)} days.`}>
            {!d.totals.sessions ? <p className="muted">No sessions in this period.</p>
              : <div className="ended"><StackBar legend parts={ENDED} counts={{ cleared: d.totals.cleared, still_blocked: d.totals.still_blocked, handed_over: d.totals.handed_over, failed: d.totals.failed, waiting: d.totals.waiting, other: d.totals.closed + d.totals.unknown }} /></div>}
            {!!(d.totals.closed + d.totals.unknown) && <p className="hint">{int(d.totals.closed)} PR closed without merging · {int(d.totals.unknown)} not recorded</p>}
          </Card>
          <Card span={6} title="Worked, by agent" info="The share of an agent's sessions that worked is also kept in the trust report and its history. It doesn't change any agent's rank."
            hint="Sessions that unblocked their pull request, of those with a known result.">
            {!d.agents.length ? <p className="muted" id="agents">No sessions in this period.</p> : (
              <>
                <Worked agents={d.agents} />
                <div className="chart-foot"><p>Few sessions make a share uncertain: read the counts.</p>
                  <ViewData id="agents" title="PR fix sessions by agent" columns={AGENT} rows={d.agents} keyOf={(a) => a.agent} note={`The last ${int(d.days)} days`} /></div>
              </>
            )}
          </Card>
          <Card title="Sessions" hint="One row per session sent to a blocked agent pull request, newest first.">
            <div className="toolbar" role="group" aria-label="Filters">
              <Pick label="Agent" value={state.agent} onChange={(v) => set({ agent: v, offset: "0" })}
                options={Object.fromEntries(d.agents.map((a) => [a.agent, a.sessions]))} names={Object.fromEntries(d.agents.map((a) => [a.agent, a.agent]))} />
              <Pick label="Result" value={outcome} onChange={(v) => set({ outcome: v, offset: "0" })}
                options={Object.fromEntries(Object.keys(OUTCOME).map((o) => [o, d.totals[o as Outcome]]))}
                names={Object.fromEntries(Object.entries(OUTCOME).map(([k, o]) => [k, o.label]))} />
            </div>
            <DataTable id="fixes" filter={false} columns={FIX} rows={d.fixes} keyOf={(f) => `${f.url} ${f.started_at}`} empty="No sessions match." />
            <Pager offset={offset} limit={LIMIT} total={d.total} go={(o) => set({ offset: String(o) })} />
          </Card>
          <Crew of={d.bots} />
        </div>
      )}
    </div>
  );
}
