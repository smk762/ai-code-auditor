import { expect, test } from "vitest";
import { olderThan } from "./age";
import { byTrouble, countParts, type Session, topFindings } from "./night";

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

test("a session that named no top findings shows its missions' most severe", () => {
  const missions = [mission("a", "COMPLETED", [finding("low one", "LOW"), finding("no severity", null)]), mission("b", "COMPLETED", [finding("high one", "high")])];
  expect(topFindings({ top_findings: [], missions }).map((f) => f.title)).toEqual(["high one", "low one", "no severity"]);
});

test("data is old past its limit, and when its time can't be read", () => {
  expect(olderThan("2026-11-20T00:30:00Z", 36, NOW)).toBe(false);
  expect(olderThan("2026-11-18T00:30:00Z", 36, NOW)).toBe(true);
  expect(olderThan(null, 36, NOW)).toBe(true);
});
