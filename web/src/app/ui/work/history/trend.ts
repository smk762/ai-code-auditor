import type { Json } from "@/lib/api";

type History = Json<"/audit/work/history.json">;
type Week = History["closed"][number];
type Night = History["backlog"][number];

/** Each outcome and its colour, bottom of the bar first. */
export const OUTCOMES = [["resolved", "--series-1"], ["wontfix", "--series-2"], ["obsolete", "--series-3"]] as const;

export const day = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short" });
export const totalOf = (w: Week) => w.resolved + w.wontfix + w.obsolete;
export const openOf = (n: Night) => n.todo + n.in_flight + n.unverified;

/** The last `weeks` weeks added up. */
export function recent(closed: readonly Week[], weeks: number) {
  const last = closed.slice(-weeks);
  const sum = (o: "resolved" | "wontfix" | "obsolete") => last.reduce((a, w) => a + w[o], 0);
  return { resolved: sum("resolved"), wontfix: sum("wontfix"), obsolete: sum("obsolete") };
}

/** How the open count moved over the last `days` days, from the first night counted in them; null with one night. */
export function backlogChange(backlog: readonly Night[], days: number): { by: number; since: string } | null {
  const last = backlog.at(-1);
  if (!last) return null;
  const from = new Date(Date.parse(last.date) - days * 86_400_000).toISOString().slice(0, 10);
  const first = backlog.find((n) => n.date >= from);
  return first && first !== last ? { by: openOf(last) - openOf(first), since: first.date } : null;
}
