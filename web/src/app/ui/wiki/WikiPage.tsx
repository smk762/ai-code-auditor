"use client";
import { ExtLink } from "@/components/AppLink";
import { Crumbs } from "@/components/Crumbs";
import { Markdown } from "@/components/Markdown";
import { Badge, InfoTip, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural } from "@/lib/format";
import { useHashScroll } from "@/lib/hash";
import { repoUrl, wikiUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { AskRepo } from "./AskRepo";
import { Fresh } from "./Fresh";
import { Regenerate } from "./Regenerate";
import "./wiki.css";

type View = Json<"/audit/wiki/{repo}/{page}/view.json">;

function HowChecked({ v }: { v: View }) {
  if (v.from_data) return <footer>Built from the audit data (findings, packs, violations), not by a model.</footer>;
  return (
    <footer>
      Written by {v.model ?? "a model"} from file notes, then checked against the cited code. {int(v.citations)} citations<InfoTip term="wiki_citation" />, all
      pointing at real lines{!!v.named && `; ${int(v.named)} name a symbol found in the cited lines`}.
      {!!v.dropped.length && (
        <details>
          <summary>{plural(v.dropped.length, "claim")} dropped by the citation check</summary>
          <p>What a dropped claim is<InfoTip term="dropped_claim" /></p>
          <ul>{v.dropped.map((c, i) => <li key={i}><Badge>{c.reason}</Badge> {c.claim}</li>)}</ul>
        </details>
      )}
    </footer>
  );
}

export function WikiPage() {
  const [repo = "", page = ""] = usePathIds("/ui/wiki");
  const { data: v, error, reload } = useApi("/audit/wiki/{repo}/{page}/view.json", { path: { repo, page } }, { skip: !repo || !page });
  useHashScroll(!!v);
  return (
    <>
      <Crumbs items={[{ label: "Wiki", href: "/ui/wiki" }, { label: repo, href: wikiUrl(repo) }, { label: v?.title ?? page }]} />
      {!v ? <Waiting error={error} /> : (
        <div className="wiki">
          <aside className="card" aria-label="Pages">
            <h2>{repo}</h2>
            <ul>
              {v.pages.map((p) => (
                <li key={p.slug}><a href={wikiUrl(repo, p.slug)} aria-current={p.slug === v.slug ? "page" : undefined}>{p.title}{p.stale && <> <Badge title="Its last rebuild failed, so the earlier version is shown">stale</Badge></>}</a></li>
              ))}
            </ul>
            <div className="more">
              <AskRepo repo={repo} />
              <a href={`/ui/wiki?${new URLSearchParams({ repo })}`}>Search this wiki</a>
              <a href={repoUrl(repo)}>About this repo</a>
            </div>
          </aside>
          <div>
            <StaleNote error={error} />
            <div className="meta">
              <span className="mono">{repo} @ {(v.source_sha ?? "").slice(0, 8)}</span>
              {v.github_url && <ExtLink href={v.github_url}>GitHub</ExtLink>}
              <span>built {v.generated_at ? ago(v.generated_at) : "at an unknown time"}</span>
              <span><Fresh behind={v.behind} commits={v.commits} tip={v.tip_sha} />{v.behind && <InfoTip term="wiki_behind" />}</span>
              <Regenerate repo={repo} done={reload} />
            </div>
            <article className="card"><Markdown html={v.html} /></article>
            <HowChecked v={v} />
          </div>
        </div>
      )}
    </>
  );
}
