"use client";
import { Sparkline } from "@/components/marks";
import { SEVERITY_PARTS, StackBar } from "@/components/StackBar";
import { Delta, Empty, InfoTip } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import type { Json } from "@/lib/api";
import { int, plural, SEVERITIES } from "@/lib/format";
import { css, severity as severityToken } from "@/lib/palette";
import type { Column } from "@/lib/table";

export type List = Json<"/audit/findings/list.json">;
const sum = (o: Record<string, number> | undefined) => Object.values(o ?? {}).reduce((a, b) => a + b, 0);

/** The run's total against the previous run's, over every repo either run held: a repo whose findings all dropped out
 *  still counts. Repos the previous run didn't scan are left out. */
export function headlineChange(matrix: Record<string, Record<string, number>>, prev: Record<string, Record<string, number>> | null | undefined, first: ReadonlySet<string>): number | null {
  if (!prev) return null;
  const repos = new Set([...Object.keys(matrix), ...Object.keys(prev)]);
  let change = 0;
  for (const r of repos) if (!first.has(r)) change += sum(matrix[r]) - sum(prev[r]);
  return change;
}

/** One repo's line of the run: its counts, what changed since the previous run, and its packs agents resolved. */
type Row = { repo: string; counts: Record<string, number>; total: number; change: number | null; first: boolean; resolved: number; trend: readonly number[] };

const COLUMNS: Column<Row>[] = [
  { key: "repo", label: "Repo" },
  ...SEVERITIES.map((s): Column<Row> => ({ key: s, label: s.toLowerCase(), num: true, value: (r) => r.counts[s] ?? 0 })),
  { key: "total", label: "Total", num: true },
  { key: "change", label: "Change", num: true, info: "The total against the previous run's, in raw counts, so a reworded finding nets out. Empty for a repo the previous run didn't scan.",
    render: (r) => (r.change == null ? "—" : <Delta n={r.change} />) },
  { key: "first", label: "First scan", term: "first_scan" },
  { key: "resolved", label: "Resolved packs", num: true, info: "Findings here whose pack an agent has resolved. They drop out when the next scan no longer finds them." },
];

/** Severity by repo over the whole run: the run's own split as one bar, then a bar per repo on one shared scale, the
 *  repos with the worst findings first. A repo's name or a segment of its bar filters the list; the numbers are
 *  behind "View data". */
export function SeverityByRepo({ data, repo, severity, pick }: { data: List; repo: string; severity: string; pick: (repo: string, severity: string) => void }) {
  const { matrix, matrix_prev: prev } = data;
  const first = new Set(data.delta?.first_scan_repos ?? []);
  const rows: Row[] = Object.keys(matrix).map((r) => {
    const total = sum(matrix[r]);
    return {
      repo: r, counts: matrix[r] ?? {}, total, first: first.has(r), trend: data.trend[r] ?? [],
      // A repo the previous run didn't scan has nothing to compare with.
      change: prev && !first.has(r) ? total - sum(prev[r]) : null,
      resolved: data.pack_matrix?.[r]?.by_status.resolved ?? 0,
    };
  }).sort((a, b) => {
    for (const s of SEVERITIES) { const d = (b.counts[s] ?? 0) - (a.counts[s] ?? 0); if (d) return d; }
    return a.repo.localeCompare(b.repo);
  });
  if (!rows.length) return <Empty>No findings stored for this run.</Empty>;
  const all = Object.fromEntries(SEVERITIES.map((s) => [s, rows.reduce((a, r) => a + (r.counts[s] ?? 0), 0)]));
  const change = headlineChange(matrix, prev, first);
  const resolved = rows.reduce((a, r) => a + r.resolved, 0);
  const max = Math.max(1, ...rows.map((r) => r.total));
  const runs = data.trend_all.length;
  const picked = (r: string, s: string) => repo === r && severity === s;

  return (
    <div className="sevrepo">
      <div className="headline">
        <span className="big">{int(data.total)}</span>
        <span>
          findings in this run
          {change != null && <> · <Delta n={change} /> <span className="muted">since the previous run{!!first.size && `, without ${plural(first.size, "repo")} scanned for the first time`}</span></>}
          {!!resolved && <span className="muted"> · {int(resolved)} with a resolved pack<InfoTip label="About resolved packs">An agent has resolved the pack of these findings. They stay in the count until the next scan no longer reports them.</InfoTip></span>}
        </span>
        {runs > 1 && (
          <span className="trend">
            <Sparkline values={data.trend_all} label={`Findings after each of the last ${runs} runs, oldest first: ${data.trend_all.map(int).join(", ")}`} />
            <span className="muted">last {runs} runs</span>
            <InfoTip label="About the trend line">The total after each of the last {runs} runs, the oldest on the left; the dot is this run. A repo&apos;s line counts that repo alone.</InfoTip>
          </span>
        )}
      </div>
      <StackBar parts={SEVERITY_PARTS} counts={all} legend />

      <ul className="by-repo" aria-label="Severity by repo">
        {rows.map((r) => (
          <li key={r.repo} data-on={repo === r.repo || undefined} data-dim={(repo && repo !== r.repo) || undefined}>
            <button type="button" className="name" aria-pressed={repo === r.repo && !severity} title={r.repo}
              onClick={() => (repo === r.repo && !severity ? pick("", "") : pick(r.repo, ""))}>{r.repo}</button>
            <div className="bar">
              <div className="segs" style={{ width: `${(r.total / max) * 100}%` }}>
                {SEVERITIES.filter((s) => r.counts[s]).map((s) => (
                  <button key={s} type="button" aria-pressed={picked(r.repo, s)} aria-label={`${r.repo}, ${s.toLowerCase()}: ${int(r.counts[s])}`}
                    title={`${s.toLowerCase()}: ${int(r.counts[s])}`} style={{ flexGrow: r.counts[s], background: css(severityToken(s)) }}
                    onClick={() => (picked(r.repo, s) ? pick("", "") : pick(r.repo, s))} />
                ))}
              </div>
              <b className="total">{int(r.total)}</b>
            </div>
            <span className="change">
              {r.change != null ? <span title={`${int(Math.abs(r.change))} ${r.change > 0 ? "more" : "fewer"} than the previous run`}><Delta n={r.change} /></span>
                : r.first ? <span className="muted">first scan<InfoTip term="first_scan" /></span> : null}
            </span>
            <span className="spark-cell"><Sparkline values={r.trend} label={`${r.repo} after each of the last ${r.trend.length} runs, oldest first: ${r.trend.map(int).join(", ")}`} /></span>
          </li>
        ))}
      </ul>
      <div className="chart-foot">
        <div>One scale for every repo. Press a name or a part of a bar to filter the list below; press it again to clear.</div>
        <ViewData id="matrix" title="Severity by repo" columns={COLUMNS} rows={rows} keyOf={(r) => r.repo} note="Findings in this run, the repos with the worst first" />
      </div>
    </div>
  );
}
