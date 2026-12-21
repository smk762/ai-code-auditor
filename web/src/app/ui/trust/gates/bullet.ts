// Where a gate's marks sit on its own scale. A gate is a share or a count and each has its own threshold, so every
// row has a scale of its own, from zero to a round number a little past the largest thing drawn on it. This places
// marks only: whether a gate passes is the server's `status`, never worked out here.

const SHARES = [0.02, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 0.75, 1];

/** The first of 1, 2, 5, 10, 20, 50… that is at least `x`. */
function round(x: number): number {
  const pow = 10 ** Math.floor(Math.log10(x));
  return [1, 2, 5, 10].map((m) => m * pow).find((m) => m >= x) ?? 10 * pow;
}

type Marks = { value?: number | null; threshold: number; interval?: readonly number[] | null };

/** The end of a gate's scale: at most 100% for a share (a threshold of at most 1, as `gateNumber` reads it). */
export function scaleTop(g: Marks): number {
  const far = Math.max(g.threshold, g.value ?? 0, g.interval?.[1] ?? 0);
  if (g.threshold > 1) return round(Math.max(1, far * 1.2));
  return SHARES.find((s) => s >= far * 1.2) ?? 1;
}

/** How far along the scale `x` is, as a percentage of its width, kept inside it. */
export const along = (x: number, top: number) => (top > 0 ? Math.max(0, Math.min(1, x / top)) * 100 : 0);
