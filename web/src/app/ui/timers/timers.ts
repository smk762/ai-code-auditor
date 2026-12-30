import type { Json } from "@/lib/api";
import { ago } from "@/lib/format";

export type Snapshot = Json<"/audit/timers.json">;
export type Unit = Snapshot["units"][number];

export const HEALTH: Record<Unit["health"], [label: string, tone: string]> = {
  ok: ["ok", "ok"], running: ["running", "warn"], warn: ["check", "warn"], fail: ["failed", "critical"], paused: ["paused", ""],
};
const TONE: Record<string, string> = { success: "ok", failed: "critical", running: "warn" };
export const resultTone = (r: string) => (Object.hasOwn(TONE, r) ? TONE[r] : "");
export const shortName = (unit: string) => unit.replace("ai-audit-", "");

/** "in 3 h 20 min": how long until a run, finer than the shared until(), or how long ago one that has passed was. */
export function untilRun(iso: string, now = Date.now()): string {
  if (!iso) return "—";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "—";
  const s = Math.round((t - now) / 1000);
  if (s < 0) return ago(iso, now);
  if (s < 3600) return `in ${Math.max(1, Math.floor(s / 60))} min`;
  if (s < 86400) return `in ${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `in ${Math.floor(s / 86400)} d`;
}

/** The next job to run. ISO times in one offset sort as text. */
export const nextUnit = (units: Unit[], now = Date.now()): Unit | undefined =>
  units.filter((u) => u.next_run && new Date(u.next_run).getTime() > now).sort((a, b) => a.next_run.localeCompare(b.next_run))[0];

/** A job's own "more" link: a useful report page on this site, never an address from outside it.
 * The runs list is the journal behind the timers themselves, not a report page for a job, so a
 * generic link to it would only make the results column misleading. */
export function sitePath(link: string | null | undefined): string | null {
  if (!link || link === "/ui/runs" || !/^\/(?![/\\])/.test(link)) return null;
  try {
    return new URL(link, "https://site.invalid").origin === "https://site.invalid" ? link : null;
  } catch {
    return null;
  }
}

/** A job has no page of its own: its address is the list with it open. */
export const jobUrl = (unit: string) => `/ui/timers?open=${encodeURIComponent(unit)}`;

const DAYS: Record<string, string> = { Mon: "Monday", Tue: "Tuesday", Wed: "Wednesday", Thu: "Thursday", Fri: "Friday", Sat: "Saturday", Sun: "Sunday" };

/** A systemd calendar line in plain words, for the few plain forms the jobs use: "every day at 05:00". Any other form
 *  answers null, and the page shows the line as it is rather than guess. Times are the host's own. The snapshot
 *  holds the line as systemd prints it, in full: a unit's "hourly" comes as "*-*-* *:00:00" and its "*:0/5" as
 *  "*-*-* *:00/5:00", so both spellings are read. */
export function readSchedule(schedule: string): string | null {
  const s = schedule.trim();
  if (s === "hourly" || /^(?:\*-\*-\* )?\*:00(?::00)?$/.test(s)) return "every hour, on the hour";
  if (s === "daily") return "every day at 00:00";
  if (s === "weekly") return "every Monday at 00:00";
  const minutes = /^(?:\*-\*-\* )?\*:00?\/(\d{1,2})(?::00)?$/.exec(s);
  if (minutes) {
    // from minute 0 in steps of n: "every n minutes" only when n divides the hour (0/45 runs at :00 and :45)
    const n = Number(minutes[1]);
    return n > 0 && 60 % n === 0 && n < 60 ? (n === 1 ? "every minute" : `every ${n} minutes`) : null;
  }
  const at = /^(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* ([01]\d|2[0-3]):([0-5]\d)(?::00)?$/.exec(s);
  if (!at) return null;
  return `every ${at[1] ? DAYS[at[1]] : "day"} at ${at[2]}:${at[3]}`;
}

/** How long a job's finished runs took, oldest first, in seconds: what its trend line draws. */
export const durations = (u: Unit): number[] =>
  [...u.runs].reverse().flatMap((r) => (r.result !== "running" && r.duration_s != null ? [r.duration_s] : []));
