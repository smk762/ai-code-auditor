"use client";
import { RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { SearchBox } from "@/components/SearchBox";
import { Empty, FoldCard, PageHead, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { repoUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { AuditLine, FindingsLine, GithubLine, PacksLine, ReadinessLine, type Repo, RepoFacts, RepoHead, TestEnvLine, TipLine } from "./RepoDetail";
import { shown, SORT_OPTIONS } from "./sort";

type Data = Json<"/audit/repos/summary.json">;
const FILTERS = { sort: "name", q: "" };

/** Level beside how fixes ended (#164): whether readiness predicts waived or unverified outcomes. */
function ReadinessOutcomes({ rd }: { rd: Data["readiness"] }) {
  if (!rd?.comparison) return null;
  const pct = (v: number | null) => (v === null ? "—" : `${(v * 100).toFixed(1)}%`);
  const { min_sample: min, by_level: levels } = rd.comparison;
  return (
    <FoldCard panel="readiness" className="readiness" title="Readiness against fix outcomes"
      hint={<>For reading only: no gate or autonomy decision uses it until a level is shown to predict outcomes. Waived: share of
        resolutions at the evidence bar that were resolved on a waiver. Unverified: share of judged packs left unverified. As of {ago(rd.at)}.</>}>
      <div className="table-wrap"><table>
        <thead><tr><th>Level</th><th className="num">Repos</th><th className="num">Waived</th><th className="num">Unverified</th></tr></thead>
        <tbody>
          {levels.map((g) => (
            <tr key={g.level} className={g.insufficient ? "few" : undefined}>
              <td>{g.level === "unknown" ? "unknown" : `${g.level} · ${g.name}`}{g.insufficient && <small> (fewer than {int(min)} judged packs: too few to read)</small>}</td>
              <td className="num" title={g.repos.join(", ")}>{int(g.repos.length)}</td>
              <td className="num">{pct(g.waived_rate)} <span className="muted">of {int(g.waived_n)}</span></td>
              <td className="num">{pct(g.unverified_rate)} <span className="muted">of {int(g.unverified_n)}</span></td>
            </tr>
          ))}
        </tbody>
      </table></div>
    </FoldCard>
  );
}

function Sub({ d }: { d: Data }) {
  const fr = d.findings_run;
  return (
    <>
      {plural(d.repos.length, "repo")}
      {fr && <> · findings from <a className="mono" href={runUrl(fr.run_id)}>{fr.run_id}</a> ({ago(fr.started_at)}){!d.findings_has_baseline && ", no baseline for “new”"}</>}
      {d.poll_updated_at && <> · dev tips polled {ago(d.poll_updated_at)}</>}
      {d.pr_intel_at && <> · pull requests and issues as of {ago(d.pr_intel_at)}</>}
    </>
  );
}

function Row({ r, children }: { r: Repo; children: React.ReactNode }) {
  return (
    <>
      <td className="name">{children}</td>
      <td><PacksLine r={r} /></td>
      <td><FindingsLine r={r} /></td>
      <td><GithubLine r={r} kind="prs" /></td>
      <td><GithubLine r={r} kind="issues" /></td>
      <td><AuditLine r={r} /></td>
      <td><TipLine r={r} /></td>
      <td><TestEnvLine r={r} /></td>
      <td><ReadinessLine r={r} /></td>
    </>
  );
}

export function ReposPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const { data, error } = useApi("/audit/repos/summary.json");
  const rows = data && shown(data.repos, f.q, f.sort);
  const panel = useListPanel("repos", rows?.map((r) => r.name), repoUrl);
  return (
    <div className="repos">
      <PageHead title="Repos" sub={data && <Sub d={data} />} />
      {!!data?.errors.length && <p className="err" role="alert">Some data is missing: {data.errors.join("; ")}</p>}
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <SearchBox value={f.q} label="Filter repos" placeholder="Filter repos…" onChange={(q) => set({ q })} />
          <label>Sort{" "}
            <select value={f.sort} onChange={(e) => set({ sort: e.target.value })}>
              {SORT_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </label>
        </div>
        {data && <StaleNote error={error} />}
        {!rows ? <Waiting error={error} /> : !rows.length ? <Empty>No repos match.</Empty> : (
          <div className="table-wrap">
            <table className="rows">
              <thead><tr>
                <th>Repo</th><th>Packs</th><th>Findings</th><th>Pull requests</th><th>Issues</th><th>Last audit</th><th>Dev tip</th><th>Test env</th><th>Readiness</th>
              </tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.name} {...rowProps(panel, r.name)}><Row r={r}><RowLink panel={panel} id={r.name}>{r.name}</RowLink></Row></tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      {data && <div className="grid"><ReadinessOutcomes rd={data.readiness} /></div>}
      <SidePanel panel={panel} label="Repo">
        {(id) => {
          const r = data?.repos.find((x) => x.name === id);
          if (!r) return data ? <Empty>No enabled repo named {id}.</Empty> : <Waiting error={error} />;
          return <><RepoHead r={r} /><section className="card"><RepoFacts r={r} /></section></>;
        }}
      </SidePanel>
    </div>
  );
}
