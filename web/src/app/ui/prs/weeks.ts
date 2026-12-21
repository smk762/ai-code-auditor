// Merged PRs counted per week. The API lists the PRs, not the weeks, so the page buckets the list it was given and
// says when that list is partial.

export type Merge = { at: string | null | undefined; who: string; reverted: boolean; fixed: boolean; mature: boolean };
/** `reverts` and `fixes` each count a PR that was both reverted and fixed forward, and `both` counts those: a stack of
 *  the two takes `fixes - both`, so one PR is never two of a bar. */
export type Week = { week: string; merged: number; by: Record<string, number>; reverts: number; fixes: number; both: number; maturing: number };
const empty = (week: string): Week => ({ week, merged: 0, by: {}, reverts: 0, fixes: 0, both: 0, maturing: 0 });

/** The Monday (UTC) of the week a time falls in, as "2026-01-05". */
export function monday(iso: string): string | null {
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return null;
  const d = new Date(t);
  d.setUTCDate(d.getUTCDate() - ((d.getUTCDay() + 6) % 7));
  return d.toISOString().slice(0, 10);
}

/** Every week from the first merge to the last, oldest first, a week with no merge included as zeroes so a gap
 *  shows as a gap. A PR with no readable merge time is left out. */
export function weeks(merges: readonly Merge[]): Week[] {
  const by = new Map<string, Week>();
  for (const m of merges) {
    const week = m.at ? monday(m.at) : null;
    if (!week) continue;
    const w = by.get(week) ?? empty(week);
    w.merged += 1;
    w.by[m.who] = (w.by[m.who] ?? 0) + 1;
    if (m.reverted) w.reverts += 1;
    if (m.fixed) w.fixes += 1;
    if (m.reverted && m.fixed) w.both += 1;
    if (!m.mature) w.maturing += 1;
    by.set(week, w);
  }
  const keys = [...by.keys()].sort();
  const first = keys[0], last = keys.at(-1);
  if (!first || !last) return [];
  const out: Week[] = [];
  for (let t = Date.parse(`${first}T00:00:00Z`); t <= Date.parse(`${last}T00:00:00Z`); t += 7 * 86_400_000) {
    const week = new Date(t).toISOString().slice(0, 10);
    out.push(by.get(week) ?? empty(week));
  }
  return out;
}
