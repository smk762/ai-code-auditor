// Which colour token a mark takes. Pages ask by the job the colour does (a series, a severity, a state, an amount,
// a direction) and never write a token's name. The tokens are in src/app/globals.css, light and dark.

/** A colour token's name: "--series-1". `css()` makes it a CSS value; `token()` reads its colour now, for a canvas. */
export type Token = `--${string}`;

export const css = (t: Token) => `var(${t})`;

/** A token's colour now ("--series-1" → "#2a78d6"), for a canvas, which can't read CSS variables. Where there is no
 *  page (a unit test) it answers the name. */
export const token = (name: string) =>
  (typeof document === "undefined" ? name : getComputedStyle(document.documentElement).getPropertyValue(name).trim());

const SERIES = 8;
const NEUTRAL: Token = "--neutral";

/** The colour of the i-th series (from 0), in a fixed order that keeps neighbours apart for colour-blind readers.
 *  Give a thing the same index on every chart of a page: the colour follows the thing, not its rank. There are
 *  eight; a ninth is grey, so fold the tail into one "Other" series instead. */
export const series = (i: number): Token => (Number.isInteger(i) && i >= 0 && i < SERIES ? `--series-${i + 1}` : NEUTRAL);

/** The grey for "other", "unknown" and "none". */
export const neutral = (): Token => NEUTRAL;

// A Map, not an object literal: a lookup there would also find "constructor" and "__proto__" on Object.prototype.
const SEVERITY: ReadonlyMap<string, Token> = new Map<string, Token>([
  ["critical", "--sev-critical"], ["high", "--sev-high"], ["medium", "--sev-medium"], ["low", "--sev-low"], ["info", "--sev-info"],
]);
/** The line round a part that stands for the absence of a thing ("no pack"): StackBar's `outline`, never a fill. */
export const outline = (): Token => "--text-muted";
/** A severity's colour, any case; one it doesn't know is the "info" grey. */
export const severity = (name: string | null | undefined): Token => SEVERITY.get(String(name ?? "").toLowerCase()) ?? "--sev-info";

/** Where a pack stands, in the order they are drawn in: the open ones, then the ways a pack closes. */
export const PACK_STATES = ["todo", "in_flight", "unverified", "resolved", "wontfix", "duplicate", "obsolete"] as const;
export type PackState = (typeof PACK_STATES)[number];
const PACK: Record<PackState, Token> = {
  todo: series(0), in_flight: series(4), unverified: series(3), resolved: series(2), wontfix: series(1), duplicate: series(6), obsolete: NEUTRAL,
};
const PACK_OF: Record<string, PackState> = { open: "todo", claimed: "in_flight", in_progress: "in_flight" };
/** The state a pack status belongs to: a state's own name, or a stored status (`open`, `claimed`, `in_progress`). */
export const packState = (status: string | null | undefined): PackState | undefined => {
  const s = String(status ?? "");
  return (PACK_STATES as readonly string[]).includes(s) ? (s as PackState) : Object.hasOwn(PACK_OF, s) ? PACK_OF[s] : undefined;
};
/** The API's counts per stored status, added up per state; a status the palette doesn't know is left out. */
export function byPackState(counts: Record<string, number | undefined>): Partial<Record<PackState, number>> {
  const out: Partial<Record<PackState, number>> = {};
  for (const [status, n] of Object.entries(counts)) { const s = packState(status); if (s) out[s] = (out[s] ?? 0) + (n ?? 0); }
  return out;
}
/** A pack state's colour, the same on every page: to do blue, in flight pink, unverified amber, resolved green,
 *  wontfix orange, duplicates purple, obsolete grey. Draw them in PACK_STATES' order, which keeps neighbours apart
 *  for colour-blind readers in both themes; amber and orange side by side are too close for anyone, so an order of
 *  your own keeps unverified and wontfix apart. One it doesn't know is grey. Always with its word: a key or a label. */
export const packStatus = (status: string | null | undefined): Token => PACK[packState(status) ?? "obsolete"];

export type Status = "ok" | "warn" | "critical";
/** A state's colour. Kept for states: never a series, and never the only sign (say the state in words too). */
export const status = (s: Status): Token => `--${s}`;

/** Which of `steps` equal bands a share above 0 falls in, 1 to `steps`. A band's top edge stays in it (1/7 is step 1),
 *  and a share too tiny for the edge's nudge still gets step 1, never 0. */
const step = (share: number, steps: number) => Math.max(1, Math.min(steps, Math.floor(Math.min(1, share) * steps - 1e-9) + 1));

const SEQ = 7;
/** How much, as one hue from faint to strong: `share` is 0 to 1 of the largest value. Zero or less has no colour
 *  (undefined): leave the mark its empty background. */
export function sequential(share: number): Token | undefined {
  if (!(share > 0)) return undefined;
  return `--seq-${step(share, SEQ)}`;
}
/** Every step of the sequential ramp, faint first, for a scale's key. */
export const SEQUENTIAL: readonly Token[] = Array.from({ length: SEQ }, (_, i): Token => `--seq-${i + 1}`);

/** Two directions around a middle (new against gone, over against under): blue for the negative side, orange for
 *  the positive, grey for none. Neither side means good or bad; say which is which in the legend. */
export const DIVERGING = { negative: "--div-2", zero: "--div-4", positive: "--div-6" } as const satisfies Record<string, Token>;

/** A signed amount on the diverging ramp: `share` is −1 to 1 of the largest size. Three steps each side; 0 is grey. */
export function diverging(share: number): Token {
  if (!share) return DIVERGING.zero;
  const n = step(Math.abs(share), 3);
  return `--div-${share < 0 ? 4 - n : 4 + n}`;
}
