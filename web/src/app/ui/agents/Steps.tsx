// Stepped bars: the stages of one pipeline, one bar a step, all on a scale the caller shares across panels so two
// panels compare by eye (small multiples). Each bar has its name and its number in words, so it needs no axis.
import type { ReactNode } from "react";
import { int } from "@/lib/format";
import { css, type Token } from "@/lib/palette";

export type Step = { key: string; label: string; value: number | null };

/** `max` is the scale's end, the same for every panel drawn together. A step with no value (unknown) draws no bar
 *  and reads "—": an unknown is never a 0. `label` says the whole picture in words. */
export function Steps({ steps, max, token, label, children }: { steps: readonly Step[]; max: number; token: Token; label: string; children?: ReactNode }) {
  return (
    <div className="steps">
      <div className="steps-bars" role="img" aria-label={label}>
        {steps.map((s) => (
          <div key={s.key} className="step" title={`${s.label}: ${s.value == null ? "not known" : int(s.value)}`}>
            <span className="name">{s.label}</span>
            <span className="bar">{s.value != null && s.value > 0 && <i style={{ width: `${max > 0 ? Math.min(1, s.value / max) * 100 : 0}%`, background: css(token) }} />}</span>
            <span className="n">{s.value == null ? "—" : int(s.value)}</span>
          </div>
        ))}
      </div>
      {children}
    </div>
  );
}
