"use client";
import { ExtLink } from "@/components/AppLink";
import { Pager } from "@/components/Pager";
import { Card, Kpi, PageHead, Pick, StaleNote } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { Code, NotYet, PrLink, Table, Tag } from "../trust/parts";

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
const hours = (h: number | null) => (h == null ? "—" : h < 1 ? `${Math.round(h * 60)} min` : `${h.toFixed(1)} h`);

function Result({ of: f }: { of: Fix }) {
  const o = OUTCOME[f.outcome];
  return <Tag tone={o.tone} title={o.title}>{o.label}</Tag>;
}

const BOT: Record<Fixes["bots"][number]["works"], string> = {
  conflict: "Conflict resolution bot", red: "Red CI bot", review: "Review bot", green: "Merge bot", issues: "Issues audit bot",
};

function Crew({ of: bots }: { of: Fixes["bots"] }) {
  const waiting = bots.flatMap((b) => (b.last_pass?.waiting ?? []).map((w) => ({ ...w, bot: BOT[b.works] })));
  return (
    <Card title="Cleanup crew" hint="Each PR bot looks every 5 minutes and works one kind of agent PR. The merge bot asks the server for each green PR; the server decides. Once a day the issues audit bot looks for open issues that are already fixed or stale.">
      <Table id="crew" heads={["Bot", "State", "Last pass", { num: "PRs or issues" }, "Started nothing because"]} rows={bots} keyOf={(b) => b.bot}
        empty="No bots." cells={(b) => [BOT[b.works], <Tag key="" tone={b.status === "ok" ? "ok" : b.enabled ? "warn" : ""} title={b.why}>{b.status === "ok" ? "on" : b.status}</Tag>,
          b.last_pass ? <span key="" className="nowrap" title={b.last_pass.started_at}>{ago(b.last_pass.started_at)}</span> : "not yet",
          b.last_pass ? `${int(b.last_pass.looked_at)}${b.last_pass.held ? ` (${int(b.last_pass.held)} held)` : ""}${b.last_pass.merged.length ? ` (${int(b.last_pass.merged.length)} merged)` : ""}${b.last_pass.closable.length ? ` (${int(b.last_pass.closable.length)} closable)` : ""}` : "—",
          <span key="" className="long">{b.last_pass?.stopped || b.why || "—"}</span>]} />
      <Table id="waiting" heads={["PR", "Bot", "Why it waits"]} rows={waiting} keyOf={(w) => `${w.bot} ${w.url}`}
        empty="No PR is waiting." cells={(w) => [<PrLink key="" url={w.url} />, w.bot, <span key="" className="long">{w.why}</span>]} />
    </Card>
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
    <div className="trust" id="pr-fixes">
      <PageHead title="PR fixes" sub="sessions sent to agent PRs with red CI, a merge conflict or no review">
        <Pick label="Period" value={String(days)} onChange={(v) => set({ days: v, offset: "0" })} all={null}
          options={{ 7: null, 30: null, 90: null }} names={{ 7: "7 days", 30: "30 days", 90: "90 days" }} />
      </PageHead>
      {!d ? <NotYet error={error} /> : (
        <div className="grid">
          {error && <div className="span-12"><StaleNote error={error} /></div>}
          <Kpi label="PRs unblocked" value={int(d.blocked.cleared)} note={`${int(d.blocked.open)} blocked now · ${int(d.blocked.cleared_without_session)} unblocked without one of these sessions`} />
          <Kpi label="Median time blocked" value={hours(d.blocked.hours_median)} note="from first seen blocked to green or merged" />
          <Kpi label="Sessions that worked" value={pct(d.totals.cleared_rate)} note={`${int(d.totals.cleared)} of ${int(d.totals.judged)} with a known result`} />
          <Kpi label="API cost per PR unblocked" value={d.totals.usd_per_cleared == null ? "—" : money(d.totals.usd_per_cleared)} note={`${money(d.totals.usd)} in all`} />
          <Card title="Sessions" hint="A session counts as unblocking its PR only when the PR then merges or stays green, or a red or conflicting one is left waiting only on its review.">
            <div className="toolbar" role="group" aria-label="Filters">
              <Pick label="Agent" value={state.agent} onChange={(v) => set({ agent: v, offset: "0" })}
                options={Object.fromEntries(d.agents.map((a) => [a.agent, a.sessions]))} names={Object.fromEntries(d.agents.map((a) => [a.agent, a.agent]))} />
              <Pick label="Result" value={outcome} onChange={(v) => set({ outcome: v, offset: "0" })}
                options={Object.fromEntries(Object.keys(OUTCOME).map((o) => [o, d.totals[o as Outcome]]))}
                names={Object.fromEntries(Object.entries(OUTCOME).map(([k, o]) => [k, o.label]))} />
            </div>
            <Table id="fixes" heads={["PR", "Problem", "Result", "Agent", "Started", { num: "Blocked" }, { num: "Session" }, { num: "Cost" }, "What it did"]}
              rows={d.fixes} keyOf={(f) => `${f.url} ${f.started_at}`} empty="No sessions match."
              cells={(f) => [<ExtLink key="" href={f.url}>{f.repo}#{f.number}</ExtLink>, WAS[f.was] ?? f.was, <Result key="" of={f} />,
                <Code key="">{f.agent}</Code>, <span key="" className="nowrap" title={f.started_at}>{ago(f.started_at)}</span>,
                hours(f.blocked_hours), `${Math.round(f.minutes)} min`, f.billing === "plan" ? "plan" : money(f.usd), <div key="" className="long">{f.result}</div>]} />
            <Pager offset={offset} limit={LIMIT} total={d.total} go={(o) => set({ offset: String(o) })} />
          </Card>
          <Card title="By agent" hint="The share that worked is also kept in the trust report and its history. It doesn't change any agent's rank.">
            <Table id="agents" heads={["Agent", { num: "Sessions" }, { num: "PRs" }, { num: "Worked" }, { num: "Median blocked" }, { num: "Cost" }, { num: "Per PR unblocked" }]}
              rows={d.agents} keyOf={(a) => a.agent} empty="No sessions in this period."
              cells={(a) => [<Code key="">{a.agent}</Code>, int(a.sessions), int(a.prs), a.judged ? `${pct(a.cleared_rate)} (${int(a.cleared)}/${int(a.judged)})` : "—",
                hours(a.blocked_hours_median), money(a.usd), a.usd_per_cleared == null ? "—" : money(a.usd_per_cleared)]} />
          </Card>
          <Crew of={d.bots} />
        </div>
      )}
    </div>
  );
}
