import type { Json } from "@/lib/api";
import { int, plural, SEVERITIES, words } from "@/lib/format";

export type Night = Json<"/audit/night.json">;
export type Session = NonNullable<Night["session"]>;
type Mission = Session["missions"][number];

// Workers report ESCALATE; older records and the API's own list say ESCALATED.
const STATUS: Record<string, { at: number; tone: string; label?: string }> = {
  FAILED: { at: 0, tone: "critical" }, ESCALATE: { at: 1, tone: "critical", label: "escalated" }, ESCALATED: { at: 1, tone: "critical" },
  PARTIAL: { at: 2, tone: "warn" }, COMPLETED: { at: 3, tone: "ok" },
};
export const statusLabel = (s: string) => STATUS[s]?.label ?? words(s).toLowerCase();
export const statusTone = (s: string) => STATUS[s]?.tone ?? "";

/** Where a status stands from what went wrong to what went well. */
export const troubleRank = (s: string) => STATUS[s]?.at ?? 9;
/** What went wrong first, then by repo. */
export const byTrouble = (a: Mission, b: Mission) => troubleRank(a.status) - troubleRank(b.status) || a.repo.localeCompare(b.repo);

/** "3 completed · 1 failed" from the counts, the worst last as the API lists them; zeroes left out. */
export const countParts = (counts: Record<string, number>) =>
  Object.entries(counts).filter(([, n]) => n).map(([s, n]) => ({ status: s, text: `${int(n)} ${statusLabel(s)}` }));

const rank = (sev: string | null) => { const i = (SEVERITIES as readonly string[]).indexOf(String(sev).toUpperCase()); return i < 0 ? SEVERITIES.length : i; };

type Top = { title: string | null; severity: string | null; repo: string; pr_url?: string | null };
/** The session's own top findings, or the most severe its missions reported when it named none. */
export function topFindings(s: Pick<Session, "top_findings" | "missions">): Top[] {
  if (s.top_findings.length) return s.top_findings;
  return s.missions.flatMap((m) => m.findings.map((f) => ({ title: f.title, severity: f.severity, repo: m.repo })))
    .sort((a, b) => rank(a.severity) - rank(b.severity)).slice(0, 8);
}

/** The counts by the four ways a mission ends, with the older spelling of "escalated" counted under the newer. A
 *  mission under any other word (one whose file has no result reads UNKNOWN) is counted as OTHER, so the parts
 *  always add up to the missions. */
export function missionCounts(counts: Record<string, number>): Record<string, number> {
  const known = { COMPLETED: counts.COMPLETED ?? 0, PARTIAL: counts.PARTIAL ?? 0, ESCALATE: (counts.ESCALATE ?? 0) + (counts.ESCALATED ?? 0), FAILED: counts.FAILED ?? 0 };
  const other = Object.entries(counts).reduce((a, [s, n]) => a + (s in known || s === "ESCALATED" ? 0 : n || 0), 0);
  return { ...known, OTHER: other };
}

/** What to say when nothing needs attention: how the missions ended, as counted. A partial mission, or one with no
 *  result, is no problem to list, but it didn't complete. Scanners and decisions come from the night's record, so
 *  without one nothing is said for them. */
export function allClear(s: Pick<Session, "mission_counts" | "missions_total" | "mithrandir_generated_at">): string {
  const { COMPLETED = 0, PARTIAL = 0, OTHER = 0 } = missionCounts(s.mission_counts);
  const rest = [PARTIAL && `${int(PARTIAL)} partial`, OTHER && `${int(OTHER)} with no result this page can read`].filter(Boolean).join(", ");
  const missions = !s.missions_total ? "no mission left a file"
    : COMPLETED === s.missions_total ? "every mission completed"
      : `no mission failed, and ${int(COMPLETED)} of ${plural(s.missions_total, "mission")} completed (${rest})`;
  return s.mithrandir_generated_at ? `Nothing: ${missions}, every scanner ran and no decisions are pending.`
    : `Nothing listed: ${missions}. The session left no record, so its scanners and decisions are unknown.`;
}
