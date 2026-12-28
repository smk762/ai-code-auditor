import type { Json } from "@/lib/api";
import { neutral, series, type Token } from "@/lib/palette";

type Day = Json<"/audit/pack-loop.json">["days"][number];

/** The most calendar days a chart draws: history older than this is left out, so a night recorded years back can't
 *  fill the chart with thousands of bars. */
const MOST_NIGHTS = 400;

/** The newest calendar days, up to :data:`MOST_NIGHTS` of them, from the oldest of those to the newest, oldest first:
 *  a night that never ran keeps its place with no figures, so a chart shows the gap instead of closing it. */
export function nightsInOrder(days: readonly Day[]): { date: string; night?: Day }[] {
  const by = new Map(days.map((d) => [d.date, d]));
  const dates = [...by.keys()].sort();
  const first = dates[0], last = dates.at(-1);
  if (!first || !last) return [];
  const end = Date.parse(`${last}T00:00:00Z`);
  const start = Math.max(Date.parse(`${first}T00:00:00Z`), end - (MOST_NIGHTS - 1) * 86_400_000);
  const out: { date: string; night?: Day }[] = [];
  for (let t = start; t <= end; t += 86_400_000) {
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

/** A colour for each model stacked in one bar, in the order given. A model keeps its own (`own`, usage/format.ts)
 *  unless another has it: two of one family share theirs, and a model with none is grey, which parts stacked on each
 *  other can't be. Those take the series colours nobody has, and grey once those run out. Colours are dealt by name,
 *  not by rank, so a model keeps its colour when a night changes the order. */
export function modelColours(models: readonly string[], own: (model: string) => Token): Token[] {
  const byName = [...models].sort();
  const colour = new Map<string, Token>();
  for (const m of byName) {
    const t = own(m);
    if (t !== neutral() && ![...colour.values()].includes(t)) colour.set(m, t);
  }
  const free: Token[] = [];
  for (let i = 0; series(i) !== neutral(); i += 1) if (![...colour.values()].includes(series(i))) free.push(series(i));
  for (const m of byName) if (!colour.has(m)) colour.set(m, free.shift() ?? neutral());
  return models.map((m) => colour.get(m) ?? neutral());
}

/** One figure of a night's billing tallies added up across the ways it was billed. */
export const acrossBilling = (d: Day, key: "attempts" | "limited" | "errors") =>
  Object.values(d.by_billing).reduce((a, b) => a + (b[key] ?? 0), 0);
