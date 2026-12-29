import { expect, test } from "vitest";
import { olderThan } from "./age";
import { allClear, byTrouble, countParts, missionCounts, type Session, topFindings } from "./night";

const NOW = Date.parse("2026-11-20T14:00:00Z");
const mission = (repo: string, status: string, findings: Session["missions"][number]["findings"] = []): Session["missions"][number] =>
  ({ id: `${repo}-${status}`, repo, mission: "bughunt", title: "", status, summary: "", escalate_reason: "", findings });
const finding = (title: string, severity: string | null) =>
  ({ id: null, title, severity, category: null, missing_evidence: null, evidence: null, recommendation: null });

test("missions that went wrong come first, whichever word the worker used for escalated", () => {
  const order = [mission("b", "COMPLETED"), mission("a", "COMPLETED"), mission("c", "ESCALATE"), mission("d", "PARTIAL"), mission("e", "FAILED")].sort(byTrouble);
  expect(order.map((m) => m.repo)).toEqual(["e", "c", "d", "a", "b"]);
  expect(countParts({ COMPLETED: 2, FAILED: 0, ESCALATE: 1 }).map((p) => p.text)).toEqual(["2 completed", "1 escalated"]);
});

test("the ways a night's missions ended add up to its missions: a status that is none of the four is counted, not dropped", () => {
  const counts = { COMPLETED: 2, PARTIAL: 0, FAILED: 1, ESCALATED: 1, ESCALATE: 2, UNKNOWN: 1, TIMEOUT: 1 };
  expect(missionCounts(counts)).toEqual({ COMPLETED: 2, PARTIAL: 0, ESCALATE: 3, FAILED: 1, OTHER: 2 });
  expect(Object.values(missionCounts(counts)).reduce((a, b) => a + b, 0)).toBe(8);
  expect(missionCounts({ COMPLETED: 3 }).OTHER).toBe(0);
});

test("a session that named no top findings shows its missions' most severe", () => {
  const missions = [mission("a", "COMPLETED", [finding("low one", "LOW"), finding("no severity", null)]), mission("b", "COMPLETED", [finding("high one", "high")])];
  expect(topFindings({ top_findings: [], missions }).map((f) => f.title)).toEqual(["high one", "low one", "no severity"]);
});

test("data is old past its limit, and when its time can't be read", () => {
  expect(olderThan("2026-11-20T00:30:00Z", 36, NOW)).toBe(false);
  expect(olderThan("2026-11-18T00:30:00Z", 36, NOW)).toBe(true);
  expect(olderThan(null, 36, NOW)).toBe(true);
});

test("a night with nothing to list says how its missions ended, and speaks for scanners and decisions only from a record", () => {
  const night = (mission_counts: Record<string, number>, mithrandir_generated_at: string | null = "2026-11-20T06:00:00Z") =>
    allClear({ mission_counts, mithrandir_generated_at, missions_total: Object.values(mission_counts).reduce((a, b) => a + b, 0) });
  expect(night({ COMPLETED: 6, PARTIAL: 0 })).toBe("Nothing: every mission completed, every scanner ran and no decisions are pending.");
  expect(night({ COMPLETED: 6, PARTIAL: 5, UNKNOWN: 1 })).toBe("Nothing: no mission failed, and 6 of 12 missions completed (5 partial, 1 with no result this page can read), every scanner ran and no decisions are pending.");
  expect(night({ COMPLETED: 2 }, null)).toBe("Nothing listed: every mission completed. The session left no record, so its scanners and decisions are unknown.");
  expect(night({})).toContain("no mission left a file");
});
