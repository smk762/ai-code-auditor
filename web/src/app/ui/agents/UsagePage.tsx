"use client";
import { Fragment } from "react";
import { AppLink } from "@/components/AppLink";
import { Empty, FoldCard, Grid, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, money } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import "./agents.css";

type Usage = Json<"/audit/agents/usage.json">;
type Column = Usage["columns"][number];
type Window = keyof Usage["windows"];

const HEAD: Record<Column, string> = {
  api_calls: "API calls", api_refused: "Refused", claims: "Claims", validate_runs: "Validations", validate_passed: "Passed",
  validate_failed: "Failed", resolved: "Resolved", unverified: "Unverified", wontfix: "Won't fix", prs_opened: "PRs opened",
  prs_merged: "PRs merged (trailer)", prs_merged_verified: "PRs merged (verified)", spend_usd: "Spend",
};
const utc = (iso: string) => iso.slice(0, 16).replace("T", " ");

/** An unknown is never a 0, and spend the ledger never charged says so. */
function cell(column: Column, value: number | null, machine = false): string {
  if (column === "spend_usd") return machine ? "—" : value === null ? "not recorded" : money(value);
  return value === null ? "—" : int(value);
}

/** The report's two labels that aren't a machine's name say so. */
const machine = (label: string) => (label === "not recorded" ? "token not recorded" : label === "no label" ? "token without a label" : `on ${label}`);

/** What a column counts, from the report's list, whose keys may name several columns ("a / b"). */
const sourceOf = (sources: Usage["sources"], column: string) =>
  Object.entries(sources).find(([k]) => k.split(" / ").includes(column))?.[1];

export function UsagePage() {
  const { state, set } = useUrlState({ window: "month" });
  const w: Window = state.window === "7d" ? "7d" : "month";
  const { data, error } = useApi("/audit/agents/usage.json");
  return (
    <div className="agents-page">
      <PageHead title="Agent usage" sub={<>
        {data && <>Counted {ago(data.generated_at)} · </>}
        <AppLink href="/ui/agents/tokens">agent tokens</AppLink> · <AppLink href="/ui/usage/lanes">spend by lane</AppLink>
        {" · "}<a href="/audit/actions/summary.json">each action by type, model and tier</a> · <a href="/audit/agents/usage.json">JSON</a>
      </>}>
        {([["month", "This budget month"], ["7d", "Last 7 days"]] as const).map(([k, label]) => (
          <button key={k} type="button" aria-pressed={w === k} onClick={() => set({ window: k })}>{label}</button>
        ))}
      </PageHead>
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section> : (
        <Grid>
          <section className="card span-12" aria-label="Usage per agent">
            <p className="hint">
              {utc(data.windows[w].since)} to {utc(data.windows[w].until)} UTC
              {!!data.unattributed_pack_loop_usd?.[w] && ` · ${money(data.unattributed_pack_loop_usd[w])} of pack-loop spend names no agent (recorded before sessions were attributed)`}
              {!data.ledger_readable && <> · <span className="err">spend ledger unreadable: spend unknown</span></>}
            </p>
            {!data.rows.length ? <Empty>No agents.</Empty> : (
              <div className="table-wrap"><table className="usage">
                <thead><tr><th>Who</th>{data.columns.map((c) => <th key={c} className="num" title={sourceOf(data.sources, c)}>{HEAD[c]}</th>)}</tr></thead>
                <tbody>
                  {data.rows.map((r) => (
                    <Fragment key={r.key}>
                      <tr>
                        <td>{r.kind === "agent" ? <AppLink className="mono" href={`/ui/agents/tokens?${new URLSearchParams({ agent: r.label })}`} title="Its tokens">{r.label}</AppLink> : r.label}</td>
                        {data.columns.map((c) => <td key={c} className="num">{cell(c, r.windows[w][c])}</td>)}
                      </tr>
                      {r.by_label?.map((m) => (
                        <tr key={m.label} className="machine"><td>{machine(m.label)}</td>{data.columns.map((c) => <td key={c} className="num">{cell(c, m.windows[w][c], true)}</td>)}</tr>
                      ))}
                    </Fragment>
                  ))}
                </tbody>
              </table></div>
            )}
          </section>
          <FoldCard panel="sources" title="How to read this, and where each column comes from">
            <ul>
              <li>One row per agent in the token store, idle ones too, and one for the shared token, which people and the CLI use. A shared-token call is never counted under an agent.</li>
              <li>Under an agent, a row per machine: the label of the token each request was made with. <b>not recorded</b> is a request logged before the token was. PRs and spend aren&apos;t split by machine, and trust and autonomy stay per agent.</li>
              <li>Spend is the ledger&apos;s agent column, which only the pack loop sets, from the session it ran. An agent the ledger has never charged shows <b>not recorded</b>, never $0.</li>
              {data.caveats.map((c) => <li key={c}>{c}</li>)}
              <li>Same data: <code>ai-audit agents usage --json</code></li>
            </ul>
            <div className="table-wrap"><table>
              <thead><tr><th>Column</th><th>Source</th></tr></thead>
              <tbody>{Object.entries(data.sources).map(([k, v]) => <tr key={k}><td className="mono">{k}</td><td>{v}</td></tr>)}</tbody>
            </table></div>
          </FoldCard>
        </Grid>
      )}
    </div>
  );
}
