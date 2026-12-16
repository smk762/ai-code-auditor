"use client";
import { Delta, Empty, Severity } from "@/components/ui";
import type { Json } from "@/lib/api";
import { int, plural, SEVERITIES } from "@/lib/format";

export type List = Json<"/audit/findings/list.json">;
const sum = (o: Record<string, number> | undefined) => Object.values(o ?? {}).reduce((a, b) => a + b, 0);

/** The change since the previous run, small, and nothing when there is none to show. */
const Change = ({ n }: { n: number | null }) =>
  n ? <span className="small" title={`${int(Math.abs(n))} ${n > 0 ? "more" : "fewer"} than the previous run`}><Delta n={n} /></span> : null;

function Sparkline({ values }: { values: number[] }) {
  if (values.length < 2) return null;
  // Spans at least 20% of the highest value, so a small wobble doesn't fill the whole height.
  const w = 80, h = 20, max = Math.max(...values), min = Math.min(...values), span = Math.max(max - min, max * 0.2, 1);
  const xy = values.map((v, i) => [i * w / (values.length - 1), h - 3 - (v - min) / span * (h - 6)] as const);
  const last = xy[xy.length - 1];
  return (
    <svg width={w} height={h} viewBox={`-2 0 ${w + 4} ${h}`} role="img" aria-label={`Trend: ${values.map(int).join(", ")}`}>
      <polyline points={xy.map((p) => p.join(",")).join(" ")} fill="none" stroke="var(--text-secondary)" strokeWidth="1.5" strokeLinejoin="round" />
      {last && <circle cx={last[0]} cy={last[1]} r="2.5" fill="var(--text-primary)" />}
    </svg>
  );
}

const Resolved = ({ n }: { n: number }) =>
  n ? <span className="small muted" title={`${int(n)} of these have a pack an agent resolved; they drop out when the next scan no longer finds them`}>{int(n)} resolved</span> : null;

/** Severity × repo over the whole run, the repos with the worst findings first. A number filters the list. */
export function Matrix({ data, repo, severity, pick }: { data: List; repo: string; severity: string; pick: (repo: string, severity: string) => void }) {
  const { matrix, matrix_prev: prev } = data;
  const repos = Object.keys(matrix).sort((a, b) => {
    for (const s of SEVERITIES) { const d = (matrix[b]?.[s] ?? 0) - (matrix[a]?.[s] ?? 0); if (d) return d; }
    return a.localeCompare(b);
  });
  if (!repos.length) return <Empty>No findings stored for this run.</Empty>;
  const first = new Set(data.delta?.first_scan_repos ?? []);
  // A repo the previous run didn't scan has nothing to compare with, and the totals' change leaves it out.
  const change = (r: string, s: string) => (prev && !first.has(r) ? (matrix[r]?.[s] ?? 0) - (prev[r]?.[s] ?? 0) : null);
  const total = (s: string) => repos.reduce((a, r) => a + (matrix[r]?.[s] ?? 0), 0);
  const totalChange = (s: string) => repos.reduce((a, r) => a + (change(r, s) ?? 0), 0);
  const resolved = (r: string) => data.pack_matrix?.[r]?.by_status.resolved ?? 0;
  const spark = data.trend_all.length > 1;
  const cell = (r: string, s: string, n: number, label: string) => {
    const on = repo === r && severity === s;
    return <button type="button" aria-pressed={on} aria-label={label} onClick={() => (on ? pick("", "") : pick(r, s))}>{int(n)}</button>;
  };
  return (
    <div className="table-wrap matrix" role="region" aria-label="Severity by repo" tabIndex={0}>
      <table>
        <thead><tr><th>Repo</th>{SEVERITIES.map((s) => <th key={s} className="num"><Severity value={s} /></th>)}<th className="num">Total</th>{spark && <th>Trend</th>}</tr></thead>
        <tbody>
          <tr>
            <th scope="row">All repos</th>
            {SEVERITIES.map((s) => <td key={s} className="num"><b>{int(total(s))}</b><Change n={prev && totalChange(s)} /></td>)}
            <td className="num"><b>{int(data.total)}</b><Change n={prev && SEVERITIES.reduce((a, s) => a + totalChange(s), 0)} />
              {!!first.size && <span className="small muted">{plural(first.size, "repo")} new</span>}<Resolved n={repos.reduce((a, r) => a + resolved(r), 0)} /></td>
            {spark && <td><Sparkline values={data.trend_all} /></td>}
          </tr>
          {repos.map((r) => (
            <tr key={r} data-on={repo === r || undefined}>
              <th scope="row">
                <button type="button" aria-pressed={repo === r && !severity} onClick={() => (repo === r && !severity ? pick("", "") : pick(r, ""))}>{r}</button>
              </th>
              {SEVERITIES.map((s) => {
                const n = matrix[r]?.[s] ?? 0;
                return <td key={s} className="num">{n ? cell(r, s, n, `${r}, ${s.toLowerCase()}: ${int(n)}`) : <span className="muted">·</span>}<Change n={change(r, s)} /></td>;
              })}
              <td className="num"><b>{int(sum(matrix[r]))}</b><Change n={prev && !first.has(r) ? sum(matrix[r]) - sum(prev[r]) : null} />
                {first.has(r) && <span className="small muted" title="The previous run didn't scan this repo, so there is nothing to compare">first scan</span>}<Resolved n={resolved(r)} /></td>
              {spark && <td><Sparkline values={data.trend[r] ?? []} /></td>}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
