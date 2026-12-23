"use client";
import { useState } from "react";
import { type Column, DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { ChartCard } from "@/components/ChartCard";
import { Bars } from "@/components/marks";
import { Card, Empty, Grid, InfoTip, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { rankedBars } from "@/lib/charts";
import { neutral, series, type Token } from "@/lib/palette";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { around } from "@/lib/trail";
import { asView, AUTH_HINT, Chips, wholeTick, cycleUrl, noneIn, PackLink, type View, VIEWS } from "../parts";
import { CycleDetail, seen } from "./CycleDetail";

const FILTERS = { view: "open", repo: "", proposal: "" };
type Row = Json<"/audit/cycles.json">["cycles"][number];
const viewOf = (c: Row): View => c.decision ?? "open";

const PROPOSAL: Record<Row["proposal_state"], string> = {
  none: "", offered: "Agent proposal ready to review", review: "Agent proposal needs a closer look",
  leave: "Agent suggests leaving it alone", stale: "Agent proposal out of date",
};
/** Where an agent's proposal stands, in the order a person reads them: ready first, nothing last. Each keeps its colour. */
const STATES: { state: Row["proposal_state"]; label: string; token: Token }[] = [
  { state: "offered", label: "Ready to review", token: series(2) },
  { state: "review", label: "Needs a closer look", token: series(3) },
  { state: "leave", label: "Suggests leaving it", token: series(0) },
  { state: "stale", label: "Out of date", token: series(1) },
  { state: "none", label: "No proposal", token: neutral() },
];
type RepoRow = { repo: string; cycles: number; modules: number; whole: boolean };
const REPO: Column<RepoRow>[] = [
  { key: "repo", label: "Repo" },
  { key: "cycles", label: "Cycles", num: true, term: "module_cycle" },
  { key: "modules", label: "Modules in them", num: true, info: "Every module that is a member of one of the repo's cycles in this list." },
  { key: "whole", label: "Read whole", term: "not_read_whole" },
];
const count = (values: string[]) => values.reduce<Record<string, number>>((n, v) => ({ ...n, [v]: (n[v] ?? 0) + 1 }), {});
/** The list's columns. The cuts sort by how many there are. */
const cycleColumns = (panel: ListPanel, view: View): Column<Row>[] => [
  { key: "cycle", label: "Cycle", term: "module_cycle", value: (c) => `${c.repo} · ${plural(c.members.length, "module")}`, render: (c) => (
    <>
      <RowLink panel={panel} id={c.id}><b>{c.repo}</b> · {plural(c.members.length, "module")}</RowLink>
      <div className="muted mono arch-path arch-members">{c.members.map((m) => <span key={m}>{m}</span>)}</div>
      <div className="muted mono">{[c.id, seen(c.reported)].filter(Boolean).join(" · ")}</div>
      {c.was && <div className="muted">Still or again a cycle after {c.was} was resolved: needs a fresh approval</div>}
      {c.decision_note && <div className="muted">{c.decision_note}</div>}
      {!c.decision && PROPOSAL[c.proposal_state] && <div className="muted">{PROPOSAL[c.proposal_state]}</div>}
    </>
  ) },
  { key: "cuts", label: "Fewest cuts (hint)", term: "fewest_cuts", className: "arch-ev", value: (c) => c.cuts.map((e) => `${e.from} → ${e.to} (${e.names.join(", ")})`).join("; "),
    sort: (c) => c.cuts.length || null, render: (c) => (
      <div className="mono">
        {c.cuts.length ? c.cuts.map((e) => (
          <div key={`${e.from}>${e.to}`}>{e.from} → {e.to} ({e.names.slice(0, 4).join(", ")}{e.names.length > 4 ? `, and ${int(e.names.length - 4)} more` : ""})</div>
        )) : "—"}
      </div>
    ) },
  ...(view === "approved" ? [{ key: "pack", label: "Pack", term: "pack", value: (c) => c.pack?.status, render: (c) => (c.pack ? <PackLink pack={c.pack} /> : "—") } satisfies Column<Row>] : []),
];

export function CyclesPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const view = asView(f.view);
  const { data, error, reload } = useApi("/audit/cycles.json");
  const inView = data?.cycles.filter((c) => viewOf(c) === view) ?? [];
  const rows = inView.filter((c) => (!f.repo || c.repo === f.repo) && (!f.proposal || c.proposal_state === f.proposal));
  const ids = data && rows.map((c) => c.id);
  const panel = useListPanel("cycles", ids, cycleUrl);
  // A decision takes its row out of this list, so the one after it is noted first.
  const [next, setNext] = useState<{ of: string; to: string | null } | null>(null);
  const decided = (id: string) => {
    const { at, next: after, prev } = around(ids ?? [], id);
    if (at >= 0) setNext({ of: id, to: after ?? prev });
    void reload();
  };
  const scanned = !!data && (data.at !== null || data.cycles.length > 0);
  const perRepo: RepoRow[] = Object.entries(count(inView.map((c) => c.repo)))
    .map(([repo, cycles]) => ({
      repo, cycles, modules: inView.filter((c) => c.repo === repo).reduce((a, c) => a + c.members.length, 0), whole: !data?.unread.includes(repo),
    }))
    .sort((a, b) => b.cycles - a.cycles || a.repo.localeCompare(b.repo));
  const states = count((data?.cycles ?? []).filter((c) => !c.decision).map((c) => c.proposal_state));
  return (
    <div className="arch-list">
      <PageHead title="Module cycles" sub={data && scanned ? (
        <>
          {plural(data.cycles.filter((c) => !c.decision).length, "cycle")} to decide{data.at ? ` · scanned ${ago(data.at)}` : ""}
          {data.unread.length > 0 && <> · not read whole: {data.unread.join(", ")}<InfoTip term="not_read_whole" /></>}
        </>
      ) : undefined} />
      {data && scanned && (
        <Grid>
          <ChartCard span={7} title={`Cycles by repo: ${VIEWS[view].toLowerCase()}`} term="module_cycle" empty={noneIn(view)}
            label={`Module cycles per repo, ${VIEWS[view].toLowerCase()}, the repo with the most first`}
            chart={rankedBars({ rows: perRepo.map((r) => ({ label: r.repo, value: r.cycles })), top: 12, format: int, tick: wholeTick })}
            data={{ id: "repos", columns: REPO, rows: perRepo, keyOf: (r) => r.repo, note: VIEWS[view] }}>
            {/* a repo the scan read in part has a count that may be short, and one with no bar is not known to have none */}
            {data.unread.length > 0 && <>The scan could not read all of {data.unread.join(", ")}: a count there may be short, or missing from this chart.</>}
          </ChartCard>
          <Card span={5} title="Proposals from agents" term="cycle_proposal" hint="Where an agent's suggestion stands on the cycles still to decide.">
            {Object.keys(states).length ? (
              <Bars rows={STATES.filter((s) => states[s.state]).map((s) => ({ key: s.state, label: s.label, value: states[s.state] ?? 0, token: s.token, amount: plural(states[s.state] ?? 0, "cycle") }))} />
            ) : <Empty>Nothing left to decide.</Empty>}
          </Card>
        </Grid>
      )}
      <Card hint={<>A cycle is only a proposal. Approving it, with a note on what to move, writes one agent pack; dismissing it keeps it out of this list unless it grows. {AUTH_HINT}</>}>
        {data && <StaleNote error={error} />}
        {data?.decisions_error && <p className="err" role="alert">Decisions file unreadable: {data.decisions_error}</p>}
        {data && scanned && (
          <>
            <Chips label="Decision" value={view} onChange={(v) => { panel.close(); set({ view: v, repo: "", proposal: "" }); }}
              options={Object.entries(VIEWS).map(([value, label]) => ({ value, label, count: data.cycles.filter((c) => viewOf(c) === value).length }))} />
            <div className="toolbar">
              <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo })} options={count(inView.map((c) => c.repo))} />
              <Pick label="Agent proposal" value={f.proposal} onChange={(proposal) => set({ proposal })} options={count(inView.map((c) => c.proposal_state))} />
            </div>
          </>
        )}
        {!data ? <Waiting error={error} /> : !scanned ? <Empty>{data.decisions_error ? "No cycles to show." : "No structure scan yet: it runs nightly."}</Empty>
          : !rows.length ? <Empty>{inView.length ? "No cycles match these filters." : noneIn(view)}</Empty> : (
            <DataTable tableClass="rows" label="Cycles" columns={cycleColumns(panel, view)} rows={rows} keyOf={(c) => c.id} row={(c) => rowProps(panel, c.id)} order={panel.order} filter={false} />
          )}
      </Card>
      <SidePanel panel={panel} label="Cycle">
        {(id) => {
          const to = next?.of === id ? next.to : null;
          return <CycleDetail id={id} onChanged={() => decided(id)} next={to ? () => panel.show(to) : undefined} />;
        }}
      </SidePanel>
    </div>
  );
}
