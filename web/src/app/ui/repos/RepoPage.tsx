"use client";
import { AppLink, ExtLink } from "@/components/AppLink";
import { Crumbs } from "@/components/Crumbs";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Card, Empty, Grid, Kpi, RunStatus, Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, words } from "@/lib/format";
import { findingUrl, openPacksUrl, packsUrl, packUrl, prsUrl, repoUrl, runUrl } from "@/lib/links";
import { usePathIds } from "@/lib/location";
import { FindingsAge, findingsOf, highFindings, RepoFacts, RepoHead } from "./RepoDetail";

type Data = Json<"/audit/repos/{repo}/page.json">;

function Body({ d }: { d: Data }) {
  const { repo: r } = d;
  const { packs, findings, github } = r;
  const run = findings?.run;
  const active = packs.claimed + packs.in_progress;
  return (
    <>
      {!!d.errors.length && <p className="err" role="alert">Some data is missing: {d.errors.join("; ")}</p>}
      <Grid label="Headline numbers">
        <Kpi label="Open packs" value={<AppLink href={openPacksUrl({ repo: r.name })}>{int(packs.open)}</AppLink>}
          note={<><AppLink href={openPacksUrl({ repo: r.name, severity: "CRITICAL,HIGH" })}>{int(packs.open_high)} high+</AppLink> · {int(active)} in flight · {int(packs.unverified)} unverified · {int(packs.resolved)} resolved</>} />
        <Kpi label="Findings" value={findings ? <AppLink href={findingsOf(r)}>{int(findings.total)}</AppLink> : "—"}
          note={findings ? <><AppLink href={findingsOf(r, { change: "new" })}>{int(findings.new)} new</AppLink> · {int(highFindings(r))} high+{!findings.has_baseline && " · no baseline for “new”"}<FindingsAge r={r} /></> : "no scan on record"} />
        <Kpi label="Pull requests" value={github ? <AppLink href={prsUrl({ repo: r.name })}>{int(github.prs.open)}</AppLink> : "—"}
          note={github ? <><AppLink href={prsUrl({ repo: r.name, state: "blocked" })}>{int(github.prs.blocked)} blocked</AppLink> · <ExtLink href={r.github_url && `${r.github_url}/pulls`}>on GitHub</ExtLink></> : "not read from GitHub yet"} />
        <Kpi label="Last audit" value={r.last_audit ? <a href={runUrl(r.last_audit.run_id)}><RunStatus value={r.last_audit.status} /></a> : "never"}
          note={r.last_audit ? `${r.last_audit.pipeline} · ${ago(r.last_audit.at)}` : ""} />
      </Grid>
      <Grid>
        <Card span={6} title="Packs to do" hint={<>Most severe first · <AppLink href={packsUrl({ repo: r.name })}>all packs</AppLink></>}>
          {!d.top_packs.length ? <Empty>No packs to do.</Empty> : (
            <div className="table-wrap"><table><tbody>
              {d.top_packs.map((p) => (
                <tr key={p.id}>
                  <td><Severity value={p.severity} /></td>
                  <td><a href={packUrl(p.id)}>{p.title}</a><div className="muted mono">{p.path}</div></td>
                  <td>{words(p.status)}</td>
                </tr>
              ))}
            </tbody></table></div>
          )}
        </Card>
        <Card span={6} title="Findings" hint={run
          ? <>Most severe first, from <a className="mono" href={runUrl(run.run_id)}>{run.run_id}</a> ({ago(run.started_at)}){!findings?.latest && ": the newest run didn't scan this repo"} · <AppLink href={findingsOf(r)}>all findings</AppLink></>
          : "From the newest finished audit."}>
          {findings && <StackBar parts={SEVERITY_PARTS} counts={findings.by_severity} legend />}
          {!d.top_findings.length ? <Empty>{findings ? "No findings." : "No scan on record."}</Empty> : (
            <div className="table-wrap"><table><tbody>
              {d.top_findings.map((f) => (
                <tr key={f.id}>
                  <td><Severity value={f.severity} /></td>
                  <td><a href={findingUrl(f.id)}>{f.title}</a><div className="muted mono">{f.path}{f.line ? `:${f.line}` : ""}</div></td>
                </tr>
              ))}
            </tbody></table></div>
          )}
        </Card>
        <Card span={6} title="Open pull requests" hint={<>As of {ago(d.pr_intel_at)} · <AppLink href={prsUrl({ repo: r.name })}>why each is stuck</AppLink></>}>
          {!d.prs.length ? <Empty>{github ? "None open." : "Not read from GitHub yet."}</Empty> : (
            <div className="table-wrap"><table><tbody>
              {d.prs.slice(0, 10).map((p) => (
                <tr key={p.ref}>
                  <td><ExtLink href={p.url}>#{p.number}</ExtLink></td>
                  <td><AppLink href={prsUrl({ open: p.ref })}>{p.title}</AppLink><div className="muted">{p.next_action}</div></td>
                  <td>{p.state}</td>
                </tr>
              ))}
            </tbody></table></div>
          )}
          {d.prs.length > 10 && <p className="hint">Showing 10 of {int(d.prs.length)}.</p>}
        </Card>
        <Card span={6} title="Recent audits" hint="Every pipeline, newest first.">
          {!d.audits.length ? <Empty>Never audited.</Empty> : (
            <div className="table-wrap"><table><tbody>
              {d.audits.map((a) => (
                <tr key={a.run_id}>
                  <td><a className="mono" href={runUrl(a.run_id)}>{a.run_id}</a></td>
                  <td><RunStatus value={a.status} /></td><td className="muted">{a.pipeline} · {ago(a.at)}</td>
                </tr>
              ))}
            </tbody></table></div>
          )}
        </Card>
        <Card title="State" hint={d.poll_updated_at ? `Dev tips polled ${ago(d.poll_updated_at)}.` : undefined}><RepoFacts r={r} work={false} /></Card>
      </Grid>
    </>
  );
}

export function RepoPage() {
  const name = usePathIds("/ui/repos")[0] ?? "";
  const { data, error } = useApi("/audit/repos/{repo}/page.json", { path: { repo: name } }, { skip: !name });
  return (
    <>
      <Crumbs items={[{ label: "Repos", href: "/ui/repos" }, { label: name }]} list="repos" base="/ui/repos" id={name} urlOf={repoUrl} />
      {!data ? <Waiting error={error} /> : <><RepoHead r={data.repo} /><StaleNote error={error} /><Body d={data} /></>}
    </>
  );
}
