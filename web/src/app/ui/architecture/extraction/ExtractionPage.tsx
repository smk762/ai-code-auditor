"use client";
import { useState } from "react";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { Pager } from "@/components/Pager";
import { ChartCard } from "@/components/ChartCard";
import { Meter } from "@/components/marks";
import { StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, PageHead, Pick, StaleNote, Th, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { rankedBars } from "@/lib/charts";
import { ago, int } from "@/lib/format";
import { neutral, series, status } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { useUrlState } from "@/lib/location";
import { around } from "@/lib/trail";
import { asView, AUTH_HINT, candidateUrl, wholeTick, Chips, noneIn, PackLink, VIEWS } from "../parts";
import { CandidateDetail, riskNote, riskParts } from "./CandidateDetail";

const FILTERS = { view: "open", repo: "", offset: "0" };
const LIMIT = 50;
// One bar of every candidate by what was decided: to decide in the series blue, approved green, dismissed grey.
const DECISIONS = [
  { key: "open", label: VIEWS.open, color: series(0) },
  { key: "approved", label: VIEWS.approved, color: status("ok") },
  { key: "dismissed", label: VIEWS.dismissed, color: neutral() },
];
type RepoRow = { repo: string; candidates: number };
const REPO: Column<RepoRow>[] = [
  { key: "repo", label: "Repo" },
  { key: "candidates", label: "Candidates with a copy there", num: true, term: "extraction_candidate" },
];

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
  const perRepo: RepoRow[] = Object.entries(data?.by_repo ?? {}).map(([repo, candidates]) => ({ repo, candidates }))
    .sort((a, b) => b.candidates - a.candidates || a.repo.localeCompare(b.repo));
  return (
    <div className="arch-list">
      <PageHead title="Extraction candidates" sub={data?.found ? `${int(data.views.open)} to decide · logic duplicated across repos${data.generated_at ? ` · scanned ${ago(data.generated_at)}` : ""}` : undefined} />
      {data?.found && (
        <Grid>
          <Card span={5} title="Decisions so far" term="extraction_candidate" hint="Every candidate the runs have proposed, by what a person decided.">
            {(data.views.open ?? 0) + (data.views.approved ?? 0) + (data.views.dismissed ?? 0) > 0 ? <StackBar parts={DECISIONS} counts={data.views} legend /> : <Empty>No candidate yet.</Empty>}
          </Card>
          <ChartCard span={7} title={`Where the copies are: ${VIEWS[view].toLowerCase()}`} empty={noneIn(view)}
            info="How many of the candidates in this list have a copy in each repo. A candidate spans repos, so it is counted once in each."
            label={`Candidates with a copy in each repo, ${VIEWS[view].toLowerCase()}, the repo with the most first`}
            chart={rankedBars({ rows: perRepo.map((r) => ({ label: r.repo, value: r.candidates })), top: 10, format: int, tick: wholeTick })}
            data={{ id: "repos", columns: REPO, rows: perRepo, keyOf: (r) => r.repo, note: VIEWS[view] }} />
        </Grid>
      )}
      <Card hint={<>A candidate is only a proposal. Approving one says where the shared code goes and which copies to replace, and writes one agent pack; dismissing it keeps it out of later runs. {AUTH_HINT}</>}>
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
                <Th term="extraction_candidate">Candidate</Th>
                <Th num term="copy_risk">Copy risk</Th>
                <Th>Repos</Th>
                <Th num term="copy_unit">Copies</Th>{view === "approved" && <Th term="pack">Pack</Th>}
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
                    <td className={`num${c.copy_risk ? "" : " muted"}`} title={riskNote(c)}>
                      {c.copy_risk ? (
                        <>
                          <span className="arch-risk"><b>{c.copy_risk.score.toFixed(2)}</b><Meter value={c.copy_risk.score} of={1} label={`Copy risk ${c.copy_risk.score.toFixed(2)} of 1`} /></span>
                          <div className="arch-parts">{riskParts(c.copy_risk)}</div>
                        </>
                      ) : <>{c.score?.toFixed(2) ?? "—"}<div className="arch-parts">similarity only</div></>}
                    </td>
                    <td className="arch-repos">{c.repos.join(", ")}</td>
                    <td className="num">{c.left === null ? int(c.copies) : (
                      <span className="arch-left">
                        <Meter value={c.copies - c.left} of={c.copies} tone={c.left ? undefined : "ok"} label={`${int(c.copies - c.left)} of ${int(c.copies)} copies replaced`} />
                        <span><b>{int(c.left)}</b> of {int(c.copies)} left</span>
                      </span>
                    )}</td>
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
    </div>
  );
}
