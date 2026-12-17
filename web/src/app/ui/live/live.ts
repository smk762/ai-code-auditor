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
export type Item = { key: string; kind: "job" | "run" | "agent" | "pack"; what: string; href: string; at: string; note: string; tone: string };

export const HOUR = 3_600_000;
/** How far ahead "next" looks, and how far back "just finished" does. */
export const WINDOW = 24 * HOUR;
/** A run still marked running after this long has most likely died without saying so. */
export const STALE = 12 * HOUR;

const ms = (iso: string | null | undefined) => (iso ? new Date(iso).getTime() : NaN);
const mins = (s: number | null | undefined) => (s == null ? "" : s < 90 ? `${Math.round(s)} s` : s < 5400 ? `${Math.round(s / 60)} min` : `${(s / 3600).toFixed(1)} h`);
const TONE: Record<string, string> = { success: "ok", failed: "critical", skipped: "" };

/** Running now: jobs whose service is up, pipeline runs not finished, packs an agent holds. Newest start first. */
export function running(units: Units, runs: Runs, packs: Packs, now = Date.now()): Item[] {
  const jobs = units.flatMap((u): Item[] => {
    const r = u.runs.find((x) => x.result === "running");
    if (u.health !== "running" && !r) return [];
    const typical = u.median_s ? `usually takes ${mins(u.median_s)}` : "";
    return [{ key: `job:${u.unit}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: r?.started_at || u.last_start,
      note: [u.description, typical].filter(Boolean).join(" · "), tone: "warn" }];
  });
  const pipelines = runs.filter((r) => r.status === "running").map((r): Item => {
    const stale = now - ms(r.started_at) > STALE;
    const progress = r.repos_total ? `${r.repos_completed} of ${r.repos_total} repos` : "";
    return { key: `run:${r.run_id}`, kind: "run", what: r.run_id, href: runUrl(r.run_id), at: r.started_at ?? "",
      note: stale ? "still marked running, but nothing for hours: it may have stopped without saying so"
        : [r.pipeline, r.current_stage && `at ${r.current_stage}`, progress].filter(Boolean).join(" · "), tone: stale ? "critical" : "warn" };
  });
  const held = packs.map((p): Item => ({ key: `pack:${p.id}`, kind: "pack", what: p.title, href: packUrl(p.id), at: p.status_updated_at ?? "",
    note: `${p.repo} · ${p.status === "claimed" ? "claimed by an agent" : "in progress"}`, tone: "warn" }));
  return [...jobs, ...pipelines, ...held].sort((a, b) => ms(b.at) - ms(a.at) || a.key.localeCompare(b.key));
}

/** Due within `window`: each scheduled job's next start, soonest first. A paused or switched-off job is not due. */
export function upcoming(units: Units, now = Date.now(), window = WINDOW): Item[] {
  return units
    .filter((u) => u.next_run && u.health !== "paused" && u.enabled !== false && ms(u.next_run) > now && ms(u.next_run) - now <= window)
    .map((u): Item => ({ key: `job:${u.unit}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: u.next_run,
      note: [u.description, u.median_s ? `usually takes ${mins(u.median_s)}` : ""].filter(Boolean).join(" · "), tone: "" }))
    .sort((a, b) => ms(a.at) - ms(b.at));
}

/** The standing agents that will run again: they say when in words ("daily at 08:30 UTC"), not as a time. */
export const standingDue = (agents: Agents) => agents.filter((a) => a.status === "waiting" || a.status === "ok" || a.status === "overdue");

/** Ended within `window`: job runs, pipeline runs and standing agents' runs, newest first. */
export function finished(units: Units, runs: Runs, agents: Agents, now = Date.now(), window = WINDOW): Item[] {
  const recent = (iso: string | null | undefined) => now - ms(iso) <= window && ms(iso) <= now;
  const jobs = units.flatMap((u) => u.runs.filter((r) => r.result !== "running" && recent(r.ended_at || r.started_at)).map((r): Item => ({
    key: `job:${u.unit}:${r.started_at}`, kind: "job", what: shortName(u.unit), href: jobUrl(u.unit), at: r.ended_at || r.started_at,
    note: [r.result, r.duration_s != null ? `took ${mins(r.duration_s)}` : "", r.detail ?? ""].filter(Boolean).join(" · "), tone: TONE[r.result] ?? "",
  })));
  const pipelines = runs.filter((r) => r.status !== "running" && recent(r.finished_at)).map((r): Item => ({
    key: `run:${r.run_id}`, kind: "run", what: r.run_id, href: runUrl(r.run_id), at: r.finished_at ?? "",
    note: [r.status, r.pipeline, `${r.findings} findings`].join(" · "), tone: TONE[r.status] ?? (r.status === "partial" ? "warn" : ""),
  }));
  const standing = agents.flatMap((a) => a.runs.filter((r) => recent(r.at)).map((r): Item => ({
    key: `agent:${a.id}:${r.at}`, kind: "agent", what: a.id, href: "/ui/timers", at: r.at,
    note: [r.outcome, r.note].filter(Boolean).join(" · "), tone: r.outcome === "failed" ? "critical" : "ok",
  })));
  return [...jobs, ...pipelines, ...standing].sort((a, b) => ms(b.at) - ms(a.at) || a.key.localeCompare(b.key));
}
