import { expect, test } from "vitest";
import fixture from "../../fixtures/live/runs-recent.json";

test("runs-recent aggregates are derived from its runs", () => {
  const pipelines: Record<string, number> = {};
  const statuses: Record<string, number> = {};

  for (const run of fixture.runs) {
    pipelines[run.pipeline] = (pipelines[run.pipeline] ?? 0) + 1;
    statuses[run.status] = (statuses[run.status] ?? 0) + 1;
  }

  expect(fixture.total).toBe(fixture.runs.length);
  expect(fixture.pipelines).toEqual(pipelines);
  expect(fixture.statuses).toEqual(statuses);
});
