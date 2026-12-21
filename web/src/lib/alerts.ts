import type { Json } from "./api";

export type Alert = Json<"/audit/alerts.json">["alerts"][number];

/** The bar's one line: what stops scheduled work. Failing checks (spend, a scanner) are on the Overview and Timers pages. */
export function barText(alerts: Alert[]): string {
  const stopping = alerts.filter((a) => a.kind !== "check" && a.level === "critical");
  const first = stopping[0];
  if (!first) return "";
  const more = stopping.length - 1;
  return first.text + (first.affects.length ? ` (affects ${first.affects.join(", ")})` : "") + (more ? ` · and ${more} more` : "");
}
