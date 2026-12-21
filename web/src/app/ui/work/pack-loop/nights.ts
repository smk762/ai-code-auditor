import type { Json } from "@/lib/api";

type Day = Json<"/audit/pack-loop.json">["days"][number];

/** Every calendar day from the oldest night on record to the newest, oldest first: a night that never ran keeps its
 *  place with no figures, so a chart shows the gap instead of closing it. */
export function nightsInOrder(days: readonly Day[]): { date: string; night?: Day }[] {
  const by = new Map(days.map((d) => [d.date, d]));
  const dates = [...by.keys()].sort();
  const first = dates[0], last = dates.at(-1);
  if (!first || !last) return [];
  const out: { date: string; night?: Day }[] = [];
  for (let t = Date.parse(`${first}T00:00:00Z`); t <= Date.parse(`${last}T00:00:00Z`) && out.length < 400; t += 86_400_000) {
    const date = new Date(t).toISOString().slice(0, 10);
    out.push({ date, night: by.get(date) });
  }
  return out;
}

/** The models that ran sessions on these nights, the one that spent the most first. */
export function modelsOf(days: readonly Day[]): string[] {
  const spent = new Map<string, number>();
  for (const d of days) for (const [m, t] of Object.entries(d.by_model)) spent.set(m, (spent.get(m) ?? 0) + t.spent);
  return [...spent.keys()].sort((a, b) => (spent.get(b) ?? 0) - (spent.get(a) ?? 0) || a.localeCompare(b));
}

/** One figure of a night's billing tallies added up across the ways it was billed. */
export const acrossBilling = (d: Day, key: "attempts" | "limited" | "errors") =>
  Object.values(d.by_billing).reduce((a, b) => a + (b[key] ?? 0), 0);
