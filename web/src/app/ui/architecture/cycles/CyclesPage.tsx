"use client";
import { useState } from "react";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Card, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { around } from "@/lib/trail";
import { asView, AUTH_HINT, Chips, cycleUrl, noneIn, PackLink, type View, VIEWS } from "../parts";
import { CycleDetail, seen } from "./CycleDetail";

const FILTERS = { view: "open", repo: "", proposal: "" };
type Row = Json<"/audit/cycles.json">["cycles"][number];
const viewOf = (c: Row): View => c.decision ?? "open";

const PROPOSAL: Record<Row["proposal_state"], string> = {
  none: "", offered: "Agent proposal ready to review", review: "Agent proposal needs a closer look",
  leave: "Agent suggests leaving it alone", stale: "Agent proposal out of date",
};
const count = (values: string[]) => values.reduce<Record<string, number>>((n, v) => ({ ...n, [v]: (n[v] ?? 0) + 1 }), {});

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
  return (
    <>
      <PageHead title="Module cycles" sub={data && scanned
        ? `${plural(data.cycles.filter((c) => !c.decision).length, "cycle")} to decide${data.at ? ` · scanned ${ago(data.at)}` : ""}${data.unread.length ? ` · not read whole: ${data.unread.join(", ")}` : ""}` : undefined} />
      <Card hint={`Modules inside one repo that import each other in a circle; imports inside functions count. A cycle is only a proposal. Approving it, with a note on what to move, writes one agent pack. Dismissing it keeps it out of this list unless it grows. ${AUTH_HINT}`}>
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
            <div className="table-wrap"><table className="rows">
              <thead><tr>
                <th>Cycle</th>
                <th title="The fewest imports whose removal clears the cycle. A hint: it counts imports and can't see which one is the real dependency">Fewest cuts (hint)</th>
                {view === "approved" && <th>Pack</th>}
              </tr></thead>
              <tbody>
                {rows.map((c) => (
                  <tr key={c.id} {...rowProps(panel, c.id)}>
                    <td>
                      <RowLink panel={panel} id={c.id}><b>{c.repo}</b> · {plural(c.members.length, "module")}</RowLink>
                      <div className="muted mono arch-path">{c.members.map((m) => <div key={m}>{m}</div>)}</div>
                      <div className="muted mono">{[c.id, seen(c.reported)].filter(Boolean).join(" · ")}</div>
                      {c.was && <div className="muted">Still or again a cycle after {c.was} was resolved: needs a fresh approval</div>}
                      {c.decision_note && <div className="muted">{c.decision_note}</div>}
                      {!c.decision && PROPOSAL[c.proposal_state] && <div className="muted">{PROPOSAL[c.proposal_state]}</div>}
                    </td>
                    <td className="arch-ev mono">
                      {c.cuts.length ? c.cuts.map((e) => (
                        <div key={`${e.from}>${e.to}`}>{e.from} → {e.to} ({e.names.slice(0, 4).join(", ")}{e.names.length > 4 ? `, and ${int(e.names.length - 4)} more` : ""})</div>
                      )) : "—"}
                    </td>
                    {view === "approved" && <td>{c.pack ? <PackLink pack={c.pack} /> : "—"}</td>}
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
      </Card>
      <SidePanel panel={panel} label="Cycle">
        {(id) => {
          const to = next?.of === id ? next.to : null;
          return <CycleDetail id={id} onChanged={() => decided(id)} next={to ? () => panel.show(to) : undefined} />;
        }}
      </SidePanel>
    </>
  );
}
