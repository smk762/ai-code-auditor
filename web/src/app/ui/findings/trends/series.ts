import type { Json } from "@/lib/api";
import { SEVERITIES } from "@/lib/format";

export type Trends = Json<"/audit/findings/trends.json">;
export type Point = Trends["history"][number] & {
  sev: Record<string, number>; total: number;
  /** Repos this run counts for the first time, and their findings. */
  fresh: string[]; added: number;
  /** Files the run couldn't review: their findings went missing, not away. */
  blind: number;
};
const sum = (o: Record<string, number> | undefined) => Object.values(o ?? {}).reduce((a, b) => a + b, 0);

/** Totals per run, for one repo or (repo = "") all of them. */
export function series(history: Trends["history"], repo: string): Point[] {
  const mine = (r: string) => !repo || r === repo;
  return history.map((p) => {
    const sev: Record<string, number> = Object.fromEntries(SEVERITIES.map((s) => [s, 0]));
    for (const [r, c] of Object.entries(p.by_repo)) if (mine(r)) for (const [s, n] of Object.entries(c)) sev[s] = (sev[s] ?? 0) + n;
    const fresh = p.new_repos.filter(mine);
    return {
      ...p, sev, total: sum(sev), fresh, added: fresh.reduce((a, r) => a + sum(p.by_repo[r]), 0),
      blind: Object.entries(p.unreviewed).reduce((a, [r, n]) => a + (mine(r) ? n : 0), 0),
    };
  });
}

/** The change from `q` to `p` without the repos `p` counts for the first time: scanning more repos isn't findings
 *  appearing. */
export const change = (p: Point, q: Point) => p.total - q.total - p.added;

/** Pack work on the last run's findings, for one repo or all. */
export function packWork(matrix: Trends["pack_matrix"], repo: string) {
  const status: Record<string, number> = {}, resolved: Record<string, number> = {};
  for (const [r, c] of Object.entries(matrix)) if (!repo || r === repo) {
    for (const [s, n] of Object.entries(c.by_status)) status[s] = (status[s] ?? 0) + n;
    for (const [s, n] of Object.entries(c.resolved_by_severity)) resolved[s] = (resolved[s] ?? 0) + n;
  }
  return { status, resolved };
}

/** How many of the last run's `total` findings are left to do: a pack an agent resolved, or one closed as wontfix or
 *  obsolete, is reported again by every scan until the code changes, but is no work. A finding with no pack is left. */
export function leftToDo(status: Record<string, number>, total: number) {
  const { resolved = 0, wontfix = 0, obsolete = 0 } = status;
  return { left: Math.max(0, total - resolved - wontfix - obsolete), closed: { wontfix, resolved, obsolete } };
}
