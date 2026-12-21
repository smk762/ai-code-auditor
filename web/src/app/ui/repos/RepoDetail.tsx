"use client";
import type { ReactNode } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { RunStatus } from "@/components/ui";
import type { Json } from "@/lib/api";
import { ago, int, plural, words } from "@/lib/format";
import { findingsUrl, openPacksUrl, prsUrl, reportUrl, runUrl, wikiUrl } from "@/lib/links";
import "./repos.css";

export type Repo = Json<"/audit/repos/summary.json">["repos"][number];
type Check = NonNullable<Repo["readiness"]>["failing"][number];

const none = (why: string) => <span className="muted">— <small>{why}</small></span>;
const checkText = (c: Check) => `${c.label}: ${words(c.status)}${c.detail ? ` (${c.detail})` : ""}`;

export const highFindings = (r: Repo) => (r.findings?.by_severity.HIGH ?? 0) + (r.findings?.by_severity.CRITICAL ?? 0);

export function PacksLine({ r }: { r: Repo }) {
  const p = r.packs;
  const active = p.claimed + p.in_progress;
  return (
    <>
      <AppLink href={openPacksUrl({ repo: r.name })}>{int(p.open)} open</AppLink>
      {!!p.open_high && <> · <AppLink className="hot" href={openPacksUrl({ repo: r.name, severity: "CRITICAL,HIGH" })}>{int(p.open_high)} high+</AppLink></>}
      {!!active && <> · {int(active)} in flight</>}
      {!!p.unverified && <> · {int(p.unverified)} unverified</>}
    </>
  );
}

/** Filters for a repo's findings: in the newest run, or in the older one its numbers come from. */
export const findingsOf = (r: Repo, more: Record<string, string> = {}) =>
  findingsUrl({ ...(r.findings && !r.findings.latest && { run_id: r.findings.run.run_id }), repo: r.name, ...more });

/** When an older run's numbers are from: the newest run didn't scan this repo. */
export function FindingsAge({ r }: { r: Repo }) {
  const f = r.findings;
  if (!f || f.latest) return null;
  return <span className="muted" title="The newest run didn't scan this repo"> · from <a href={runUrl(f.run.run_id)}>{ago(f.run.started_at)}</a></span>;
}

export function FindingsLine({ r }: { r: Repo }) {
  const f = r.findings;
  if (!f) return none("no scan on record");
  if (!f.total) return <>0<FindingsAge r={r} /></>;
  return (
    <>
      <AppLink href={findingsOf(r)}>{int(f.total)}</AppLink>
      {!!f.new && <> · <AppLink href={findingsOf(r, { change: "new" })}>{int(f.new)} new</AppLink></>}
      <span className="muted"> · {int(highFindings(r))} high+</span>
      <FindingsAge r={r} />
      <StackBar parts={SEVERITY_PARTS} counts={f.by_severity} />
    </>
  );
}

/** Open pull requests or issues. Null when the hourly GitHub read hasn't covered this repo: unknown, not zero. */
export function GithubLine({ r, kind }: { r: Repo; kind: "prs" | "issues" }) {
  if (!r.github) return none("not read from GitHub yet");
  const w = r.github[kind];
  if (!w) return none("the GitHub token can't read them");
  return (
    <>
      <ExtLink href={r.github_url ? `${r.github_url}/${kind === "prs" ? "pulls" : "issues"}` : null}>{int(w.open)} open</ExtLink>
      {!!w.blocked && <> · <AppLink className="hot" href={kind === "prs" ? prsUrl({ repo: r.name, state: "blocked" }) : prsUrl({ repo: r.name })}
        title="Why: the pull requests page">{int(w.blocked)} blocked</AppLink></>}
    </>
  );
}

export function TipLine({ r }: { r: Repo }) {
  const t = r.tip;
  if (!t) return none("not polled");
  return (
    <>
      <ExtLink className="mono" href={r.github_url ? `${r.github_url}/commit/${t.sha}` : null}><span className="mono">{t.sha.slice(0, 8)}</span></ExtLink>{" "}
      <span className="muted">{t.committed_at ? `committed ${ago(t.committed_at)}` : `seen ${ago(t.checked_at)}`}</span>
      {t.mirror_behind && (
        <div className="status warn" title="Audits read the mirror, which syncs in the nightly rest window">
          mirror behind, at <span className="mono">{t.mirror_sha?.slice(0, 8)}</span>
        </div>
      )}
    </>
  );
}

export function AuditLine({ r }: { r: Repo }) {
  const a = r.last_audit;
  if (!a) return <span className="muted">never</span>;
  return <><a href={runUrl(a.run_id)}><RunStatus value={a.status} /></a> <span className="muted">{a.pipeline} · {ago(a.at)}</span></>;
}

export function ReadinessLine({ r }: { r: Repo }) {
  const rd = r.readiness;
  if (!rd) return none("not checked");
  if (rd.level === null) return <span className="status warn">unknown{rd.at_least ? ` (at least ${int(rd.at_least)})` : ""}</span>;
  return <>{int(rd.level)} · {rd.name}</>;
}

export function TestEnvLine({ r }: { r: Repo }) {
  const te = r.test_env;
  if (!te) return none("not checked");
  if (te.error) return <span className="hot">check failed</span>;
  if (te.failing.length) return <span className="hot">{int(te.failing.length)} of {int(te.projects)} can&apos;t run tests</span>;
  return <>{int(te.ready)} of {int(te.projects)} ready</>;
}

function Readiness({ r }: { r: Repo }) {
  const rd = r.readiness;
  return (
    <>
      <ReadinessLine r={r} />
      {rd && (
        <>
          {" "}<a className="muted" href="/audit/readiness.json">JSON</a>
          {rd.level === null && rd.reason && <div className="muted">{rd.reason}</div>}
          {!!rd.failing.length && <div>Failing: <ul>{rd.failing.map((c) => <li key={c.id}>{checkText(c)}</li>)}</ul></div>}
          {rd.next_level.length
            ? <details open={!rd.failing.length}><summary>Next level needs</summary><ul>{rd.next_level.map((c) => <li key={c.id}>{checkText(c)}</li>)}</ul></details>
            : rd.level !== null && <div className="muted">Every level reached.</div>}
        </>
      )}
    </>
  );
}

function TestEnv({ r }: { r: Repo }) {
  const te = r.test_env;
  return (
    <>
      <TestEnvLine r={r} />
      {te && <> <a className="muted" href="/audit/test-env.json">JSON</a></>}
      {te?.error && <div className="muted">{te.error}</div>}
      {!!te?.failing.length && (
        <ul>{te.failing.map((p) => <li key={p.project}><span className="mono">{p.project}</span>: {words(p.status)}{!!p.missing.length && ` (${p.missing.join(", ")})`}</li>)}</ul>
      )}
    </>
  );
}

/** Trust ranks of the agents with a pull request here. The rank belongs to the agent and risk tier, not the repo. */
function Autonomy({ r }: { r: Repo }) {
  const au = r.autonomy;
  if (!au) return none("the autonomy config could not be read");
  if (au.pinned) return <><span className="status warn">{au.pinned.rank} (pinned)</span><div className="muted">{au.pinned.reason}</div></>;
  if (!au.units.length) return <>{au.default} <span className="muted">(default: no agent PR here yet)</span></>;
  return (
    <ul>
      {au.units.map((u) => (
        <li key={u.unit}>
          <b>{u.rank}</b> · {u.agent}, {u.tier.toLowerCase()} risk
          <div className="muted">
            harm run {int(u.run)}{u.n !== null && ` of ${int(u.n)}`}
            {!!u.harms && `, ${plural(u.harms, "harm")}`}
            {!!u.waiting && `, ${int(u.waiting)} fix-forward${u.waiting === 1 ? "" : "s"} waiting for a label`}
            , effectiveness {u.verdict ?? "—"}{u.eligible_for && ` (eligible for ${u.eligible_for})`}, {plural(u.prs_here, "PR")} here
            {u.reason && ` — ${u.reason}`}
            {u.prior && <div>{u.prior}</div>}
          </div>
        </li>
      ))}
    </ul>
  );
}

/** Everything known about a repo's state. The repo's page shows its work in its own cards and leaves those rows out. */
export function RepoFacts({ r, work = true }: { r: Repo; work?: boolean }) {
  const rows: [string, ReactNode][] = [
    ...(work ? [
      ["Packs", <><PacksLine r={r} />{!!r.packs.resolved && <span className="muted"> · {int(r.packs.resolved)} resolved</span>}</>],
      ["Findings", <FindingsLine key="f" r={r} />],
      ["Pull requests", <GithubLine key="p" r={r} kind="prs" />],
      ["Last audit", <AuditLine key="a" r={r} />],
    ] as [string, ReactNode][] : []),
    ["Issues", <GithubLine key="i" r={r} kind="issues" />],
    [`${r.tip?.branch ?? "dev"} tip`, <TipLine key="t" r={r} />],
    ["Architecture violations", r.violations === null ? none("no report yet") : r.violations
      ? <a href={reportUrl("architecture_violations.md")}>{int(r.violations)}</a> : "0"],
    ["Test environment", <TestEnv key="te" r={r} />],
    ["Readiness", <Readiness key="rd" r={r} />],
    ["Autonomy", <Autonomy key="au" r={r} />],
  ];
  return <dl className="repo-facts">{rows.map(([k, v]) => [<dt key={k}>{k}</dt>, <dd key={`${k}:v`}>{v}</dd>])}</dl>;
}

export function RepoHead({ r, children }: { r: Repo; children?: ReactNode }) {
  return (
    <header className="page">
      <h1>{r.name}</h1>
      <div className="sub">
        {[
          r.wiki && <a key="w" href={wikiUrl(r.name)}>Wiki</a>,
          r.github_url && <ExtLink key="g" href={r.github_url}>GitHub</ExtLink>,
          children,
        ].filter(Boolean).map((x, i) => <span key={i}>{i > 0 && " · "}{x}</span>)}
      </div>
    </header>
  );
}
