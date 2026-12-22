import type { Json } from "@/lib/api";
import { int } from "@/lib/format";
import type { Term } from "@/lib/glossary";

type Repo = Exclude<Json<"/audit/pack-savings.json">, { history: unknown }>["repos"][number];

export const pct = (x: number | null | undefined) => (x == null ? "—" : `${Math.round(x * 100)}%`);
/** Tokens, short once they are many: 9,800 · 42k · 1.25M. */
export const tok = (n: number) => {
  // Pick the unit after rounding, so 999,500 is 1.00M and not 1000k.
  const k = Math.round(n / 1e3);
  return n >= 1e6 || k >= 1000 ? `${(n / 1e6).toFixed(2)}M` : n >= 1e4 ? `${k}k` : int(n);
};

export const SORTS = {
  repo: { label: "Repo", num: false },
  bundle_tokens: { label: "Bundle", num: true, term: "pack_bundle" },
  targeted_tokens: { label: "Targeted", num: true, term: "targeted_reading" },
  source_tokens: { label: "Source", num: true, term: "source_crawl" },
  orientation_tokens: { label: "Orientation", num: true, term: "orientation" },
  saving_vs_targeted: { label: "Saving vs targeted", num: true, info: "The share of the targeted reading the bundle spares an agent. Below zero the bundle is the larger of the two." },
  saving_vs_source: { label: "vs source", num: true, info: "The share of a whole-repo crawl the bundle spares an agent." },
  specialists_in_bundle: { label: "Specialists", num: true, term: "specialist" },
} as const satisfies Record<string, { label: string; num: boolean; term?: Term; info?: string }>;
export type SortKey = keyof typeof SORTS;

/** Compare two repos on a column; one with no figure sorts below every other. */
export const by = (key: SortKey, up: boolean) => (a: Repo, b: Repo) => {
  const x = a[key], y = b[key];
  // A missing figure goes last in either direction, decided before the `up` flip.
  if (x == null || y == null) return (x == null ? 1 : 0) - (y == null ? 1 : 0);
  const order = typeof x === "string" || typeof y === "string" ? String(x).localeCompare(String(y)) : (x as number) - (y as number);
  return up ? order : -order;
};
