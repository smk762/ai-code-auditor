import { money } from "@/lib/format";
import { neutral, series, type Token } from "@/lib/palette";

/** What is left of a budget or a balance: below zero it reads "$1.07 over", with the same rounding as any amount. */
export function left(x: number | null | undefined, word = "over"): string {
  return x != null && x < 0 ? `${money(-x)} ${word}` : money(x);
}

/** A whole-number share of a total, "0%" of nothing. */
export const share = (part: number, total: number) => `${total ? ((part / total) * 100).toFixed(0) : 0}%`;

/** A whole percent of a cap. Below the cap it stops at 99, so 100% always means the cap is reached; a cap of $0 always is. */
export const atCap = (cap: number | null, cost: number) => cap != null && (cap > 0 ? cost >= cap : cost > 0);

export function ofCap(spent: number, cap: number): string {
  if (spent >= cap) return `${cap > 0 ? Math.round((spent / cap) * 100) : 100}%`;
  return `${Math.min(Math.round((spent / cap) * 100), 99)}%`;
}

/** A share of a plan window, given as 0 to 100: "54.8%". Rounding never makes a little use none, or nearly all of it all. */
export function winPct(x: number): string {
  if (x > 0 && x < 0.1) return "<0.1%";
  if (x > 99.9 && x < 100) return ">99.9%";
  return `${Number(x.toFixed(1))}%`;
}

/** "Fri 20 Nov" for "2026-11-20": a calendar day, so never moved by the reader's time zone. Another year's day names
 *  its year: credit can last for years. */
export function day(iso: string, weekday = false, now = new Date()): string {
  const d = new Date(`${iso.slice(0, 10)}T00:00`);
  return d.toLocaleDateString(undefined, {
    ...(weekday ? { weekday: "short" } : {}), day: "numeric", month: "short", ...(d.getFullYear() === now.getFullYear() ? {} : { year: "numeric" }),
  });
}

/** An hour of a day as a span: "01:00–01:59". */
export function hourSpan(h: number): string {
  const hh = String(h).padStart(2, "0");
  return `${hh}:00–${hh}:59`;
}

/** The time the server built an answer. It writes its own local time with no offset, so the page says whose it is. */
export const builtAt = (iso: string) => `${iso.slice(11, 16)} server time`;

// A lane's or a model's colour is its own, never its rank, so a filter doesn't repaint what stays.
const LANES: Record<string, { slot: number; label?: string }> = {
  audit: { slot: 1, label: "Merge audits (Haiku)" },
  audit_batch: { slot: 2, label: "Nightly batch review" },
  conductor: { slot: 3, label: "Conductor" },
  eval: { slot: 4, label: "Evals / manual" },
  pack_loop: { slot: 5, label: "Pack loop" },
  wiki: { slot: 6, label: "Wiki" },
  classes: { slot: 7, label: "Pack classification" },
  hunter_loop: { slot: 8, label: "Tool-loop hunters" },
};
export const laneLabel = (lane: string) => LANES[lane]?.label ?? lane.replace(/_/g, " ");
/** The colour token of a lane; a lane with none of its own is grey, and charts fold those into one series. */
export const laneToken = (lane: string): Token => (LANES[lane] ? series(LANES[lane].slot - 1) : neutral());
export const NAMED_LANES = Object.keys(LANES);

const MODELS: [prefix: string, slot: number][] = [
  ["claude-opus-5", 1], ["grok-", 2], ["claude-haiku-", 3], ["claude-opus-4", 4], ["gemini-", 5], ["claude-sonnet-", 7], ["gpt-", 8],
];
export const modelLabel = (model: string) => (model === "manual" ? "manual entries" : model.replace(/^claude-/, ""));
export const modelToken = (model: string): Token => {
  const hit = MODELS.find(([prefix]) => (model.split("/").at(-1) ?? "").startsWith(prefix));
  return hit ? series(hit[1] - 1) : neutral();
};

/** "Show" for `?range=`, and what the API calls it; an unknown value reads as the budget month. */
export const RANGES = { "7d": "7 days", "14d": "14 days", "30d": "30 days", month: "Budget month" } as const;
export type Range = keyof typeof RANGES;
export const asRange = (v: string): Range => (Object.hasOwn(RANGES, v) ? v as Range : "month");
