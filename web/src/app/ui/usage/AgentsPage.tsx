"use client";
import "./usage.css";
import { AppLink } from "@/components/AppLink";
import { Bars, Dot } from "@/components/marks";
import { Card, Empty, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { modelToken, share } from "./format";

type Usage = Json<"/audit/agents/usage.json">;
type Window = keyof Usage["windows"];

const WINDOWS = [["month", "This budget month"], ["7d", "Last 7 days"]] as const;
const utc = (iso: string) => iso.slice(0, 16).replace("T", " ");
/** An agent's colour is its model's, as on By model: `claude-code:claude-opus-5.5` → claude-opus-5.5. */
const tokenOf = (label: string) => modelToken(label.split(":").at(-1) ?? label);

/** Spend per agent, from the same stored report as Agent activity: what each agent's sessions cost, never a guess. */
export function AgentsPage() {
  const { state, set } = useUrlState({ window: "month" });
  const w: Window = state.window === "7d" ? "7d" : "month";
  const { data, error } = useApi("/audit/agents/usage.json");
  const rows = data?.rows.map((r) => ({ key: r.key, label: r.label, kind: r.kind, spend: r.windows[w].spend_usd })) ?? [];
  const spent = rows.filter((r) => (r.spend ?? 0) > 0).sort((a, b) => (b.spend ?? 0) - (a.spend ?? 0));
  const unattributed = data?.unattributed_pack_loop_usd?.[w] ?? 0;
  const total = spent.reduce((a, r) => a + (r.spend ?? 0), 0);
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
            <Card title="Spend per agent" span={6} hint={<>{utc(data.windows[w].since)} to {utc(data.windows[w].until)} UTC.{data.sources.spend_usd && <> Counted from {data.sources.spend_usd}.</>}</>}>
              {!data.ledger_readable ? <p className="err" role="alert">Spend ledger unreadable: spend unknown.</p> : (
                <>
                  {!spent.length ? <Empty>No agent spend recorded in this window.</Empty> : (
                    <Bars rows={spent.map((r) => ({ key: r.key, label: <span className="mono">{r.label}</span>, value: r.spend ?? 0, token: tokenOf(r.label), amount: <>{money(r.spend ?? 0)} · {share(r.spend ?? 0, total)}</> }))} />
                  )}
                  {(!!spent.length || !!unattributed) && <p><b>{money(total)}</b> total{!!unattributed && <>, and {money(unattributed)} of pack-loop spend that names no agent</>}</p>}
                </>
              )}
            </Card>
            <Card title="Every agent" span={6} hint="Idle agents too. An agent the ledger has never charged shows not recorded, never $0: its spend may be on a plan or an account the ledger doesn't see. Callers that aren't agents (a shared token, no trailer) are never charged: —.">
              {!data.rows.length ? <Empty>No agents.</Empty> : (
                <div className="table-wrap"><table>
                  <thead><tr><th>Who</th><th className="num">Spend</th></tr></thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.key}>
                        <td>{r.kind === "agent" && <Dot token={tokenOf(r.label)} />}<span className={r.kind === "agent" ? "mono" : undefined}>{r.label}</span></td>
                        <td className="num">{!data.ledger_readable ? "unknown" : r.kind !== "agent" ? <span className="muted" title="The ledger charges agents, never a token or a caller">—</span> : r.spend === null ? <span className="muted">not recorded</span> : money(r.spend)}</td>
                      </tr>
                    ))}
                    {!!unattributed && <tr><td className="muted">pack loop, no agent named (before sessions were attributed)</td><td className="num">{money(unattributed)}</td></tr>}
                  </tbody>
                </table></div>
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
