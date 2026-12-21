import { expect, test } from "vitest";
import { nextUnit, sitePath, type Unit, untilRun } from "./timers";

const NOW = Date.parse("2026-11-20T14:00:00Z");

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
  for (const bad of ["//elsewhere.example/x", "https://elsewhere.example", "javascript:alert(1)", "", null]) expect(sitePath(bad)).toBeNull();
});
