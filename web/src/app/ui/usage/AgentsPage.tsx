"use client";
import "./usage.css";
import { AppLink } from "@/components/AppLink";
import { Bars, Dot } from "@/components/marks";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import type { Column } from "@/lib/table";
import { modelToken, share } from "./format";

type Usage = Json<"/audit/agents/usage.json">;
type Window = keyof Usage["windows"];
/** One line of "every agent": an agent, a caller that isn't one, or the pack-loop spend that names no agent. */
type Row = { key: string; label: string; kind: string; spend: number | null };

const WINDOWS = [["month", "This budget month"], ["7d", "Last 7 days"]] as const;
const utc = (iso: string) => iso.slice(0, 16).replace("T", " ");
/** An agent's colour is its model's, as on By model: `claude-code:claude-opus-5.5` → claude-opus-5.5. */
const tokenOf = (label: string) => modelToken(label.split(":").at(-1) ?? label);
const NO_AGENT = "pack loop, no agent named (before sessions were attributed)";

/** What a row's spend reads as: unknown with no ledger, a dash for a caller the ledger never charges, "not recorded"
 *  for an agent it has never charged, never $0 for any of them. */
const said = (r: Row, readable: boolean) => (!readable ? "unknown" : r.kind === "caller" ? "—" : r.spend === null ? "not recorded" : money(r.spend));

const columns = (readable: boolean): Column<Row>[] => [
  { key: "label", label: "Who", render: (r) => <>{r.kind === "agent" && <Dot token={tokenOf(r.label)} />}<span className={r.kind === "agent" ? "mono" : r.kind === "none" ? "muted" : undefined}>{r.label}</span></> },
  { key: "kind", label: "Kind", info: "An agent has its own work token. A caller is anything else that reached the API: the ledger charges agents, never a caller.",
    value: (r) => (r.kind === "none" ? "no agent named" : r.kind) },
  { key: "spend", label: "Spend", num: true, info: "Not recorded: the ledger has never charged this agent, so its spend may be on a plan or an account the ledger doesn't see. Never $0.",
    value: (r) => (readable && r.kind !== "caller" ? r.spend : null), render: (r) => <span className={r.spend === null || !readable ? "muted" : undefined}>{said(r, readable)}</span> },
];

/** Spend per agent, from the same stored report as Agent activity: what each agent's sessions cost, never a guess. */
export function AgentsPage() {
  const { state, set } = useUrlState({ window: "month" });
  const w: Window = state.window === "7d" ? "7d" : "month";
  const { data, error } = useApi("/audit/agents/usage.json");
  const rows: Row[] = data?.rows.map((r) => ({ key: r.key, label: r.label, kind: r.kind === "agent" ? "agent" : "caller", spend: r.windows[w].spend_usd })) ?? [];
  const spent = rows.filter((r) => (r.spend ?? 0) > 0).sort((a, b) => (b.spend ?? 0) - (a.spend ?? 0));
  const unattributed = data?.unattributed_pack_loop_usd?.[w] ?? 0;
  const total = spent.reduce((a, r) => a + (r.spend ?? 0), 0);
  // with no ledger every agent's spend is null: that is unknown, not "never charged", and the lists below say neither
  const readable = !!data?.ledger_readable;
  const unrecorded = rows.filter((r) => readable && r.kind === "agent" && r.spend === null);
  const idle = rows.filter((r) => readable && r.kind === "agent" && r.spend === 0);
  const callers = rows.filter((r) => r.kind === "caller");
  const all = [...rows, ...(unattributed ? [{ key: "none", label: NO_AGENT, kind: "none", spend: unattributed }] : [])];
  const names = (list: Row[], mono = true) => list.map((r, i) => <span key={r.key}>{i > 0 && ", "}<span className={mono ? "mono" : undefined}>{r.label}</span></span>);
  return (
    <div className="usage">
      <PageHead title="Spend by agent" sub={<>
        {data && <>Counted {ago(data.generated_at)} · </>}
        what each agent did: <AppLink href="/ui/agents">agent activity</AppLink> · <a href="/audit/agents/usage.json">JSON</a>
      </>}>
        {WINDOWS.map(([k, label]) => <button key={k} type="button" aria-pressed={w === k} onClick={() => set({ window: k })}>{label}</button>)}
      </PageHead>
      {!data ? <Waiting error={error} /> : (
        <>
          <StaleNote error={error} />
          <Grid>
            <Card title="Spend per agent" span={7} info="What the spend ledger charged to each agent's own sessions. An agent's colour is its model's, as on the other usage pages."
              hint={<>{utc(data.windows[w].since)} to {utc(data.windows[w].until)} UTC.{data.sources.spend_usd && <> Counted from {data.sources.spend_usd}.</>}</>}>
              {!data.ledger_readable ? <p className="err" role="alert">Spend ledger unreadable: spend unknown.</p> : (
                <>
                  {!spent.length ? <Empty>No agent spend recorded in this window.</Empty> : (
                    <Bars rows={spent.map((r) => ({ key: r.key, label: <span className="mono">{r.label}</span>, value: r.spend ?? 0, token: tokenOf(r.label), amount: <>{money(r.spend ?? 0)} · {share(r.spend ?? 0, total)}</> }))} />
                  )}
                  {(!!spent.length || !!unattributed) && <p><b>{money(total)}</b> total{!!unattributed && <>, and {money(unattributed)} of pack-loop spend that names no agent</>}</p>}
                </>
              )}
              <div className="chart-foot"><div />
                <ViewData id="agents" title="Every agent" columns={columns(data.ledger_readable)} rows={all} keyOf={(r) => r.key} label="View every agent"
                  note={`${WINDOWS.find(([k]) => k === w)?.[1]}; idle agents and callers that aren't agents too`} />
              </div>
            </Card>
            <Card title="Not in the bars" span={5} hint="Spend the ledger can't show. That is not the same as none.">
              {!data.rows.length ? <Empty>No agents.</Empty> : (
                <ul className="words">
                  {!data.ledger_readable && <li><b>Unknown</b> for every agent: the spend ledger could not be read.</li>}
                  {!!spent.length && <li><b>Interactive sessions</b>, of the agents with a bar too: a bar counts only the sessions the auditor started itself (the pack loop, the PR bots). What an agent did in a person&apos;s own session is billed to its plan or account, and isn&apos;t recorded here.</li>}
                  {!!unrecorded.length && <li><b>Not recorded</b> ({int(unrecorded.length)}): {names(unrecorded)}. The ledger has never charged them: their spend may be on a plan or an account it doesn&apos;t see.</li>}
                  {!!idle.length && <li><b>Nothing spent in this window</b> ({int(idle.length)}): {names(idle)}.</li>}
                  {!!callers.length && <li><b>Never charged</b> ({int(callers.length)}): {names(callers, false)}. Callers that aren&apos;t agents; the ledger charges agents only.</li>}
                  {!unrecorded.length && !idle.length && !callers.length && data.ledger_readable && <li>Every agent has spend in this window.</li>}
                </ul>
              )}
            </Card>
            <Card title="How to read this">
              <ul>
                {data.caveats.filter((c) => c.includes("spend")).map((c) => <li key={c}>{c}</li>)}
                <li>Spend by lane and by model, whoever spent it: <AppLink href="/ui/usage/lanes">by lane</AppLink>, <AppLink href="/ui/usage/models">by model</AppLink>. What unpriced interactive work would have cost: <AppLink href="/ui/cost">cost efficiency</AppLink>.</li>
                <li>Same data: <code>ai-audit agents usage --json</code></li>
              </ul>
            </Card>
          </Grid>
        </>
      )}
    </div>
  );
}
