"use client";
import "../packs/packs.css";
import { useEffect } from "react";
import { AppLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Markdown } from "@/components/Markdown";
import { Card, Grid, InfoTip, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, words } from "@/lib/format";
import { findingsUrl, findingUrl, packUrl, repoUrl, runUrl } from "@/lib/links";
import { PackPrs, PackStatus, WikiLinks } from "../packs/parts";

type Detail = Json<"/audit/findings/{finding_id}/detail.json">;

const Run = ({ id, at }: { id: string; at: string | null }) =>
  <><a className="mono" href={runUrl(id)}>{id}</a> <span className="muted" title={at ?? ""}>({ago(at)})</span></>;

/** The same finding in another run: a link to it, or that the run didn't report it. That means `absent` (new, gone)
 *  only if the run reviewed the file. */
function Seen({ at, absent, unsure }: { at: NonNullable<Detail["previous"]>; absent: string; unsure: string }) {
  return at.finding ? (
    <><a href={findingUrl(at.finding.id)}>Reported</a> in <Run id={at.run_id} at={at.started_at} />
      {at.finding.reworded && <div className="muted">worded as “{at.finding.title}”<InfoTip term="reworded" /></div>}</>
  ) : at.unreviewed ? <>Not reported in <Run id={at.run_id} at={at.started_at} />, which didn&apos;t review all of this file<InfoTip term="not_reviewed" />: {unsure}</>
    : <>{absent}: not reported in <Run id={at.run_id} at={at.started_at} /></>;
}

/** One finding. `compact` is the side panel's version: the same parts in one column. */
export function FindingDetail({ id, compact = false }: { id: string; compact?: boolean }) {
  const { data, error } = useApi("/audit/findings/{finding_id}/detail.json", { path: { finding_id: Number(id) } }, { skip: !id });
  const { state: handoff, handOff, close } = useHandoff();
  const title = data?.finding.title;
  useEffect(() => { if (!compact && title) document.title = `${title} · ai-code-auditor`; }, [compact, title]);
  if (!data) return <Waiting error={error} />;
  const { finding: f, run, previous, newest, pack } = data;

  const says = (
    <section className={`card ${compact ? "" : "span-8"}`} aria-label="Details">
      {!pack ? <p className="muted">Only the title was stored: this finding has no pack, which is where the details are kept.</p> : (
        <>
          <h2>What is wrong</h2>
          {pack.description_html ? <Markdown html={pack.description_html} /> : <p className="muted">Its pack gives no description.</p>}
          {pack.recommendation_html && <><h2 className="spaced">What to do</h2><Markdown html={pack.recommendation_html} /></>}
        </>
      )}
    </section>
  );
  const work = pack && (
    <Card title="Pack">
      <p><PackStatus value={pack.status} /> · <a href={packUrl(pack.id)}>{pack.title}</a> <span className="muted">({words(pack.kind)})</span></p>
      {pack.status === "open" && <p><button type="button" className="primary" disabled={handoff.busy} onClick={() => void handOff([pack.id])}>Copy agent instruction</button></p>}
      <HandoffBox state={handoff} close={close} />
      <dl><dt>Pull requests</dt><dd><PackPrs draft={pack.draft_pr_url} merged={pack.merged_prs} /></dd></dl>
    </Card>
  );
  const runs = (
    <Card title="Across runs" info="Where this finding was reported: in the run it is shown from, the run before that one, and the newest run of its repo. A run that reported it under other words still counts as reporting it.">
      <dl>
        <dt>This run</dt><dd><Run id={run.run_id} at={run.started_at} /></dd>
        <dt>Run before</dt><dd>{previous ? <Seen at={previous} absent="New here" unsure="it may be older" /> : <span className="muted">no earlier run scanned {f.repo}</span>}</dd>
        <dt>Newest run</dt><dd>{newest ? <Seen at={newest} absent="Gone" unsure="it may still be there" /> : <span className="muted">this is the newest audit of {f.repo}</span>}</dd>
      </dl>
    </Card>
  );
  const related = (
    <Card title="Related">
      <dl>
        <dt>Repo</dt><dd><AppLink href={repoUrl(f.repo)}>{f.repo}</AppLink> · <AppLink href={findingsUrl({ run_id: run.run_id, repo: f.repo })}>its findings in this run</AppLink></dd>
        <dt>Wiki</dt><dd><WikiLinks repo={f.repo} pages={data.wiki} /></dd>
      </dl>
      {!!data.same_file.length && (
        <details open={data.same_file.length <= 5}>
          <summary>{int(data.same_file_total)} more in this file{data.same_file_total > data.same_file.length && `, the first ${int(data.same_file.length)} shown`}</summary>
          <ul className="plain">{data.same_file.map((o) => <li key={o.id}><Severity value={o.severity} /> <a href={findingUrl(o.id)}>{o.title}</a> <span className="muted">line {o.line}</span></li>)}</ul>
        </details>
      )}
    </Card>
  );
  return (
    <div className="item-detail">
      <header className="page">
        <h1>{f.title}</h1>
        <div className="sub">
          <Severity value={f.severity} /> · <AppLink href={repoUrl(f.repo)}>{f.repo}</AppLink> · <span className="mono" title={f.file_path}>{f.path}{f.line ? `:${f.line}` : ""}</span>
          {" · "}{words(f.type)}<InfoTip term="finding_type" /> · found by {f.source}<InfoTip term="source" /> · <a href={`/audit/findings/${f.id}/detail.json`}>JSON</a>
        </div>
      </header>
      <StaleNote error={error} />
      {compact ? <div className="stack">{says}{work}{runs}{related}</div>
        : <Grid>{says}<div className="stack span-4">{work}{runs}{related}</div></Grid>}
    </div>
  );
}
