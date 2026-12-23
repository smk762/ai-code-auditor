"use client";
import { AppLink } from "@/components/AppLink";
import { DataTable } from "@/components/DataTable";
import { Dot } from "@/components/marks";
import { Card, Empty, FoldCard, Grid, InfoTip, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { define, type Term } from "@/lib/glossary";
import { useUrlState } from "@/lib/location";
import { neutral, type Token } from "@/lib/palette";
import type { Column as TableColumn } from "@/lib/table";
import { agentTokens } from "./agent";
import { Steps } from "./Steps";
import "./agents.css";

type Usage = Json<"/audit/agents/usage.json">;
type Column = Usage["columns"][number];
type Window = keyof Usage["windows"];
type Counts = Usage["rows"][number]["windows"][Window];

const HEAD: Record<Column, string> = {
  api_calls: "API calls", api_refused: "Refused", claims: "Claims", validate_runs: "Validations", validate_passed: "Passed",
  validate_failed: "Failed", resolved: "Resolved", unverified: "Unverified", wontfix: "Won't fix", prs_opened: "PRs opened",
  prs_merged: "PRs merged (trailer)", prs_merged_verified: "PRs merged (verified)", spend_usd: "Spend",
};
/** What a column's word means; where its number comes from is the report's own `sources`. */
const TERM: Partial<Record<Column, Term>> = {
  api_refused: "refused_call", claims: "claimed", validate_runs: "validation", resolved: "resolved", unverified: "unverified", wontfix: "wontfix",
  prs_merged: "trailer_merge", prs_merged_verified: "verified_pr",
};
/** One pack's way from a claim to a merge the server vouches for, in order. Each is counted by itself. */
const PATH = ["claims", "validate_runs", "validate_passed", "resolved", "prs_opened", "prs_merged", "prs_merged_verified"] as const satisfies readonly Column[];
const SHORT: Partial<Record<Column, string>> = { prs_merged: "Merged (trailer)", prs_merged_verified: "Merged (verified)" };
/** Spend is on Usage › By agent: this page is what each agent did. */
const SPEND = "spend_usd";
const notSpend = (s: string) => !s.split(" / ").includes(SPEND) && !s.startsWith(`${SPEND} `);
const utc = (iso: string) => iso.slice(0, 16).replace("T", " ");

/** The report's two labels that aren't a machine's name say so. */
const machine = (label: string) => (label === "not recorded" ? "token not recorded" : label === "no label" ? "token without a label" : `on ${label}`);

/** What a column counts, from the report's list, whose keys may name several columns ("a / b"). */
const sourceOf = (sources: Usage["sources"], column: string) =>
  Object.entries(sources).find(([k]) => k.split(" / ").includes(column))?.[1];

/** A word's meaning and where its number comes from, as one tip's text. */
function about(column: Column, sources: Usage["sources"]): string | undefined {
  const term = TERM[column], source = sourceOf(sources, column);
  return [term && define(term), source && `Counted from: ${source}.`].filter(Boolean).join(" ") || undefined;
}

type Line = { key: string; who: string; machine: string; counts: Counts };

/** Every row of the report, an agent's machines under it: the grid the pictures are drawn from. */
function lines(rows: Usage["rows"], w: Window): Line[] {
  return rows.flatMap((r) => [
    { key: r.key, who: r.label, machine: "", counts: r.windows[w] },
    ...(r.by_label ?? []).map((m) => ({ key: `${r.key}/${m.label}`, who: r.label, machine: machine(m.label), counts: m.windows[w] })),
  ]);
}

type Machine = NonNullable<Usage["rows"][number]["by_label"]>[number];
const machineColumns = (w: Window): TableColumn<Machine>[] => [
  { key: "label", label: "Machine", value: (m) => machine(m.label) },
  ...([["api_calls", "API calls"], ["claims", "Claims"], ["validate_passed", "Passed"], ["resolved", "Resolved"]] as const).map(([k, label]): TableColumn<Machine> => (
    { key: k, label, num: true, value: (m) => m.windows[w][k], render: (m) => { const n = m.windows[w][k]; return n == null ? "—" : int(n); } })),
];
const SOURCES: TableColumn<[string, string]>[] = [
  { key: "column", label: "Column", value: ([k]) => k, render: ([k]) => <span className="mono">{k}</span> },
  { key: "source", label: "Source", value: ([, v]) => v },
];

/** What fell out along the way, in words: these are not steps, so they are not bars. */
function Aside({ c }: { c: Counts }) {
  const parts = [
    c.unverified ? `${int(c.unverified)} unverified` : "", c.wontfix ? `${int(c.wontfix)} won't fix` : "",
    c.validate_failed ? `${plural(c.validate_failed, "validation")} failed` : "",
  ].filter(Boolean);
  return (
    <p className="aside">
      {parts.length ? parts.join(" · ") : "nothing unverified, won't fix or failed"}
      {c.api_calls != null && <><br />{int(c.api_calls)} API calls{c.api_refused ? <>, <span className="status warn">{int(c.api_refused)} refused</span></> : ", none refused"}</>}
    </p>
  );
}

function Agent({ row, w, max, token }: { row: Usage["rows"][number]; w: Window; max: number; token: Token }) {
  const c = row.windows[w];
  const said = PATH.map((k) => `${HEAD[k]} ${c[k] == null ? "not known" : int(c[k])}`).join(", ");
  return (
    <section className="agent" aria-label={row.label}>
      <h3><Dot token={token} />{row.kind === "agent"
        ? <AppLink className="mono" href={`/ui/agents/tokens?${new URLSearchParams({ agent: row.label })}`} title="Its tokens">{row.label}</AppLink> : row.label}</h3>
      <Steps steps={PATH.map((k) => ({ key: k, label: SHORT[k] ?? HEAD[k], value: c[k] }))} max={max} token={token} label={`${row.label}: ${said}`}>
        <Aside c={c} />
      </Steps>
      {!!row.by_label?.length && (
        <details className="machines">
          <summary>By machine ({int(row.by_label.length)})</summary>
          <DataTable label={`Machines of ${row.label}`} columns={machineColumns(w)} rows={row.by_label} keyOf={(m) => m.label} />
        </details>
      )}
    </section>
  );
}

export function ActivityPage() {
  const { state, set } = useUrlState({ window: "month" });
  const w: Window = state.window === "7d" ? "7d" : "month";
  const { data, error } = useApi("/audit/agents/usage.json");
  const columns = data?.columns.filter(notSpend) ?? [];
  const max = Math.max(0, ...(data?.rows ?? []).flatMap((r) => PATH.map((k) => r.windows[w][k] ?? 0)));
  const colour = agentTokens((data?.rows ?? []).filter((r) => r.kind === "agent").map((r) => r.label));
  const grid: TableColumn<Line>[] = [
    { key: "who", label: "Who" },
    { key: "machine", label: "Machine", term: "machine_label" },
    ...columns.map((c): TableColumn<Line> => ({ key: c, label: HEAD[c], num: true, value: (l) => l.counts[c], info: data && about(c, data.sources) })),
  ];
  return (
    <div className="agents-page">
      <PageHead title="Agent activity" sub={<>
        {data && <>Counted {ago(data.generated_at)} · </>}
        <AppLink href="/ui/agents/tokens">agent tokens</AppLink> · <AppLink href="/ui/usage/agents">spend by agent</AppLink>
        {" · "}<a href="/audit/actions/summary.json">each action by type, model and tier</a> · <a href="/audit/agents/usage.json">JSON</a>
      </>}>
        {([["month", "This budget month"], ["7d", "Last 7 days"]] as const).map(([k, label]) => (
          <button key={k} type="button" aria-pressed={w === k} onClick={() => set({ window: k })}>{label}</button>
        ))}
      </PageHead>
      {data && <StaleNote error={error} />}
      {!data ? <section className="card"><Waiting error={error} /></section> : (
        <Grid>
          <Card title="From claim to merged pull request" info="One panel per caller, all on one scale, so a longer bar is more in any panel. Each step is counted by itself from its own record, so a later step can be larger than an earlier one."
            hint={<>{utc(data.windows[w].since)} to {utc(data.windows[w].until)} UTC · every bar on one scale</>}>
            {!data.rows.length ? <Empty>No agents.</Empty> : (
              <>
                <ol className="steps-key" aria-label="The steps, in order">
                  {PATH.map((k) => <li key={k}>{HEAD[k]}<InfoTip label={`About ${HEAD[k].toLowerCase()}`}>{about(k, data.sources)}</InfoTip></li>)}
                </ol>
                <div className="agents">{data.rows.map((r) => <Agent key={r.key} row={r} w={w} max={max} token={colour[r.label] ?? neutral()} />)}</div>
                <div className="chart-foot">
                  <p>Unverified<InfoTip term="unverified" />, won&apos;t fix<InfoTip term="wontfix" /> and refused calls<InfoTip term="refused_call" /> are under each panel: they are ways out, not steps.</p>
                  <ViewData id="activity" title="Activity per agent and machine" columns={grid} rows={lines(data.rows, w)} keyOf={(l) => l.key}
                    note={`${utc(data.windows[w].since)} to ${utc(data.windows[w].until)} UTC; a machine's row is under its agent, and PRs are not split by machine`} />
                </div>
              </>
            )}
          </Card>
          <FoldCard panel="sources" startClosed title="How to read this, and where each number comes from">
            <ul>
              <li>One panel per agent in the token store, idle ones too, and one for the shared token, which people and the CLI use. A shared-token call is never counted under an agent.</li>
              <li>Under an agent, a row per machine: the label of the token each request was made with. <b>not recorded</b> is a request logged before the token was. PRs aren&apos;t split by machine, and trust and autonomy stay per agent.</li>
              <li>What each agent spent is on <AppLink href="/ui/usage/agents">Usage › By agent</AppLink>, from the same report.</li>
              {data.caveats.filter(notSpend).map((c) => <li key={c}>{c}</li>)}
              <li>Same data: <code>ai-audit agents usage --json</code></li>
            </ul>
            <DataTable label="Sources" columns={SOURCES} rows={Object.entries(data.sources).filter(([k]) => notSpend(k))} keyOf={([k]) => k} />
          </FoldCard>
        </Grid>
      )}
    </div>
  );
}
