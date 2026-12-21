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
 *  spans at least a fifth of the highest value, so a small wobble doesn't fill the whole height. `label` says it in
 *  words; left out, it reads the values. */
export function Sparkline({ values, label }: { values: readonly number[]; label?: string }) {
  if (values.length < 2) return null;
  const w = 80, h = 20, max = Math.max(...values), min = Math.min(...values), span = Math.max(max - min, max * 0.2, 1);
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
