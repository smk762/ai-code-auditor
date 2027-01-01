import { describe, expect, it } from "vitest";
import { clock, finished, finishedStatuses, HOUR, running, snapshotAge, standingDue, upcoming, WINDOW } from "./live";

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
  it("says how far along a run is by its repos, and a job by what it usually takes, never past the end of the bar", () => {
    const job = (started: number, more: object = {}) => unit({ unit: "ai-audit-merge-poll", health: "running", median_s: 600, runs: [{ result: "running", started_at: iso(started) }], ...more });
    const [late] = running([job(-0.5)], [], [], NOW);
    expect(late?.progress).toEqual({ value: 600, of: 600, label: "30 min so far, longer than the usual 10 min" });
    const [early] = running([job(-0.05)], [], [], NOW);
    expect(early?.progress).toEqual({ value: 180, of: 600, label: "3 min of the usual 10 min" });
    const [r] = running([], [run({ status: "running", started_at: iso(-1), repos_total: 4, repos_completed: 1 })], [], NOW);
    expect(r?.progress).toEqual({ value: 1, of: 4, label: "1 of 4 repos done" });
    // nothing to draw: no usual time, no repo count, a job list too old to vouch for the job, a held pack
    expect(running([job(-0.5, { median_s: null })], [], [], NOW)[0]?.progress).toBeUndefined();
    expect(running([job(-0.5)], [], [], NOW, iso(-1))[0]?.progress).toBeUndefined();
    expect(running([], [run({ status: "running" })], [], NOW)[0]?.progress).toBeUndefined();
    expect(running([], [], [{ id: "p", title: "Leak", repo: "forge", status: "claimed", status_updated_at: iso(-3) }] as never, NOW)[0]?.progress).toBeUndefined();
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
    const agents = ["waiting", "ok", "overdue", "failing", "stopped", "ended", "expired"].map((status) => ({ id: status, status })) as never;
    expect(standingDue(agents).map((a) => a.id)).toEqual(["waiting", "ok", "overdue", "failing"]);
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

describe("review fixes", () => {
  it("marks a job the job list says is running once that list is older than the job's usual run", () => {
    const merge = unit({ unit: "ai-audit-merge-poll", health: "running", median_s: 60, runs: [{ result: "running", started_at: iso(-1.1) }] });
    expect(running([merge], [], [], NOW, iso(-1))[0]?.note).toContain("may have finished since");
    expect(running([merge], [], [], NOW, iso(-0.05))[0]?.note).not.toContain("may have finished"); // 3 min old: fresh
  });
  it("keeps a job whose start passed after the job list was written, and drops one that passed before", () => {
    const items = upcoming([unit({ unit: "ai-audit-a", next_run: iso(-0.5) }), unit({ unit: "ai-audit-b", next_run: iso(-2) })], NOW, WINDOW, iso(-1));
    expect(items.map((i) => i.what)).toEqual(["a"]);
    expect(items[0]?.note).toContain("a newer list will say");
    expect(snapshotAge(iso(-1), NOW)).toBe("60 min");
    expect(snapshotAge(iso(-0.1), NOW)).toBe("");
  });
  it("says when a held pack has not moved for hours", () => {
    const [p] = running([], [], [{ id: "p", title: "T", repo: "forge", status: "claimed", status_updated_at: iso(-48) }] as never, NOW);
    expect(p?.tone).toBe("critical");
    expect(p?.note).toContain("may have stopped");
  });
  it("sorts an item with no start time last, the same way every read", () => {
    const items = running([unit({ unit: "ai-audit-z", health: "running" }), unit({ unit: "ai-audit-y", health: "running", last_start: iso(-1) })],
      [run({ status: "running", started_at: iso(-2) })], [], NOW);
    expect(items.map((i) => i.what)).toEqual(["y", "r1", "z"]);
  });
  it("gives the day with a start time that is not today", () => {
    const hm = { hour: "2-digit", minute: "2-digit" } as const;
    expect(clock(iso(-0.01), NOW)).toBe(new Date(iso(-0.01)).toLocaleTimeString(undefined, hm));
    expect(clock(iso(-48), NOW)).toContain(String(new Date(iso(-48)).getDate()));
    expect(clock(iso(-48), NOW)).not.toBe(new Date(iso(-48)).toLocaleTimeString(undefined, hm));
    expect(clock("", NOW)).toBe("—");
  });
});

describe("pre-merge review fixes", () => {
  it("lists a job only while its service runs, not for a journal start with no end", () => {
    const rebooted = unit({ unit: "ai-audit-watchdog", health: "ok", runs: [{ result: "running", started_at: iso(-30), ended_at: "" }] });
    expect(running([rebooted], [], [], NOW)).toEqual([]);
  });
  it("keeps a long run's stage and progress, and flags its age rather than claiming it went quiet", () => {
    const [r] = running([], [run({ status: "running", started_at: iso(-13), current_stage: "scan", repos_total: 4, repos_completed: 3 })], [], NOW);
    expect(r?.tone).toBe("critical");
    expect(r?.note).toBe("repo-audit · at scan · 3 of 4 repos · started 13.0 h ago: it may have stopped without saying so");
  });
  it("gives a findings count only for a run that got through", () => {
    const items = finished([], [run({ run_id: "f", status: "failed", findings: 0 }), run({ run_id: "s", finished_at: iso(-2) })], [], NOW);
    expect(items.map((i) => i.note)).toEqual(["failed · repo-audit", "success · repo-audit · 3 findings"]);
  });
  it("marks a run its time cap stopped like a failed one, under its own name", () => {
    const [i] = finished([], [run({ run_id: "t", status: "timed_out", findings: 0 })], [], NOW);
    expect([i?.note, i?.tone]).toEqual(["timed_out · repo-audit", "critical"]);
  });
  it("asks for every finished status the facets name, and no filter when there is none", () => {
    expect(finishedStatuses({ running: 3, success: 9, failed: 1 })).toBe("failed,success");
    expect(finishedStatuses({ running: 3 })).toBe("");
    expect(finishedStatuses({})).toBe("");
  });
});
