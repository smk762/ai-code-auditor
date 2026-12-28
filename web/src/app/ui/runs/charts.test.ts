import { describe, expect, it } from "vitest";
import { runSeries, timeAxis, type RunPoint } from "./charts";

const HOUR = 3_600_000, DAY = 24 * HOUR;
const T = Date.parse("2026-01-28T02:00:00Z");

const point = (at: number, name: string, failed = false): RunPoint => ({ at, pipeline: "nightly", failed, value: 1, name });
type Line = { data: { x: number; y: number; name: string }[] };

describe("the runs charts' time axis", () => {
  it("stays within a day of a single run, instead of reaching years either way", () => {
    const a = timeAxis([T]);
    expect([a.min, a.max]).toEqual([T - DAY / 2, T + DAY / 2]);
    expect(a.ticks.length).toBeGreaterThan(1);
    for (const t of a.ticks) expect(t >= a.min && t <= a.max && new Date(t).getMinutes() === 0).toBe(true);
  });

  it("names a day once: over weeks its ticks are midnights whole days apart", () => {
    const a = timeAxis(Array.from({ length: 60 }, (_, i) => T - i * DAY));
    expect(a.ticks.length).toBeGreaterThan(2);
    expect(a.ticks.length).toBeLessThanOrEqual(7);
    for (const t of a.ticks) expect(new Date(t).getHours()).toBe(0);
    const words = a.ticks.map(a.label);
    expect(new Set(words).size).toBe(words.length);
    expect(a.min).toBeLessThan(T - 59 * DAY);
    expect(a.max).toBeGreaterThan(T);
  });

  it("over a few days ticks by the hour, a midnight named by its day and the rest by their time", () => {
    const a = timeAxis([T, T + 20 * HOUR, T + 55 * HOUR]);
    expect(a.ticks.length).toBeLessThanOrEqual(7);
    const midnights = a.ticks.filter((t) => new Date(t).getHours() === 0);
    expect(midnights.length).toBeGreaterThan(0);
    expect(new Set(midnights.map(a.label)).size).toBe(midnights.length);
    for (const t of a.ticks.filter((x) => !midnights.includes(x))) expect(a.label(t)).not.toBe(a.label(midnights[0] ?? 0));
  });

  it("has nothing to tick for no runs", () => {
    expect(timeAxis([]).ticks).toEqual([]);
  });
});

describe("the runs charts' points", () => {
  it("leaves out a run whose start time can't be read, and keeps the rest in order", () => {
    const series = runSeries({
      // the last run's start time can't be read: Number.isNaN(at), as Date.parse of a bad started_at gives
      points: [point(T + 2 * DAY, "c"), point(Number.NaN, "bad"), point(T, "a"), point(T + DAY, "b"), point(Number.NaN, "bad-failed", true)],
      pipelines: ["nightly"],
      format: String,
    });
    const lines = (series.make() as unknown as { data: { datasets: Line[] } }).data.datasets.map((d) => d.data);
    expect(lines.length).toBe(1); // the unreadable run's cross is left out too, so no failed dataset at all
    expect(lines[0]?.map((d) => d.name)).toEqual(["a", "b", "c"]);
    expect(lines[0]?.map((d) => d.x)).toEqual([T, T + DAY, T + 2 * DAY]);
  });
});
