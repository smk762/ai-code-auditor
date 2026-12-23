// Formatting shared by every page.

export const SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"] as const;
/** How severe, as a number a table can sort by: info 1 up to critical 5, any case. One it doesn't know has none. */
export const severityLevel = (s: string | null | undefined) => { const i = (SEVERITIES as readonly string[]).indexOf(String(s).toUpperCase()); return i < 0 ? null : SEVERITIES.length - i; };
/** A risk tier, and a trust rank, the same way: LOW 1 to HIGH 3, report 1 to merge 3. */
const levelIn = (list: readonly string[], fold: (s: string) => string) => (s: string | null | undefined) => { const i = list.indexOf(fold(String(s))); return i < 0 ? null : i + 1; };
export const tierLevel = levelIn(["LOW", "MEDIUM", "HIGH"], (s) => s.toUpperCase());
export const rankLevel = levelIn(["report", "pr", "merge"], (s) => s.toLowerCase());

export const int = (x: number | null | undefined) => (x || 0).toLocaleString();
export const plural = (n: number | null | undefined, word: string) => `${int(n)} ${word}${n === 1 ? "" : "s"}`;
export const words = (s: string | null | undefined) => String(s ?? "").replace(/_/g, " ");

export function money(x: number | null | undefined): string {
  if (x == null) return "—";
  if (x >= 100) return `$${x.toFixed(0)}`;
  return x === 0 || x >= 0.01 ? `$${x.toFixed(2)}` : `$${x.toFixed(3)}`;
}

/** A future time (an expiry, a next run): "in 23 h", "in 6 d"; "expired" once it has passed. */
export function until(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "—";
  const s = Math.round((new Date(iso).getTime() - now) / 1000);
  if (s <= 0) return "expired";
  if (s < 3600) return `in ${Math.max(1, Math.floor(s / 60))} min`;
  if (s < 86400) return `in ${Math.floor(s / 3600)} h`;
  return `in ${Math.floor(s / 86400)} d`;
}

export function ago(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return "—";
  const s = Math.round((now - new Date(iso).getTime()) / 1000);
  if (s < -60) return until(iso, now); // a future time is not "just now"
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

export function duration(ms: number | null | undefined): string {
  if (ms == null) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
}

export const when = (iso: string | null | undefined) =>
  iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";

/** A share as a percent: 0.256 → "26%"; `digits` keeps decimals. Nothing is a dash, never 0%. */
export const pct = (x: number | null | undefined, digits = 0) => (x == null || !Number.isFinite(x) ? "—" : `${(x * 100).toFixed(digits)}%`);

/** A count short enough for an axis: 950, 1.2K, 12.9K, 129K, 4.2M. One decimal while the number before the letter is
 *  under 100, whatever the letter: by the count's size alone, 1.5M would read "2M". */
export function compact(x: number | null | undefined): string {
  if (x == null || !Number.isFinite(x)) return "—";
  const size = Math.abs(x);
  const shown = size / 1000 ** Math.min(4, Math.floor(Math.log10(Math.max(size, 1)) / 3)); // 4: Intl stops at T
  return new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: shown < 100 ? 1 : 0 }).format(x);
}

const SPAN_UNITS: Record<string, number> = {
  us: 1e-6, "μs": 1e-6, "µs": 1e-6, ms: 1e-3, s: 1, min: 60, h: 3600, d: 86_400, w: 604_800, month: 2_629_800, y: 31_557_600,
};
/** A time span as systemd writes it ("1min 23.4s", "912ms", "2h 3min") in seconds, so a table sorts by how long and
 *  not by the alphabet. Nothing for words that aren't a span. */
export function spanSeconds(span: string | null | undefined): number | null {
  const parts = (span ?? "").trim().split(/\s+/).filter(Boolean);
  let total = 0;
  for (const part of parts) {
    const m = /^(\d+(?:\.\d+)?)([a-zμµ]+)$/.exec(part);
    const unit = SPAN_UNITS[m?.[2] ?? ""];
    if (!m || !unit) return null;
    total += Number(m[1]) * unit;
  }
  return parts.length ? total : null;
}
