"use client";
import { Badge, Card, Empty, Grid, Kpi, PageHead, Pick, StaleNote, Th, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import type { Column } from "@/lib/table";
import { ago, int, plural } from "@/lib/format";
import { wikiUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { Fresh } from "./Fresh";
import "./wiki.css";

const SEARCH = { q: "", repo: "" };
type Repo = Json<"/audit/wiki">["repos"][number];
const REPO: Column<Repo>[] = [
  { key: "repo", label: "Repo" },
  { key: "pages", label: "Pages", num: true, value: (r) => r.pages.length },
  { key: "stale", label: "Stale pages", num: true, term: "stale_page", value: (r) => r.pages.filter((p) => p.stale).length },
  { key: "built_at", label: "Built" },
  { key: "source_sha", label: "Built from commit" },
  { key: "behind", label: "Behind dev", term: "wiki_behind" },
  { key: "commits", label: "Commits behind", num: true },
  { key: "citations", label: "Citations checked", num: true, term: "wiki_citation" },
  { key: "dropped_claims", label: "Claims dropped", num: true, term: "dropped_claim" },
];

/** A count beside a bar of it, on the scale of the column's largest: which rows stand out, at a glance. */
function Scaled({ n, max, tone }: { n: number; max: number; tone?: "warn" }) {
  return (
    <span className="wiki-scaled">
      <span className="bar" aria-hidden="true"><i className={tone} style={{ width: `${max > 0 ? (n / max) * 100 : 0}%` }} /></span>
      <span>{int(n)}</span>
    </span>
  );
}

function Results({ q, repo }: { q: string; repo: string }) {
  const { data, error } = useApi("/audit/wiki/search.json", { query: { q, repo } });
  if (!data) return error ? <p className="err" role="alert">Search is not available: {error}</p> : <Empty>Searching…</Empty>;
  if (!data.hits.length) return <Empty>Nothing in the wiki matches.</Empty>;
  return (
    <ul className="hits">
      {data.hits.map((h, i) => (
        <li key={`${h.url}:${i}`}><a href={h.url}>{h.title}</a>{h.repo && <span className="muted"> · {h.repo}</span>}<p>{h.text}</p></li>
      ))}
    </ul>
  );
}

export function WikiHomePage() {
  const { state: f, set, push } = useUrlState(SEARCH);
  const { data: d, error } = useApi("/audit/wiki");
  const repos = d?.repos ?? [];
  const sum = (of: (r: Repo) => number) => repos.reduce((a, r) => a + of(r), 0);
  const pages = sum((r) => r.pages.length), stale = sum((r) => r.pages.filter((p) => p.stale).length);
  // `behind` is null where the built commit or the dev tip is not known: such a repo is neither behind nor up to date.
  const compared = repos.filter((r) => r.behind !== null).length, behind = repos.filter((r) => r.behind).length;
  const citations = sum((r) => r.citations), dropped = sum((r) => r.dropped_claims);
  const mostBehind = Math.max(1, ...repos.map((r) => r.commits ?? 0)), mostDropped = Math.max(0, ...repos.map((r) => r.dropped_claims));
  return (
    <div className="wiki-home">
      <PageHead title="Wiki" sub={d && `${plural(d.repos.length, "repo")} · generated from the code, every claim cited and checked · updated ${ago(d.updated_at)}`} />
      <Grid>
        <Card>
          <form role="search" className="toolbar" onSubmit={(e) => { e.preventDefault(); push({ q: String(new FormData(e.currentTarget).get("q") ?? "").trim() }); }}>
            <input key={f.q} type="search" name="q" defaultValue={f.q} maxLength={2000} placeholder="Search the wiki…" aria-label="Search the wiki" />
            <Pick label="In" value={f.repo} onChange={(v) => set({ repo: v })} options={Object.fromEntries((d?.repos ?? []).map((r) => [r.repo, null]))} all="all repos" />
            <button className="primary">Search</button>
            {f.q && <button type="button" className="secondary" onClick={() => push({ q: "" })}>Clear</button>}
          </form>
          {f.q && <Results q={f.q} repo={f.repo} />}
        </Card>
        {!!d?.repos.length && (
          <>
            <Kpi label="Repos with a wiki" value={int(d.repos.length)} note={d.missing.length ? `${int(d.missing.length)} without one` : "every repo"} />
            <Kpi label="Behind dev" value={compared ? int(behind) : "—"} term="wiki_behind"
              note={compared === d.repos.length ? `of ${plural(d.repos.length, "repo")}` : `of ${int(compared)} compared with dev · ${int(d.repos.length - compared)} not known`} />
            <Kpi label="Stale pages" value={int(stale)} note={`of ${plural(pages, "page")}`} term="stale_page" />
            <Kpi label="Claims dropped" value={int(dropped)} note={`${int(citations)} citations checked`} term="dropped_claim" />
          </>
        )}
        <Card title="Repos">
          {d && <StaleNote error={error} />}
          {!d ? <Waiting error={error} /> : !d.repos.length ? <Empty>No wiki built yet. Run <code>ai-audit wiki build --dry-run</code>.</Empty> : (
            <>
              <div className="table-wrap"><table>
                <thead><tr>
                  <Th>Repo</Th>
                  <Th info="Each page of the repo's wiki. One marked stale could not be rebuilt last time, so its earlier version is shown.">Pages</Th>
                  <Th>Built</Th>
                  <Th term="wiki_behind">Code</Th>
                  <Th num term="wiki_citation">Citations checked</Th>
                  <Th num term="dropped_claim">Claims dropped</Th>
                </tr></thead>
                <tbody>
                  {d.repos.map((r) => (
                    <tr key={r.repo}>
                      <td className="name"><a href={wikiUrl(r.repo, r.pages[0]?.slug ?? "overview")}>{r.repo}</a></td>
                      <td>{r.pages.map((p, i) => (
                        <span key={p.slug}>{i > 0 && " · "}<a href={wikiUrl(r.repo, p.slug)}>{p.title}</a>{p.stale && <> <Badge>stale</Badge></>}</span>
                      ))}</td>
                      <td className="muted">{ago(r.built_at)}</td>
                      <td>
                        <span className="mono">{(r.source_sha ?? "").slice(0, 8)}</span> <Fresh behind={r.behind} commits={r.commits} tip={r.tip_sha} />
                        {!!r.commits && <span className="bar behind" aria-hidden="true"><i className="warn" style={{ width: `${(r.commits / mostBehind) * 100}%` }} /></span>}
                      </td>
                      <td className="num">{int(r.citations)}</td>
                      <td className="num"><Scaled n={r.dropped_claims} max={mostDropped} tone="warn" /></td>
                    </tr>
                  ))}
                </tbody>
              </table></div>
              <div className="chart-foot">
                <div>Bars compare the repos in this list with each other.</div>
                <ViewData id="repos" title="Wikis by repo" columns={REPO} rows={d.repos} keyOf={(r) => r.repo} />
              </div>
            </>
          )}
        </Card>
        {!!d?.missing.length && (
          <Card title="Without a wiki"><ul>{d.missing.map((m) => <li key={m.repo}><b>{m.repo}</b>: {m.reason}</li>)}</ul></Card>
        )}
      </Grid>
    </div>
  );
}
