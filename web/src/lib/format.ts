// Formatting shared by every page.

export const SEVERITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"] as const;
/** How severe, as a number a table can sort by: info 1 up to critical 5, any case. One it doesn't know has none. */
export const severityLevel = (s: string | null | undefined) => { const i = (SEVERITIES as readonly string[]).indexOf(String(s).toUpperCase()); return i < 0 ? null : SEVERITIES.length - i; };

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
