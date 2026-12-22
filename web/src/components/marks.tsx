// Small marks that sit in a line, a cell or a card where a full chart would be too much: a dot of a series' colour,
// ranked bars with their names and amounts in words, a trend line, a meter. Colours are tokens from lib/palette.ts.
import type { ReactNode } from "react";
import { int } from "@/lib/format";
import { css, type Status, status, type Token } from "@/lib/palette";

/** A dot of a series' colour, before its name: the colour says which, the name says what. */
export const Dot = ({ token }: { token: Token }) => <span className="dot" style={{ background: css(token) }} aria-hidden="true" />;

export type BarRow = { key: string; label: ReactNode; amount: ReactNode; value: number; token: Token };

/** Ranked bars on one scale, each with its name and its amount in words, so it needs no table beside it. For up to a
 *  dozen rows inside a card; a chart with an axis is `rankedBars` (lib/charts.ts). */
export function Bars({ rows }: { rows: readonly BarRow[] }) {
  const max = Math.max(0, ...rows.map((r) => r.value));
  return (
    <div className="bars">
      {rows.map((r) => (
        <div key={r.key}>
          <div className="top"><span className="name"><Dot token={r.token} />{r.label}</span><span className="amount">{r.amount}</span></div>
          <div className="track"><div className="fill" style={{ width: `${max ? (Math.max(0, r.value) / max) * 100 : 0}%`, background: css(r.token) }} /></div>
        </div>
      ))}
    </div>
  );
}

/** A trend in a table cell: the shape of the last few values, the newest marked. Nothing for fewer than two. It
 *  spans at least a fifth of the highest value (whatever its size: a share between 0 and 1 draws like a count), so a small wobble doesn't fill the whole height. `label` says it in
 *  words; left out, it reads the values. */
export function Sparkline({ values, label }: { values: readonly number[]; label?: string }) {
  if (values.length < 2) return null;
  const w = 80, h = 20, max = Math.max(...values), min = Math.min(...values), span = Math.max(max - min, Math.abs(max) * 0.2) || 1; // a flat line of zeros still needs a height to sit in
  const xy = values.map((v, i) => [i * w / (values.length - 1), h - 3 - (v - min) / span * (h - 6)] as const);
  const last = xy[xy.length - 1];
  return (
    <svg className="spark" width={w} height={h} viewBox={`-2 0 ${w + 4} ${h}`} role="img" aria-label={label ?? `Trend: ${values.map(int).join(", ")}`}>
      <polyline points={xy.map((p) => p.join(",")).join(" ")} fill="none" stroke="var(--text-secondary)" strokeWidth="1.5" strokeLinejoin="round" />
      {last && <circle cx={last[0]} cy={last[1]} r="2.5" fill="var(--text-primary)" />}
    </svg>
  );
}

/** How far along: `value` of `of`, as a filled track, or with `steps` as one block per step (a level, n of m checks)
 *  for a small whole `of` and a whole `value`. A fraction in either falls back to the track, so a half step is half
 *  the bar rather than one block too many, and a fractional total is not drawn short of its end. `label` says it in
 *  words ("3 of 5 checks pass") for a screen reader: print the same words beside it, since a bar alone gives no
 *  number. `tone` colours it by state; left out it is the plain blue. */
export function Meter({ value, of, label, steps = false, tone }: { value: number; of: number; label: string; steps?: boolean; tone?: Status }) {
  const fill = tone ? css(status(tone)) : undefined;
  const whole = Math.max(0, Math.floor(of));
  // Steps count whole units only. A fractional value would light the next block (`i < 2.5`), and a fractional `of`
  // would draw `floor(of)` blocks while the fill is still measured against the full total.
  if (steps && Number.isInteger(of) && Number.isInteger(value) && whole > 0 && whole <= 12) {
    return (
      <span className="meter steps" role="img" aria-label={label}>
        {Array.from({ length: whole }, (_, i) => <i key={i} data-on={i < value ? "" : undefined} style={i < value ? { background: fill } : undefined} />)}
      </span>
    );
  }
  const share = of > 0 ? Math.max(0, Math.min(1, value / of)) : 0;
  return <span className="meter" role="img" aria-label={label}><i style={{ width: `${share * 100}%`, background: fill }} /></span>;
}

const at = (x: number, min: number, max: number) => `${Math.max(0, Math.min(1, max > min ? (x - min) / (max - min) : 0)) * 100}%`;

/** A value as a dot, with its interval as a thin bar behind it, on a scale from `min` to `max`. `label` says the
 *  whole thing in words (it is also the hover text). An upper bound of null, or past `max`, runs off the scale's end. `zero` draws a
 *  line at 0, for a difference. With neither a value nor an interval it draws nothing: say why beside it. */
export function IntervalMark({ value, lower, upper, min = 0, max, label, colour, zero = false }: {
  value: number | null | undefined; lower?: number | null; upper?: number | null; min?: number; max: number; label: string; colour?: Token; zero?: boolean;
}) {
  const ranged = lower != null;
  if (value == null && !ranged) return null;
  const open = ranged && (upper == null || upper > max); // it runs past the scale: fade out, don't stop at the edge
  return (
    <span className={`mk-ivl${open ? " open" : ""}`} role="img" aria-label={label} title={label}>
      {zero && <i className="zero" style={{ left: at(0, min, max) }} />}
      {ranged && <i className="range" style={{ left: at(lower, min, max), right: `calc(100% - ${at(upper ?? max, min, max)})` }} />}
      {value != null && <i className="point" style={{ left: at(value, min, max), background: colour && css(colour) }} />}
    </span>
  );
}

/** The scale over a column of interval marks: each tick's words at its place. */
export function Axis({ ticks, min = 0, max, format }: { ticks: readonly number[]; min?: number; max: number; format: (n: number) => string }) {
  return <span className="mk-axis" aria-hidden="true">{ticks.map((t) => <span key={t} style={{ left: at(t, min, max) }}>{format(t)}</span>)}</span>;
}

/** A round number at or above `x`, for a scale's end: 1.4 → 1.5, 13.05 → 15, 0.37 → 0.4. */
export function ceilNice(x: number): number {
  if (!(x > 0)) return 1;
  const unit = 10 ** Math.floor(Math.log10(x));
  return [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].map((m) => m * unit).find((m) => m >= x - 1e-12) ?? 10 * unit;
}

/** A meter with no value: hatched, never an empty or a zero bar. `label` says what wasn't read. */
export const Unread = ({ label }: { label: string }) => <span className="meter mk-unread" role="img" aria-label={label} />;

/** A named meter across its card: the name, the amount in words, the bar under both, and a line of detail. With
 *  `value` null nothing was read: the bar is hatched and `said` says so in words. */
export function MeterRow({ name, value, of, said, label, tone, more }: {
  name: ReactNode; value: number | null | undefined; of: number | null | undefined; said: ReactNode; label: string; tone?: Status; more?: ReactNode;
}) {
  return (
    <div className="mk-meter-row">
      <span>{name}</span><span className="said">{said}</span>
      {value == null || of == null ? <Unread label={label} /> : <Meter value={value} of={of} tone={tone} label={label} />}
      {more != null && <span className="more">{more}</span>}
    </div>
  );
}
