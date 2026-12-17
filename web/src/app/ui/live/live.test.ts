import { describe, expect, it } from "vitest";
import { finished, HOUR, running, standingDue, upcoming } from "./live";

const NOW = Date.parse("2026-11-20T14:10:00Z");
const iso = (h: number) => new Date(NOW + h * HOUR).toISOString();
const unit = (u: object) => ({ unit: "ai-audit-x", description: "X", health: "ok", enabled: true, next_run: "", last_start: "", median_s: null, runs: [], ...u }) as never;
const run = (r: object) => ({ run_id: "r1", pipeline: "repo-audit", status: "success", started_at: iso(-2), finished_at: iso(-1), findings: 3,
  current_stage: "", repos_total: 0, repos_completed: 0, ...r }) as never;

describe("running now", () => {
  it("lists a running job, a running pipeline with its progress, and a held pack, newest start first", () => {
    const items = running(
      [unit({ unit: "ai-audit-merge-poll", health: "running", median_s: 600, runs: [{ result: "running", started_at: iso(-0.5) }] }), unit({})],
      [run({ status: "running", started_at: iso(-1), current_stage: "scan", repos_total: 4, repos_completed: 1 }), run({ run_id: "r2" })],
      [{ id: "pack-forge-1", title: "Leak", repo: "forge", status: "claimed", status_updated_at: iso(-3) }] as never, NOW);
    expect(items.map((i) => [i.kind, i.what])).toEqual([["job", "merge-poll"], ["run", "r1"], ["pack", "Leak"]]);
    expect(items[0]?.note).toContain("usually takes 10 min");
    expect(items[1]?.note).toBe("repo-audit · at scan · 1 of 4 repos");
    expect(items[2]?.note).toBe("forge · claimed by an agent");
  });
  it("says when a run marked running has most likely died", () => {
    const [stale] = running([], [run({ status: "running", started_at: iso(-30) })], [], NOW);
    expect(stale?.tone).toBe("critical");
    expect(stale?.note).toContain("may have stopped");
  });
});

describe("next", () => {
  it("is the jobs due within a day, soonest first, never a paused or past one", () => {
    const items = upcoming([
      unit({ unit: "ai-audit-b", next_run: iso(5) }), unit({ unit: "ai-audit-a", next_run: iso(1) }),
      unit({ unit: "ai-audit-later", next_run: iso(30) }), unit({ unit: "ai-audit-paused", health: "paused", next_run: iso(2) }),
      unit({ unit: "ai-audit-past", next_run: iso(-1) }), unit({ unit: "ai-audit-off", enabled: false, next_run: iso(3) }),
    ], NOW);
    expect(items.map((i) => i.what)).toEqual(["a", "b"]);
  });
  it("keeps the standing agents that will run again", () => {
    const agents = ["waiting", "ok", "overdue", "stopped", "ended", "expired"].map((status) => ({ id: status, status })) as never;
    expect(standingDue(agents).map((a) => a.id)).toEqual(["waiting", "ok", "overdue"]);
  });
});

describe("just finished", () => {
  it("is the last day's job runs, pipeline runs and standing agents' runs, newest first", () => {
    const items = finished(
      [unit({ unit: "ai-audit-w", runs: [
        { result: "failed", started_at: iso(-2), ended_at: iso(-1.9), duration_s: 30, detail: "exit 1" },
        { result: "running", started_at: iso(-0.1), ended_at: "" }, { result: "success", started_at: iso(-30), ended_at: iso(-30) },
      ] })],
      [run({ finished_at: iso(-3) }), run({ run_id: "old", finished_at: iso(-40) }), run({ run_id: "live", status: "running", finished_at: null })],
      [{ id: "release-check", runs: [{ at: iso(-0.5), outcome: "quiet", note: "" }, { at: iso(-50), outcome: "done", note: "" }] }] as never, NOW);
    expect(items.map((i) => [i.kind, i.what, i.tone])).toEqual([["agent", "release-check", "ok"], ["job", "w", "critical"], ["run", "r1", "ok"]]);
    expect(items[1]?.note).toBe("failed · took 30 s · exit 1");
  });
});
