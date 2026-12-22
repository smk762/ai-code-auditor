// Marks the repo pages draw that the shared kit doesn't have yet: a split bar on a scale rows share, and a rate
// as a dot on a track with its sample size, greyed when the server says the sample is too small to read.
import type { Part } from "@/components/StackBar";
import { int, pct } from "@/lib/format";
import { css, neutral, packStatus, series, severity, type Token } from "@/lib/palette";

/** A repo's open work in three parts. Each keeps its colour on every chart of these pages. */
export const WORK_PARTS: Part[] = [
  { key: "todo", label: "To do", color: packStatus("todo") },
  { key: "in_flight", label: "In flight", color: packStatus("in_flight") },
  { key: "unverified", label: "Unverified", color: packStatus("unverified") },
];
/** Every pack status, the open ones first, in the palette's colours for them. */
export const STATUS_PARTS: Part[] = [
  ...WORK_PARTS, { key: "resolved", label: "Resolved", color: packStatus("resolved") },
  { key: "wontfix", label: "Won't fix", color: packStatus("wontfix") }, { key: "obsolete", label: "Obsolete", color: packStatus("obsolete") },
];
/** Findings in a row that also draws open work: the high and critical ones against the rest. The severity scale's
 *  own colours repeat the blue and amber of the work bar beside it, so in such a row severity is two parts, one hue. */
export const HIGH_PARTS: Part[] = [
  { key: "high_plus", label: "High+", color: severity("CRITICAL") },
  { key: "lower", label: "Medium and lower", color: neutral() },
];
export const highParts = (by: Record<string, number | undefined>) => {
  const sum = (keys: readonly string[]) => keys.reduce((a, k) => a + (by[k] ?? 0), 0);
  const high = sum(["CRITICAL", "HIGH"]);
  return { high_plus: high, lower: sum(Object.keys(by)) - high };
};

/** One bar split by count, as long as its total is of `max`: the same `max` down a column puts every row on one
 *  scale. The parts and their counts are its name for a screen reader, with `more` after them (a finer split than
 *  the bar draws); print the total beside it. */
export function ScaledBar({ parts, counts, max, more }: { parts: readonly Part[]; counts: Record<string, number | undefined>; max: number; more?: string }) {
  const total = parts.reduce((a, p) => a + (counts[p.key] ?? 0), 0);
  if (!total || !(max > 0)) return null;
  return (
    <div className="repo-scaled" role="img" aria-label={`${parts.map((p) => `${p.label} ${counts[p.key] ?? 0}`).join(", ")}${more ? `: ${more}` : ""}`}>
      <div style={{ width: `${Math.min(1, total / max) * 100}%` }}>
        {parts.filter((p) => counts[p.key]).map((p) => (
          <i key={p.key} title={`${p.label}: ${int(counts[p.key])}`} style={{ flexGrow: counts[p.key], background: css(p.color as Token) }} />
        ))}
      </div>
    </div>
  );
}

/** What a bar's colours mean, as one line of dots and words. */
export const Key = ({ parts, label }: { parts: readonly Part[]; label: string }) => (
  <span className="repo-key" role="group" aria-label={label}>
    {parts.map((p) => <span key={p.key}><i style={{ background: css(p.color as Token) }} />{p.label}</span>)}
  </span>
);

export type Rate = { key: string; label: string; rate: number | null; n: number; few: boolean };

/** The end of the scale a set of rates is drawn on: the first of a quarter, a half and the whole that holds them. */
export const scaleFor = (rates: readonly (number | null)[]) => [0.25, 0.5, 1].find((m) => rates.every((r) => (r ?? 0) <= m)) ?? 1;

/** A rate per row as a dot on a track from zero to `max`, with the rate and its sample size in words. The API gives
 *  no interval for these, so the sample size stands beside every rate; a row the server marks as too small a sample
 *  (`few`) is grey and says so. A row with no rate draws no dot. */
export function RateRows({ rows, max, label, token = series(0) }: { rows: readonly Rate[]; max: number; label: string; token?: Token }) {
  return (
    <div className="repo-rates" role="img" aria-label={`${label}: ${rows.map((r) => `${r.label} ${pct(r.rate, 1)} of ${int(r.n)}${r.few ? " (too few to read)" : ""}`).join("; ")}`}>
      {rows.map((r) => {
        const title = `${r.label}: ${pct(r.rate, 1)} of ${int(r.n)}${r.few ? ", too few to read" : ""}`;
        return (
          <div key={r.key} data-few={r.few ? "" : undefined}>
            <span className="what" title={title}>{r.label}</span>
            <span className="line" title={title}>{r.rate != null && <i style={{ left: `${Math.min(1, r.rate / max) * 100}%`, background: r.few ? css(neutral()) : css(token) }} />}</span>
            <span className="said"><b>{pct(r.rate, 1)}</b> of {int(r.n)}{r.few && <small> · too few</small>}</span>
          </div>
        );
      })}
      <div className="scale" aria-hidden="true"><span /><span className="ends"><span>0%</span><span>{pct(max)}</span></span><span /></div>
    </div>
  );
}
