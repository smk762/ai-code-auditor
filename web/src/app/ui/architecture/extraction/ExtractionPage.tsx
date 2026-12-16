"use client";
import { useState } from "react";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { Card, Empty, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { around } from "@/lib/trail";
import { asView, AUTH_HINT, candidateUrl, Chips, noneIn, PackLink, VIEWS } from "../parts";
import { CandidateDetail, riskNote } from "./CandidateDetail";

const FILTERS = { view: "open", repo: "", offset: "0" };
const LIMIT = 50;

export function ExtractionPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const view = asView(f.view);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error, reload } = useApi("/audit/extraction.json", { query: { view, repo: f.repo, limit: LIMIT, offset } });
  const ids = data?.candidates.map((c) => c.id);
  const panel = useListPanel("extraction", ids, candidateUrl);
  // A decision takes its row out of this list, so the one after it is noted first.
  const [next, setNext] = useState<{ of: string; to: string | null } | null>(null);
  const decided = (id: string) => {
    const { at, next: after, prev } = around(ids ?? [], id);
    if (at >= 0) setNext({ of: id, to: after ?? prev });
    void reload();
  };
  return (
    <>
      <PageHead title="Extraction candidates" sub={data?.found ? `${int(data.views.open)} to decide · logic duplicated across repos${data.generated_at ? ` · scanned ${ago(data.generated_at)}` : ""}` : undefined} />
      <Card hint={`A candidate is only a proposal. Approving one says where the shared code goes and which copies to replace, and writes one agent pack for the work. Dismissing it keeps it out of this list on later runs. ${AUTH_HINT}`}>
        {data && <StaleNote error={error} />}
        {data?.decisions_error && <p className="err" role="alert">Decisions file unreadable: {data.decisions_error}</p>}
        {data?.candidates_error && <p className="err" role="alert">Candidates report: {data.candidates_error}</p>}
        {data?.found && (
          <>
            <Chips label="Decision" value={view} onChange={(v) => { panel.close(); set({ view: v, repo: "", offset: "" }); }}
              options={Object.entries(VIEWS).map(([value, label]) => ({ value, label, count: data.views[value] ?? 0 }))} />
            <div className="toolbar"><Pick label="Copies in" value={f.repo} onChange={(repo) => set({ repo, offset: "" })} options={data.by_repo} all="any repo" /></div>
          </>
        )}
        {!data ? <Waiting error={error} /> : !data.found ? <Empty>No extraction report yet: it is written by the ecosystem run.</Empty>
          : !data.candidates.length ? <Empty>{data.total ? "Nothing on this page." : f.repo ? "No candidate here has a copy in that repo." : noneIn(view)}</Empty> : (
            <div className="table-wrap"><table className="rows">
              <thead><tr>
                <th>Candidate</th>
                <th className="num" title="How likely agents are to copy it again: non-test copies, churn, agent PRs touching the copies">Copy risk</th>
                <th>Repos</th><th className="num">Copies</th>{view === "approved" && <th>Pack</th>}
              </tr></thead>
              <tbody>
                {data.candidates.map((c) => (
                  <tr key={c.id} {...rowProps(panel, c.id)}>
                    <td>
                      <RowLink panel={panel} id={c.id}><b>{c.title}</b></RowLink>
                      <div className="muted mono">{[c.id, c.priority, c.reported ? "" : "not in the latest run"].filter(Boolean).join(" · ")}</div>
                      {c.decision?.target_repo && <div className="muted">→ <span className="mono">{c.decision.target_module || c.decision.target_repo}</span></div>}
                      {c.decision?.note && <div className="muted">{c.decision.note}</div>}
                    </td>
                    <td className={`num${c.copy_risk ? "" : " muted"}`} title={riskNote(c)}>{(c.copy_risk?.score ?? c.score)?.toFixed(2) ?? "—"}</td>
                    <td className="arch-repos">{c.repos.join(", ")}</td>
                    <td className="num">{c.left === null ? int(c.copies) : <><b>{int(c.left)}</b> of {int(c.copies)} left</>}</td>
                    {view === "approved" && <td>{c.pack ? <PackLink pack={c.pack} /> : "—"}</td>}
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
        {data && <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { panel.close(); set({ offset: String(o) }); window.scrollTo(0, 0); }} />}
      </Card>
      <SidePanel panel={panel} label="Candidate">
        {(id) => {
          const to = next?.of === id ? next.to : null;
          return <CandidateDetail id={id} onChanged={() => decided(id)} next={to ? () => panel.show(to) : undefined} />;
        }}
      </SidePanel>
    </>
  );
}
