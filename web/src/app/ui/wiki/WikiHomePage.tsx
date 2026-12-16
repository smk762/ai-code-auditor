"use client";
import { Card, Empty, Grid, PageHead, Pick, StaleNote, Waiting } from "@/components/ui";
import { useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { wikiUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { Fresh } from "./Fresh";
import "./wiki.css";

const SEARCH = { q: "", repo: "" };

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
        <Card title="Repos">
          {d && <StaleNote error={error} />}
          {!d ? <Waiting error={error} /> : !d.repos.length ? <Empty>No wiki built yet. Run <code>ai-audit wiki build --dry-run</code>.</Empty> : (
            <div className="table-wrap"><table>
              <thead><tr><th>Repo</th><th>Pages</th><th>Built</th><th>Code</th><th className="num">Citations checked</th><th className="num">Claims dropped</th></tr></thead>
              <tbody>
                {d.repos.map((r) => (
                  <tr key={r.repo}>
                    <td className="name"><a href={wikiUrl(r.repo, r.pages[0]?.slug ?? "overview")}>{r.repo}</a></td>
                    <td>{r.pages.map((p, i) => (
                      <span key={p.slug}>{i > 0 && " · "}<a href={wikiUrl(r.repo, p.slug)}>{p.title}</a>{p.stale && <span className="muted"> (stale)</span>}</span>
                    ))}</td>
                    <td className="muted">{ago(r.built_at)}</td>
                    <td><span className="mono">{(r.source_sha ?? "").slice(0, 8)}</span> <Fresh behind={r.behind} commits={r.commits} tip={r.tip_sha} /></td>
                    <td className="num">{int(r.citations)}</td><td className="num">{int(r.dropped_claims)}</td>
                  </tr>
                ))}
              </tbody>
            </table></div>
          )}
        </Card>
        {!!d?.missing.length && (
          <Card title="Without a wiki"><ul>{d.missing.map((m) => <li key={m.repo}><b>{m.repo}</b>: {m.reason}</li>)}</ul></Card>
        )}
      </Grid>
    </div>
  );
}
