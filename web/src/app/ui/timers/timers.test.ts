import { readFileSync } from "node:fs";
import { expect, test } from "vitest";
import { durations, nextUnit, readSchedule, resultTone, sitePath, type Unit, untilRun } from "./timers";

const NOW = Date.parse("2026-11-20T14:00:00Z");

test("a failed handoff handles the clipboard promise", () => {
  const source = readFileSync(new URL("./StandingAgents.tsx", import.meta.url), "utf8");
  expect(source).toMatch(/catch \(e\) \{[\s\S]*?await copying\.catch\(\(\) => false\)/);
});

test("the next run is the soonest still to come, in hours and minutes", () => {
  const unit = (name: string, next_run: string) => ({ unit: name, next_run }) as Unit;
  expect(nextUnit([unit("late", "2026-11-21T01:00:00+00:00"), unit("passed", "2026-11-20T13:00:00+00:00"), unit("none", ""), unit("soon", "2026-11-20T17:20:00+00:00")], NOW)?.unit).toBe("soon");
  expect(untilRun("2026-11-20T17:20:00Z", NOW)).toBe("in 3 h 20 min");
  expect(untilRun("2026-11-20T14:00:20Z", NOW)).toBe("in 1 min");
  expect(untilRun("", NOW)).toBe("—");
  expect(untilRun("not-a-date", NOW)).toBe("—");
});

test("a job's link is followed only within this site", () => {
  expect(sitePath("/ui/night")).toBe("/ui/night");
  for (const bad of ["//elsewhere.example/x", "/\\elsewhere.example/x", "/\t/elsewhere.example/x", "/\n/elsewhere.example/x", "/\r/elsewhere.example/x", "https://elsewhere.example", "javascript:alert(1)", "", null]) expect(sitePath(bad)).toBeNull();
});

test("a schedule is put in words only for the plain forms, and left as written for any other", () => {
  expect(readSchedule("*-*-* 05:00")).toBe("every day at 05:00");
  expect(readSchedule("*-*-* 09:30:00")).toBe("every day at 09:30");
  expect(readSchedule("Sun *-*-* 06:00")).toBe("every Sunday at 06:00");
  expect(readSchedule("hourly")).toBe("every hour, on the hour");
  expect(readSchedule("*:0/5")).toBe("every 5 minutes");
  // the snapshot holds the line as systemd prints it: "hourly" and "*:0/5" come back written out in full
  expect(readSchedule("*-*-* *:00:00")).toBe("every hour, on the hour");
  expect(readSchedule("*-*-* *:00/5:00")).toBe("every 5 minutes");
  for (const other of ["", "Mon..Fri *-*-* 05:00", "*-*-01 05:00", "*-*-* 05:00:30", "*-*-* 25:00", "*:0/0", "*:0/45", "*-*-* *:00/5:30", "*-*-* *:15:00", "Mon,Thu *-*-* 05:00", "*-*-* 05:00 UTC"]) expect(readSchedule(other)).toBeNull();
});

test("a job's trend is its finished runs' durations, oldest first", () => {
  const u = { runs: [{ result: "running", duration_s: null }, { result: "success", duration_s: 30 }, { result: "failed", duration_s: 12 }, { result: "skipped" }] } as unknown as Unit;
  expect(durations(u)).toEqual([12, 30]);
});

test("resultTone returns correct tone for known results and empty for unknown or prototype properties", () => {
  expect(resultTone("success")).toBe("ok");
  expect(resultTone("failed")).toBe("critical");
  expect(resultTone("running")).toBe("warn");
  expect(resultTone("unknown")).toBe("");
  expect(resultTone("constructor")).toBe("");
  expect(resultTone("toString")).toBe("");
  expect(resultTone("__proto__")).toBe("");
});
