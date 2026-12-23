"use client";
import { AppLink } from "@/components/AppLink";
import { DataTable } from "@/components/DataTable";
import { type ListPanel, RowLink, rowProps, SidePanel, useListPanel } from "@/components/ListPanel";
import { SearchBox } from "@/components/SearchBox";
import { Empty, FoldCard, Grid, InfoTip, Kpi, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, pct, plural, SEVERITIES } from "@/lib/format";
import { define } from "@/lib/glossary";
import { findingsUrl, openPacksUrl, prsUrl, repoUrl, runUrl } from "@/lib/links";
import { useUrlState } from "@/lib/location";
import { packStatus, series } from "@/lib/palette";
import type { Column } from "@/lib/table";
import { HIGH_PARTS, Key, RateRows, scaleFor, WORK_PARTS } from "./marks";
import { AuditLine, FindingsCell, GithubLine, highFindings, openWork, PacksCell, ReadinessLine, type Repo, RepoFacts, RepoHead, TestEnvLine, TipLine, workOf } from "./RepoDetail";
import { shown, SORT_OPTIONS } from "./sort";

type Data = Json<"/audit/repos/summary.json">;
type Level = NonNullable<NonNullable<Data["readiness"]>["comparison"]>["by_level"][number];
const FILTERS = { sort: "name", q: "" };
const sum = (repos: readonly Repo[], of: (r: Repo) => number | null | undefined) => repos.reduce((a, r) => a + (of(r) ?? 0), 0);

/** The whole fleet in four numbers: what is open, what is urgent, what the scans report, what is stuck. */
function Fleet({ repos }: { repos: readonly Repo[] }) {
  const unread = repos.filter((r) => !r.github?.prs).length;
  const unscanned = repos.filter((r) => !r.findings).length;
  const fresh = sum(repos, (r) => r.findings?.new);
  // nothing read for any repo is unknown, not zero: a sum of nothing would print a confident 0
  const noScan = repos.length > 0 && unscanned === repos.length;
  const noRead = repos.length > 0 && unread === repos.length;
  return (
    <Grid label="Fleet totals">
      <Kpi label="Open packs" term="pack" value={<AppLink href={openPacksUrl({})}>{int(sum(repos, (r) => r.packs.open))}</AppLink>}
        note={<>{int(sum(repos, (r) => workOf(r).in_flight))} in flight · {int(sum(repos, (r) => r.packs.unverified))} unverified</>} />
      <Kpi label="High+ open packs" term="high_plus"
        value={<AppLink href={openPacksUrl({ severity: "CRITICAL,HIGH" })}>{int(sum(repos, (r) => r.packs.open_high))}</AppLink>}
        note={`in ${plural(repos.filter((r) => r.packs.open_high).length, "repo")}`} />
      <Kpi label="Findings" term="finding" value={noScan ? "—" : <AppLink href="/ui/findings">{int(sum(repos, (r) => r.findings?.total))}</AppLink>}
        note={noScan ? "no scan on record" : <>{!!fresh && <><AppLink href={findingsUrl({ change: "new" })}>{int(fresh)} new</AppLink> · </>}{int(sum(repos, highFindings))} high+{!!unscanned && ` · ${plural(unscanned, "repo")} never scanned`}</>}
        info="Each repo's count from the newest run that scanned it, added up." />
      <Kpi label="Blocked pull requests" value={noRead ? "—" : <AppLink href={prsUrl({ state: "blocked" })}>{int(sum(repos, (r) => r.github?.prs?.blocked))}</AppLink>}
        note={noRead ? "not read from GitHub yet" : <>of {int(sum(repos, (r) => r.github?.prs?.open))} open{!!unread && ` · ${plural(unread, "repo")} not read`}</>}
        info="Open pull requests held up by conflicts, failing checks, a wait for review or another pull request. Why, and the order to clear them, is on the pull requests page." />
    </Grid>
  );
}

const LEVEL: Column<Level>[] = [
  { key: "level", label: "Level", term: "readiness" },
  { key: "name", label: "Name" },
  { key: "repos", label: "Repos", wide: true, value: (g) => g.repos.join(", ") },
  { key: "waived_rate", label: "Waived", num: true, term: "waived_share", render: (g) => pct(g.waived_rate, 1) },
  { key: "waived", label: "Waived packs", num: true },
  { key: "waived_n", label: "Of resolved", num: true },
  { key: "unverified_rate", label: "Unverified", num: true, term: "unverified_share", render: (g) => pct(g.unverified_rate, 1) },
  { key: "unverified", label: "Unverified packs", num: true },
  { key: "unverified_n", label: "Of judged", num: true },
  { key: "insufficient", label: "Too few to read", info: "The server's own mark: fewer judged packs than its smallest readable sample." },
];

/** Level beside how fixes ended (#164): whether readiness predicts waived or unverified outcomes. Two rates per
 *  level, each a dot with its sample size; the table is behind "View data". */
function ReadinessOutcomes({ rd }: { rd: Data["readiness"] }) {
  if (!rd?.comparison) return null;
  const { min_sample: min, by_level: levels } = rd.comparison;
  const name = (g: Level) => (g.level === "unknown" ? "unknown" : `${g.level} · ${g.name}`);
  const max = scaleFor(levels.flatMap((g) => [g.waived_rate, g.unverified_rate]));
  const few = levels.some((g) => g.insufficient);
  return (
    <FoldCard panel="readiness" className="readiness" title="Readiness against fix outcomes" term="readiness_outcomes"
      hint={<>Does a higher level mean fewer fixes that end waived or unverified? For reading only. As of {ago(rd.at)}.</>}>
      <div className="pair">
        <section>
          <h3>Waived<InfoTip term="waived_share" /></h3>
          <RateRows max={max} label="Share of resolved packs that were waived, per readiness level" token={series(6)}
            rows={levels.map((g) => ({ key: g.level, label: name(g), rate: g.waived_rate, n: g.waived_n, few: g.insufficient }))} />
        </section>
        <section>
          <h3>Unverified<InfoTip term="unverified_share" /></h3>
          <RateRows max={max} label="Share of judged packs left unverified, per readiness level" token={packStatus("unverified")}
            rows={levels.map((g) => ({ key: g.level, label: name(g), rate: g.unverified_rate, n: g.unverified_n, few: g.insufficient }))} />
        </section>
      </div>
      <div className="chart-foot">
        <div>{few && <>Grey: fewer than {int(min)} judged packs, too few to read. </>}Each rate is “of” its sample; the API gives no interval for these.</div>
        <ViewData id="readiness" title="Readiness against fix outcomes" columns={LEVEL} rows={levels} keyOf={(g) => g.level} note={`As of ${ago(rd.at)}`} />
      </div>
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

// The list as data: one plain column per number the rows draw.
const sev = (s: string): Column<Repo> => ({ key: s.toLowerCase(), label: `${s.charAt(0)}${s.slice(1).toLowerCase()} findings`, num: true, value: (r) => r.findings?.by_severity[s] ?? (r.findings ? 0 : null) });
const REPO: Column<Repo>[] = [
  { key: "name", label: "Repo" },
  { key: "open", label: "Open packs", num: true, term: "pack", value: (r) => r.packs.open },
  { key: "open_high", label: "High+ open packs", num: true, term: "high_plus", value: (r) => r.packs.open_high },
  { key: "in_flight", label: "In flight", num: true, term: "in_flight", value: (r) => workOf(r).in_flight },
  { key: "unverified", label: "Unverified", num: true, term: "unverified", value: (r) => r.packs.unverified },
  { key: "resolved", label: "Resolved", num: true, term: "resolved", value: (r) => r.packs.resolved },
  { key: "findings", label: "Findings", num: true, term: "finding", value: (r) => r.findings?.total },
  { key: "new", label: "New findings", num: true, value: (r) => r.findings?.new },
  ...SEVERITIES.map(sev),
  { key: "prs", label: "Open PRs", num: true, value: (r) => r.github?.prs?.open },
  { key: "prs_blocked", label: "Blocked PRs", num: true, value: (r) => r.github?.prs?.blocked },
  { key: "issues", label: "Open issues", num: true, value: (r) => r.github?.issues?.open },
  { key: "last_audit", label: "Last audit", value: (r) => r.last_audit?.status },
  { key: "last_audit_at", label: "Audited at", value: (r) => r.last_audit?.at },
  { key: "tip", label: "Dev tip", term: "dev_tip", value: (r) => r.tip?.sha.slice(0, 8) },
  { key: "mirror_behind", label: "Mirror behind", term: "mirror_behind", value: (r) => r.tip?.mirror_behind },
  { key: "test_ready", label: "Projects ready to test", num: true, term: "test_env", value: (r) => r.test_env?.ready },
  { key: "projects", label: "Projects", num: true, value: (r) => r.test_env?.projects },
  { key: "level", label: "Readiness level", num: true, term: "readiness", value: (r) => r.readiness?.level },
  { key: "level_name", label: "Readiness", value: (r) => r.readiness?.name },
];

/** The list on screen: a cell per subject, each sorted by the number it leads with. `packs` and `findings` are the
 *  bars' scales. */
const listColumns = (panel: ListPanel, packs: number, findings: number): Column<Repo>[] => [
  { key: "name", label: "Repo", className: "name", render: (r) => <RowLink panel={panel} id={r.name}>{r.name}</RowLink> },
  { key: "packs", label: "Open packs", className: "bar", first: "desc", value: openWork, render: (r) => <PacksCell r={r} max={packs} />,
    info: <>{define("pack")} The bar is the open work: to do, in flight ({define("in_flight").toLowerCase().replace(/\.$/, "")}) and unverified. High+ is critical or high.</> },
  { key: "findings", label: "Findings", className: "bar", first: "desc", value: (r) => r.findings?.total, render: (r) => <FindingsCell r={r} max={findings} />,
    info: <>{define("finding")} The count is from the newest run that scanned the repo; the bar splits it by severity.</> },
  { key: "prs", label: "Pull requests", first: "desc", value: (r) => r.github?.prs?.open, render: (r) => <GithubLine r={r} kind="prs" short />,
    info: "Open pull requests on GitHub, and how many are blocked: by conflicts, failing checks, a wait for review or another pull request. A dash is a repo the hourly GitHub read has not covered: unknown, not zero." },
  { key: "issues", label: "Issues", first: "desc", value: (r) => r.github?.issues?.open, render: (r) => <GithubLine r={r} kind="issues" short />,
    info: "Open issues on GitHub, and how many are blocked: waiting on another open item." },
  { key: "last_audit", label: "Last audit", value: (r) => r.last_audit?.status, sort: (r) => r.last_audit?.at, render: (r) => <AuditLine r={r} />,
    info: "How the newest audit run that scanned this repo ended, and when." },
  { key: "tip", label: "Dev tip", value: (r) => r.tip?.sha.slice(0, 8), sort: (r) => r.tip?.committed_at ?? r.tip?.checked_at, render: (r) => <TipLine r={r} />,
    info: <>{define("dev_tip")} “Mirror behind”: {define("mirror_behind").replace(/^The/, "the")}</> },
  { key: "test_env", label: "Test env", value: (r) => (r.test_env && !r.test_env.error ? `${r.test_env.ready} of ${r.test_env.projects}` : null),
    sort: (r) => (r.test_env && !r.test_env.error && r.test_env.projects ? r.test_env.ready / r.test_env.projects : null), render: (r) => <TestEnvLine r={r} short />,
    info: <>{define("test_env")} The meter is the projects ready, of the repo&apos;s projects.</> },
  { key: "readiness", label: "Readiness", term: "readiness", value: (r) => r.readiness?.name, sort: (r) => r.readiness?.level ?? r.readiness?.at_least, render: (r) => <ReadinessLine r={r} short /> },
];

export function ReposPage() {
  const { state: f, set } = useUrlState(FILTERS);
  const { data, error } = useApi("/audit/repos/summary.json");
  const rows = data && shown(data.repos, f.q, f.sort);
  const panel = useListPanel("repos", rows?.map((r) => r.name), repoUrl);
  // one scale for every row, whatever the filter leaves: a repo's bar keeps its length
  const mostPacks = Math.max(0, ...(data?.repos ?? []).map(openWork));
  const mostFindings = Math.max(0, ...(data?.repos ?? []).map((r) => r.findings?.total ?? 0));
  return (
    <div className="repos">
      <PageHead title="Repos" sub={data && <Sub d={data} />} />
      {!!data?.errors.length && <p className="err" role="alert">Some data is missing: {data.errors.join("; ")}</p>}
      {data && <Fleet repos={data.repos} />}
      <section className="card">
        <div className="toolbar" role="group" aria-label="Filters">
          <SearchBox value={f.q} label="Filter repos" placeholder="Filter repos…" onChange={(q) => set({ q })} />
          <label>Sort{" "}
            <select value={f.sort} onChange={(e) => set({ sort: e.target.value })}>
              {SORT_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
          </label>
          {rows && <ViewData id="repos" title="Repos" columns={REPO} rows={rows} keyOf={(r) => r.name} note="The repos listed, with every number the rows draw" />}
        </div>
        {data && <StaleNote error={error} />}
        {!rows ? <Waiting error={error} /> : !rows.length ? <Empty>No repos match.</Empty> : (
          <>
            <p className="keys">
              <Key parts={WORK_PARTS} label="Open packs bar" />
              <Key parts={HIGH_PARTS} label="Findings bar" />
              <span className="muted">Bars share one scale down each column.</span>
            </p>
            <DataTable tableClass="rows" label="Repos" filter={false} columns={listColumns(panel, mostPacks, mostFindings)} rows={rows} keyOf={(r) => r.name} row={(r) => rowProps(panel, r.name)} order={panel.order} />
          </>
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
