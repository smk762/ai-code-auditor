"use client";
import { useRouter } from "next/navigation";
import { useEffect } from "react";
import { AppLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Bars } from "@/components/marks";
import { Pager } from "@/components/Pager";
import { Card, Empty, Grid, PageHead, Pick, Severity, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import { type Json, useApi } from "@/lib/api";
import { ago, int, plural, SEVERITIES, words } from "@/lib/format";
import { useUrlState } from "@/lib/location";
import { series } from "@/lib/palette";
import { movedTo } from "./moved";
import { PackLink, RepoLink } from "./parts";

const FILTERS = { rule: "", repo: "", offset: "0" };
const LIMIT = 200;
const TOP = 12; // as many bars as read at a glance; the rest are in the table behind and in the Repo filter

type Count = { name: string; count: number };
const COUNTS = (what: string, name: (c: Count) => string): Column<Count>[] => [
  { key: "name", label: what, value: name },
  { key: "count", label: "Violations", num: true, term: "violation" },
];
const ranked = (counts: Record<string, number>): Count[] =>
  Object.entries(counts).map(([name, count]) => ({ name, count })).sort((a, b) => b.count - a.count || a.name.localeCompare(b.name));

type Violation = Json<"/audit/architecture/violations.json">["violations"][number];
const level = (severity: string | null | undefined) => {
  const at = (SEVERITIES as readonly string[]).indexOf(String(severity ?? "").toUpperCase());
  return at < 0 ? 0 : SEVERITIES.length - 1 - at;
};
/** The list's columns. A severity sorts by its level, critical highest; one the list doesn't know reads as info. */
const VIOLATION: Column<Violation>[] = [
  { key: "severity", label: "Severity", term: "severity", first: "desc", sort: (v) => level(v.severity), render: (v) => <Severity value={v.severity} /> },
  { key: "rule", label: "Rule", term: "architecture_rule", value: (v) => words(v.rule) },
  { key: "repo", label: "Repo", render: (v) => (v.repo ? <RepoLink name={v.repo} /> : <span className="muted">—</span>) },
  { key: "path", label: "Where", info: "The file and line, or the two repos, where the rule is broken.", className: "arch-path", render: (v) => <span className="mono">{v.path}</span> },
  { key: "evidence", label: "Evidence", info: "What the run saw there, in its own words.", className: "arch-ev", render: (v) => v.evidence },
  { key: "pack", label: "Pack", info: "The work filed for it, and how far that is. A dash means the run has not filed a pack yet.",
    value: (v) => v.pack?.status, render: (v) => (v.pack ? <PackLink pack={v.pack} /> : <span className="muted">—</span>) },
];

/** Counts as ranked bars. A name is a switch: pressing it filters the list below to it, pressing it again clears that. */
function Breakdown({ id, title, what, rows, value, name, onPick }: {
  id: string; title: string; what: string; rows: Count[]; value: string; name: (c: Count) => string; onPick: (v: string) => void;
}) {
  const shown = rows.slice(0, TOP);
  return (
    <div className="arch-bars">
      {!rows.length ? <Empty>None.</Empty> : (
        <Bars rows={shown.map((r) => ({
          key: r.name, value: r.count, token: series(0), amount: int(r.count),
          label: <button type="button" aria-pressed={value === r.name} title={value === r.name ? "Show every violation again" : `Show only ${name(r)}`}
            onClick={() => onPick(value === r.name ? "" : r.name)}>{name(r)}</button>,
        }))} />
      )}
      <div className="chart-foot">
        <div>{rows.length > shown.length && `The ${int(TOP)} with the most; ${int(rows.length - shown.length)} more behind “View data”.`}</div>
        <ViewData id={id} title={title} columns={COUNTS(what, name)} rows={rows} keyOf={(r) => r.name} note="The latest ecosystem run" />
      </div>
    </div>
  );
}

export function ViolationsPage() {
  const router = useRouter();
  useEffect(() => {
    const to = movedTo(window.location.hash, window.location.search);
    if (to) router.replace(to);
  }, [router]);

  const { state: f, set } = useUrlState(FILTERS);
  const offset = Math.max(0, Number(f.offset) || 0);
  const { data, error } = useApi("/audit/architecture/violations.json", { query: { rule: f.rule, repo: f.repo, limit: LIMIT, offset } });
  const all = data ? Object.values(data.by_rule).reduce((a, b) => a + b, 0) : 0;
  const filtered = !!(f.rule || f.repo);
  return (
    <div className="arch-list">
      <PageHead title="Architecture violations" sub={data?.source ? (
        <>
          {plural(all, "violation")} in the latest ecosystem run
          {data.source === "markdown" ? " (read from the markdown report; the next run also writes JSON)" : data.generated_at ? `, ${ago(data.generated_at)}` : ""}
          {" · "}<AppLink href="/ui/reports/architecture_violations.md">report</AppLink>
          {" · "}<AppLink href="/ui/topology">ecosystem map</AppLink>
        </>
      ) : undefined} />
      {data?.source && all > 0 && (
        <Grid>
          <Card span={6} title="By rule" term="architecture_rule" hint="Which rules are broken most. A name filters the list.">
            <Breakdown id="rules" title="Violations by rule" what="Rule" rows={ranked(data.by_rule)} value={f.rule} name={(c) => words(c.name)} onPick={(rule) => set({ rule, offset: "" })} />
          </Card>
          <Card span={6} title="By repo" hint="Which repos break them. One that names no single repo is not counted here.">
            <Breakdown id="repos" title="Violations by repo" what="Repo" rows={ranked(data.by_repo)} value={f.repo} name={(c) => c.name} onPick={(repo) => set({ repo, offset: "" })} />
          </Card>
        </Grid>
      )}
      <Card title={data?.source ? "Violations" : undefined} term="violation"
        hint={<>Each is filed as a pack; the run closes it once it no longer finds the violation. The rules are in <span className="mono">config/architecture_rules.yaml</span>.</>}>
        {data && <StaleNote error={error} />}
        {!data ? <Waiting error={error} /> : !data.source ? <Empty>No architecture report yet: it is written by the ecosystem run.</Empty> : (
          <>
            <div className="toolbar">
              <Pick label="Rule" value={f.rule} onChange={(rule) => set({ rule, offset: "" })} options={data.by_rule} />
              <Pick label="Repo" value={f.repo} onChange={(repo) => set({ repo, offset: "" })} options={data.by_repo} />
              {filtered && <button type="button" className="secondary" onClick={() => set({ rule: "", repo: "", offset: "" })}>Show all {int(all)}</button>}
            </div>
            {!data.violations.length ? <Empty>{data.total ? "Nothing on this page." : all ? "No violations match these filters." : "No architecture violations detected."}</Empty> : (
              <DataTable label="Violations" columns={VIOLATION} rows={data.violations} filter={false} />
            )}
            <Pager offset={offset} limit={LIMIT} total={data.total} go={(o) => { set({ offset: String(o) }); window.scrollTo(0, 0); }} />
          </>
        )}
      </Card>
    </div>
  );
}
