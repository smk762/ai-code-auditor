// What the auditor is doing: running now, due next, and just finished, from the routes the Timers, Runs and Work pages
// read. Pure, so the page and its tests share it.
import type { Json } from "@/lib/api";
import { packUrl, runUrl } from "@/lib/links";
import { jobUrl, shortName } from "../timers/timers";

type Units = Json<"/audit/timers.json">["units"];
type Runs = Json<"/audit/runs.json">["runs"];
type Agents = Json<"/audit/standing-agents.json">["agents"];
type Packs = Json<"/audit/work/queue.json">["rows"];

/** One line of the page. `at` is when it started (now), is due (next) or ended (done); `tone` a status class. */
export type Item = {
  key: string; kind: "job" | "run" | "agent" | "pack"; what: string; href: string; at: string; note: string; tone: string;
  /** How far along something running is, when the reads say: a run's repos done of its total, a job's time so far of
   *  what it usually takes. Its `label` says it in words. */
  progress?: { value: number; of: number; label: string };
};

export const HOUR = 3_600_000;
/** How far ahead "next" looks, and how far back "just finished" does. */
export const WINDOW = 24 * HOUR;
/** A run still marked running after this long has most likely died without saying so. */
export const STALE = 12 * HOUR;
/** The job list (`/audit/timers.json`) is a snapshot `ai-audit timers` writes, about hourly: older than this, the page
 *  says how old it is where that changes the answer. */
export const SNAPSHOT_OLD = 15 * 60_000;

const ms = (iso: string | null | undefined) => (iso ? new Date(iso).getTime() : NaN);
/** For sorting: a missing or unreadable time counts as the oldest, so the order holds from one read to the next. */
const key = (i: Item) => { const t = ms(i.at); return Number.isNaN(t) ? 0 : t; };
const newestFirst = (a: Item, b: Item) => key(b) - key(a) || a.key.localeCompare(b.key);
const mins = (s: number | null | undefined) => (s == null ? "" : s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);
const TONE: Record<string, string> = { success: "ok", failed: "critical", timed_out: "critical", skipped: "" };
/** A pipeline run that ended with these got through: its findings count means something. */
const COMPLETED = new Set(["success", "completed", "partial", "partial_success"]);

/** Running now: jobs whose service is up, pipeline runs not finished, packs an agent holds. Newest start first.
 *  `asOf` is when the job list was written: a job running then, in a list older than its usual run, may be done.
 *  A job counts only by its service's state: a journal start with no end (a reboot mid-run) is not a running job. */
export function running(units: Units, runs: Runs, packs: Packs, now = Date.now(), asOf?: string | null): Item[] {
  const age = now - ms(asOf);
  const jobs = units.flatMap((u): Item[] => {
    if (u.health !== "running") return [];
    const r = u.runs.find((x) => x.result === "running");
    const typical = u.median_s ? `usually takes ${mins(u.median_s)}` : "";
    const old = age > Math.max((u.median_s ?? 0) * 1000, SNAPSHOT_OLD);
    // time so far against the usual time: only for a job the list still vouches for, and never past the end of the bar
    const sofar = (now - ms(r?.started_at || u.last_start)) / 1000;
    const progress = !old && u.median_s && sofar >= 0
      ? { progress: { value: Math.min(sofar, u.median_s), of: u.median_s, label: sofar > u.median_s ? `${mins(sofar)} so far, longer than the usual ${mins(u.median_s)}` : `${mins(sofar)} of the usual ${mins(u.median_s)}` } } : {};
    return [{ key: `job:${u.unit}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: r?.started_at || u.last_start,
      note: [old && `running when the job list was written, ${mins(age / 1000)} ago: it may have finished since`, u.description, typical]
        .filter(Boolean).join(" · "), tone: old ? "" : "warn", ...progress }];
  });
  const pipelines = runs.filter((r) => r.status === "running").map((r): Item => {
    const stale = now - ms(r.started_at) > STALE;
    const progress = r.repos_total ? `${r.repos_completed} of ${r.repos_total} repos` : "";
    // a run records no "last moved", so only its age can be told: it may still be working
    return { key: `run:${r.run_id}`, kind: "run", what: r.run_id, href: runUrl(r.run_id), at: r.started_at ?? "",
      note: [r.pipeline, r.current_stage && `at ${r.current_stage}`, progress,
        stale && `started ${mins((now - ms(r.started_at)) / 1000)} ago: it may have stopped without saying so`].filter(Boolean).join(" · "),
      tone: stale ? "critical" : "warn",
      ...(r.repos_total ? { progress: { value: r.repos_completed, of: r.repos_total, label: `${r.repos_completed} of ${r.repos_total} repos done` } } : {}) };
  });
  const held = packs.map((p): Item => {
    const stale = now - ms(p.status_updated_at) > STALE;
    return { key: `pack:${p.id}`, kind: "pack", what: p.title, href: packUrl(p.id), at: p.status_updated_at ?? "",
      note: [p.repo, p.status === "claimed" ? "claimed by an agent" : "in progress",
        stale && "not moved for hours: the agent may have stopped without releasing it"].filter(Boolean).join(" · "),
      tone: stale ? "critical" : "warn" };
  });
  return [...jobs, ...pipelines, ...held].sort(newestFirst);
}

/** Due within `window`: each scheduled job's next start, soonest first. A paused or switched-off job is not due.
 *  One whose start passed after the job list (`asOf`) was written stays, marked: the list doesn't know its next. */
export function upcoming(units: Units, now = Date.now(), window = WINDOW, asOf?: string | null): Item[] {
  const since = ms(asOf);
  const due = (t: number) => (t > now || t > since) && t - now <= window;
  return units
    .filter((u) => u.next_run && u.health !== "paused" && u.enabled !== false && due(ms(u.next_run)))
    .map((u): Item => ({ key: `job:${u.unit}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: u.next_run,
      note: [ms(u.next_run) <= now && "was due after the job list was written: a newer list will say when it runs again",
        u.description, u.median_s ? `usually takes ${mins(u.median_s)}` : ""].filter(Boolean).join(" · "), tone: "" }))
    .sort((a, b) => key(a) - key(b));
}

/** A start time: the hour, with the day too when it is not today. */
export function clock(iso: string, now = Date.now()): string {
  const d = new Date(iso);
  if (!iso || Number.isNaN(d.getTime())) return "—";
  const today = d.toDateString() === new Date(now).toDateString();
  return d.toLocaleString(undefined, { ...(today ? {} : { day: "numeric", month: "short" }), hour: "2-digit", minute: "2-digit" });
}

/** How old the job list is, when that is old enough to say. */
export const snapshotAge = (asOf: string | null | undefined, now = Date.now()) =>
  now - ms(asOf) > SNAPSHOT_OLD ? mins((now - ms(asOf)) / 1000) : "";

/** The standing agents that will run again: they say when in words ("daily at 08:30 UTC"), not as a time. */
export const standingDue = (agents: Agents) => agents.filter((a) => a.status === "waiting" || a.status === "ok" || a.status === "overdue" || a.status === "failing");

/** The run statuses to ask for when listing finished runs: every one the facets name but "running", so a day of
 *  runs still marked running can't push finished ones off the page. Empty (no filter) when there are none. */
export const finishedStatuses = (statuses: Record<string, number>) =>
  Object.keys(statuses).filter((s) => s !== "running").sort().join(",");

/** Ended within `window`: job runs, pipeline runs and standing agents' runs, newest first. */
export function finished(units: Units, runs: Runs, agents: Agents, now = Date.now(), window = WINDOW): Item[] {
  const recent = (iso: string | null | undefined) => now - ms(iso) <= window && ms(iso) <= now;
  const jobs = units.flatMap((u) => u.runs.filter((r) => r.result !== "running" && recent(r.ended_at || r.started_at)).map((r): Item => ({
    key: `job:${u.unit}:${r.started_at}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: r.ended_at || r.started_at,
    note: [r.result, r.duration_s != null ? `took ${mins(r.duration_s)}` : "", r.detail ?? ""].filter(Boolean).join(" · "), tone: TONE[r.result] ?? "",
  })));
  const pipelines = runs.filter((r) => r.status !== "running" && recent(r.finished_at)).map((r): Item => ({
    key: `run:${r.run_id}`, kind: "run", what: r.run_id, href: runUrl(r.run_id), at: r.finished_at ?? "",
    note: [r.status, r.pipeline, COMPLETED.has(r.status) && `${r.findings} findings`].filter(Boolean).join(" · "), tone: TONE[r.status] ?? (r.status === "partial" ? "warn" : ""),
  }));
  const standing = agents.flatMap((a) => a.runs.filter((r) => recent(r.at)).map((r): Item => ({
    key: `agent:${a.id}:${r.at}`, kind: "agent", what: a.id, href: "/ui/timers", at: r.at,
    note: [r.outcome, r.note].filter(Boolean).join(" · "), tone: r.outcome === "failed" ? "critical" : "ok",
  })));
  return [...jobs, ...pipelines, ...standing].sort(newestFirst);
}
