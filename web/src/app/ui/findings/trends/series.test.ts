import { describe, expect, it } from "vitest";
import { change, leftToDo, packWork, series, type Point, type Trends } from "./series";

const run = (run_id: string, by_repo: Record<string, Record<string, number>>, more: Partial<Trends["history"][number]> = {}) => ({
  run_id, started_at: null, pipeline: "repo-audit", scanned_repos: Object.keys(by_repo), by_repo, new_repos: [], unreviewed: {}, wontfix: {}, ...more,
}) as Trends["history"][number];

const history = [
  run("r1", { forge: { HIGH: 3, LOW: 2 } }),
  run("r2", { forge: { HIGH: 2 }, harbour: { HIGH: 4, INFO: 3 } }, { new_repos: ["harbour"], unreviewed: { forge: 2, harbour: 1 } }),
];

const both = (repo: string) => series(history, repo) as [Point, Point];

describe("the findings trend", () => {
  it("leaves a repo scanned for the first time out of the change", () => {
    const [a, b] = both("");
    expect([a.total, b.total, b.added]).toEqual([5, 9, 7]);
    expect(change(b, a)).toBe(-3);
    expect(b.blind).toBe(3);
  });

  it("counts one repo alone", () => {
    const [a, b] = both("forge");
    expect([a.total, b.total, b.added, b.blind]).toEqual([5, 2, 0, 2]);
    expect(b.fresh).toEqual([]);
    expect(b.sev).toMatchObject({ CRITICAL: 0, HIGH: 2, LOW: 0 });
  });

  it("leaves wontfix out of every count: the total, the change, a repo's columns and a first scan", () => {
    const [a, b] = series([
      run("r1", { forge: { HIGH: 3, LOW: 2 } }, { wontfix: { forge: { HIGH: 1 } } }),
      run("r2", { forge: { HIGH: 3 }, harbour: { HIGH: 4 } }, { new_repos: ["harbour"], wontfix: { forge: { HIGH: 2 }, harbour: { HIGH: 1 } } }),
    ], "") as [Point, Point];
    expect([a.total, b.total, b.added, change(b, a)]).toEqual([4, 4, 3, -3]);
    expect(b.sev.HIGH).toBe(4);
    expect(b.by_repo).toEqual({ forge: { HIGH: 1 }, harbour: { HIGH: 3 } });
  });

  it("adds up pack work over repos", () => {
    const matrix = {
      forge: { by_status: { open: 2, resolved: 1 }, resolved_by_severity: { HIGH: 1 } },
      harbour: { by_status: { open: 1 }, resolved_by_severity: {} },
    } as unknown as Trends["pack_matrix"];
    expect(packWork(matrix, "")).toEqual({ status: { open: 3, resolved: 1 }, resolved: { HIGH: 1 } });
    expect(packWork(matrix, "harbour").resolved).toEqual({});
  });
});

describe("leftToDo", () => {
  it("leaves out findings whose pack is closed, and keeps those with no pack", () => {
    expect(leftToDo({ open: 282, claimed: 2, unverified: 4, resolved: 33, wontfix: 371, none: 4 }, 325)) // the total is already without wontfix
      .toEqual({ left: 292, closed: { resolved: 33, obsolete: 0 } });
  });
  it("is every finding when no pack is known", () => {
    expect(leftToDo({}, 12).left).toBe(12);
  });
});
