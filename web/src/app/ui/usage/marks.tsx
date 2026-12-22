// Marks the spend pages share and the kit doesn't have yet: a dot with its interval (in a line of a list, where a
// chart per row would be too much), the axis over a column of them, and a meter for a value nobody has read.
import "./marks.css";
import type { ReactNode } from "react";
import { Meter } from "@/components/marks";
import { css, type Status, type Token } from "@/lib/palette";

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
    <span className={`ivl${open ? " open" : ""}`} role="img" aria-label={label} title={label}>
      {zero && <i className="zero" style={{ left: at(0, min, max) }} />}
      {ranged && <i className="range" style={{ left: at(lower, min, max), right: `calc(100% - ${at(upper ?? max, min, max)})` }} />}
      {value != null && <i className="point" style={{ left: at(value, min, max), background: colour && css(colour) }} />}
    </span>
  );
}

/** The scale over a column of interval marks: each tick's words at its place. */
export function Axis({ ticks, min = 0, max, format }: { ticks: readonly number[]; min?: number; max: number; format: (n: number) => string }) {
  return <span className="axis" aria-hidden="true">{ticks.map((t) => <span key={t} style={{ left: at(t, min, max) }}>{format(t)}</span>)}</span>;
}

/** A round number at or above `x`, for a scale's end: 1.4 → 1.5, 13.05 → 15, 0.37 → 0.4. */
export function ceilNice(x: number): number {
  if (!(x > 0)) return 1;
  const unit = 10 ** Math.floor(Math.log10(x));
  return [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].map((m) => m * unit).find((m) => m >= x - 1e-12) ?? 10 * unit;
}

/** A meter with no value: hatched, never an empty or a zero bar. `label` says what wasn't read. */
export const Unread = ({ label }: { label: string }) => <span className="meter unread" role="img" aria-label={label} />;

/** A named meter across its card: the name, the amount in words, the bar under both, and a line of detail. With
 *  `value` null nothing was read: the bar is hatched and `said` says so in words. */
export function MeterRow({ name, value, of, said, label, tone, more }: {
  name: ReactNode; value: number | null | undefined; of: number | null | undefined; said: ReactNode; label: string; tone?: Status; more?: ReactNode;
}) {
  return (
    <div className="meter-row">
      <span>{name}</span><span className="said">{said}</span>
      {value == null || of == null ? <Unread label={label} /> : <Meter value={value} of={of} tone={tone} label={label} />}
      {more != null && <span className="more">{more}</span>}
    </div>
  );
}

export const Swatch = ({ token }: { token: Token }) => <i className="swatch" style={{ background: css(token) }} aria-hidden="true" />;
