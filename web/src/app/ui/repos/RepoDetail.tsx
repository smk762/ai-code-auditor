"use client";
import type { ReactNode } from "react";
import { AppLink, ExtLink } from "@/components/AppLink";
import { Meter } from "@/components/marks";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { InfoTip, RunStatus, Tip, type TipProps } from "@/components/ui";
import type { Json } from "@/lib/api";
import { ago, int, plural, words } from "@/lib/format";
import { findingsUrl, openPacksUrl, prsUrl, reportUrl, runUrl, wikiUrl } from "@/lib/links";
import { HIGH_PARTS, highParts, ScaledBar, STATUS_PARTS, WORK_PARTS } from "./marks";
import "./repos.css";

export type Repo = Json<"/audit/repos/summary.json">["repos"][number];
type Check = NonNullable<Repo["readiness"]>["failing"][number];

/** The readiness levels above none: runs, checked, documented, guarded (auditor/repo_readiness.py). */
export const LEVELS = 4;

const none = (why: string) => <span className="muted">— <small>{why}</small></span>;
const checkText = (c: Check) => `${c.label}: ${words(c.status)}${c.detail ? ` (${c.detail})` : ""}`;

export const highFindings = (r: Repo) => (r.findings?.by_severity.HIGH ?? 0) + (r.findings?.by_severity.CRITICAL ?? 0);
/** A repo's open work, as the three parts every bar of it is split in. */
export const workOf = (r: Repo) => ({ todo: r.packs.open, in_flight: r.packs.claimed + r.packs.in_progress, unverified: r.packs.unverified });
export const openWork = (r: Repo) => { const w = workOf(r); return w.todo + w.in_flight + w.unverified; };

/** Open packs: the count, how many are critical or high, and the open work as a bar on the list's shared scale. */
export function PacksCell({ r, max }: { r: Repo; max: number }) {
  const p = r.packs;
  return (
    <>
      <AppLink href={openPacksUrl({ repo: r.name })}>{int(p.open)}</AppLink>
      {!!p.open_high && <> · <AppLink className="hot" href={openPacksUrl({ repo: r.name, severity: "CRITICAL,HIGH" })}>{int(p.open_high)} high+</AppLink></>}
      <ScaledBar parts={WORK_PARTS} counts={workOf(r)} max={max} />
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

/** Findings: the count, the new ones, and the severities as a bar on the list's shared scale (`max`), or with its
 *  numbers under it where the repo stands alone. In the list the bar is high and critical against the rest. */
export function FindingsCell({ r, max }: { r: Repo; max?: number }) {
  const f = r.findings;
  if (!f) return none("no scan on record");
  if (!f.total) return <>0<FindingsAge r={r} /></>;
  return (
    <>
      <AppLink href={findingsOf(r)}>{int(f.total)}</AppLink>
      {!!f.new && <> · <AppLink href={findingsOf(r, { change: "new" })}>{int(f.new)} new</AppLink></>}
      <FindingsAge r={r} />
      {/* in the list the row also draws open work, whose colours the severity scale repeats: two parts there */}
      {max ? <ScaledBar parts={HIGH_PARTS} counts={highParts(f.by_severity)} max={max} more={SEVERITY_PARTS.map((p) => `${p.label} ${f.by_severity[p.key] ?? 0}`).join(", ")} /> : <StackBar parts={SEVERITY_PARTS} counts={f.by_severity} legend />}
    </>
  );
}

/** Open pull requests or issues. Null when the hourly GitHub read hasn't covered this repo: unknown, not zero. */
export function GithubLine({ r, kind, short = false }: { r: Repo; kind: "prs" | "issues"; short?: boolean }) {
  if (!r.github) return none("not read from GitHub yet");
  const w = r.github[kind];
  if (!w) return none("the GitHub token can't read them");
  return (
    <>
      <ExtLink href={r.github_url ? `${r.github_url}/${kind === "prs" ? "pulls" : "issues"}` : null}>{int(w.open)}{!short && " open"}</ExtLink>
      {!!w.blocked && <> · <AppLink className="hot" href={kind === "prs" ? prsUrl({ repo: r.name, state: "blocked" }) : prsUrl({ repo: r.name })}
        title="Why: the pull requests page">{int(w.blocked)} blocked</AppLink></>}
    </>
  );
}

/** `tip`: explain "mirror behind" beside it, where no heading does. */
export function TipLine({ r, tip = false }: { r: Repo; tip?: boolean }) {
  const t = r.tip;
  if (!t) return none("not polled");
  return (
    <>
      <ExtLink className="mono" href={r.github_url ? `${r.github_url}/commit/${t.sha}` : null}><span className="mono">{t.sha.slice(0, 8)}</span></ExtLink>{" "}
      <span className="muted">{t.committed_at ? ago(t.committed_at) : `seen ${ago(t.checked_at)}`}</span>
      {t.mirror_behind && (
        <div className="status warn" title="Audits read the mirror, which syncs in the nightly rest window">
          mirror behind, at <span className="mono">{t.mirror_sha?.slice(0, 8)}</span>{tip && <InfoTip term="mirror_behind" />}
        </div>
      )}
    </>
  );
}

export function AuditLine({ r, pipeline = false }: { r: Repo; pipeline?: boolean }) {
  const a = r.last_audit;
  if (!a) return <span className="muted">never</span>;
  return <><a href={runUrl(a.run_id)}><RunStatus value={a.status} /></a> <span className="muted">{pipeline && `${a.pipeline} · `}{ago(a.at)}</span></>;
}

/** The level as one block per level, and its name. An unknown level fills what it is known to have reached. */
export function ReadinessLine({ r, short = false }: { r: Repo; short?: boolean }) {
  const rd = r.readiness;
  if (!rd) return none("not checked");
  if (rd.level === null) {
    return (
      <>
        <Meter steps value={rd.at_least ?? 0} of={LEVELS} tone="warn" label={`Level unknown, at least ${int(rd.at_least)} of ${LEVELS}`} />{" "}
        <span className="status warn" title={rd.reason || undefined}>unknown{rd.at_least ? (short ? `, ${int(rd.at_least)}+` : ` (at least ${int(rd.at_least)})`) : ""}</span>
      </>
    );
  }
  return <><Meter steps value={rd.level} of={LEVELS} label={`Level ${int(rd.level)} of ${LEVELS}: ${rd.name}`} /> {int(rd.level)} · {rd.name}</>;
}

/** How many of the repo's projects can run their tests, as a meter and in words. */
export function TestEnvLine({ r, short = false }: { r: Repo; short?: boolean }) {
  const te = r.test_env;
  if (!te) return none("not checked");
  if (te.error) return <span className="hot">check failed</span>;
  const said = `${int(te.ready)} of ${int(te.projects)} ready`;
  return (
    <>
      <Meter value={te.ready} of={te.projects} tone={te.failing.length ? "critical" : undefined} label={`${said} to run tests`} />{" "}
      {te.failing.length ? <span className="hot">{short ? `${int(te.ready)} of ${int(te.projects)}` : said}</span> : short ? `${int(te.ready)} of ${int(te.projects)}` : said}
    </>
  );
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

const AUTONOMY_INFO = "What each agent with a pull request here may do. The rank belongs to the agent and its risk tier, " +
  "the same in every repo, unless a person's override holds this repo at one.";
/** The server's effectiveness verdict in words. It is about the rate of fixes coming back, so "above" is the bad
 *  side: said bare beside "fixes holding" it would read the other way round. */
const CAME_BACK: Record<string, string> = {
  short: "too few packs to say", below: "below tolerance", above: "above tolerance", unclear: "unclear",
};

/** Trust ranks of the agents with a pull request here, each with the record behind it in plain words. The rank is
 *  the server's; nothing here works one out. */
function Autonomy({ r }: { r: Repo }) {
  const au = r.autonomy;
  if (!au) return none("the autonomy config could not be read");
  if (au.pinned) {
    return (
      <>
        <span className="status warn">Held at {au.pinned.rank} by an override</span><InfoTip term="rank" />
        <div className="muted">{au.pinned.reason}</div>
      </>
    );
  }
  if (!au.units.length) return <>{au.default}<InfoTip term="rank" /> <span className="muted">(the default: no agent has a pull request here yet)</span></>;
  return (
    <ul className="units">
      {au.units.map((u) => (
        <li key={u.unit}>
          <b>{u.rank}</b><InfoTip term="rank" /> · {u.agent}, {u.tier.toLowerCase()} risk<InfoTip term="unit" /> · {plural(u.prs_here, "pull request")} here
          <div>
            {u.n !== null && <><Meter value={u.run} of={u.n} label={`${int(u.run)} of ${int(u.n)} merges in a row without harm`} />{" "}</>}
            {int(u.run)}{u.n !== null && ` of ${int(u.n)}`} merges in a row without harm<InfoTip term="harm" />
            {!!u.harms && <span className="hot"> · {plural(u.harms, "harm")}</span>}
          </div>
          {!!u.waiting && <div>{int(u.waiting)} later {u.waiting === 1 ? "fix waits" : "fixes wait"} for a person&apos;s label<InfoTip term="fix_forward" /></div>}
          <div>
            Fixes coming back: <b>{u.verdict ? CAME_BACK[u.verdict] ?? u.verdict : "—"}</b>
            <InfoTip label="About fixes coming back">Effectiveness: whether this agent&apos;s fixes stay fixed, judged from how often a pack it resolved comes back, set against the tolerance for its risk tier. Below is the good side. The verdict is the server&apos;s.</InfoTip>
            {u.eligible_for && <> · record would earn {u.eligible_for}<InfoTip label="About a rank the record would earn">The record meets the rule for this rank, but the rank is held lower: by the configured ceiling, which caps every rank until a person raises it, or by a person&apos;s override. The line under this says which.</InfoTip></>}
          </div>
          {u.reason && <div className="muted">{u.reason}</div>}
          {u.prior && <div className="muted">{u.prior}</div>}
        </li>
      ))}
    </ul>
  );
}

/** Everything known about a repo's state. The repo's page shows its work in its own cards and leaves those rows out. */
export function RepoFacts({ r, work = true }: { r: Repo; work?: boolean }) {
  const counts = { ...workOf(r), resolved: r.packs.resolved, wontfix: r.packs.wontfix, obsolete: r.packs.obsolete };
  const rows: [string, ReactNode, TipProps?][] = [
    ...(work ? [
      ["Packs", <>
        <AppLink href={openPacksUrl({ repo: r.name })}>{int(r.packs.open)} open</AppLink>
        {!!r.packs.open_high && <> · <AppLink className="hot" href={openPacksUrl({ repo: r.name, severity: "CRITICAL,HIGH" })}>{int(r.packs.open_high)} high+</AppLink><InfoTip term="high_plus" /></>}
        <StackBar parts={STATUS_PARTS} counts={counts} legend />
      </>, { term: "pack" }],
      ["Findings", <FindingsCell key="f" r={r} />, { term: "finding" }],
      ["Pull requests", <GithubLine key="p" r={r} kind="prs" />],
      ["Last audit", <AuditLine key="a" r={r} pipeline />],
    ] as [string, ReactNode, TipProps?][] : []),
    ["Issues", <GithubLine key="i" r={r} kind="issues" />],
    [`${r.tip?.branch ?? "dev"} tip`, <TipLine key="t" r={r} tip />, { term: "dev_tip" }],
    ["Architecture violations", r.violations === null ? none("no report yet") : r.violations
      ? <a href={reportUrl("architecture_violations.md")}>{int(r.violations)}</a> : "0", { term: "violation" }],
    ["Test environment", <TestEnv key="te" r={r} />, { term: "test_env" }],
    ["Readiness", <Readiness key="rd" r={r} />, { term: "readiness" }],
    ["Autonomy", <Autonomy key="au" r={r} />, { info: AUTONOMY_INFO }],
  ];
  return <dl className="repo-facts">{rows.map(([k, v, tip]) => [<dt key={k}>{k}<Tip {...tip} of={k} /></dt>, <dd key={`${k}:v`}>{v}</dd>])}</dl>;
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
