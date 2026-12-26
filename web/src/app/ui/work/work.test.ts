import { describe, expect, it } from "vitest";
import { backlogChange, openOf, recent, totalOf } from "./history/trend";
import { modelColours, modelsOf, nightsInOrder } from "./pack-loop/nights";
import { canHandOver } from "./packs";
import { groupOf, GROUP_TOKEN, GROUPS, groupsOfStatus, OPEN_WORK, shownGroups, toggled } from "./show";

describe("the statuses shown", () => {
  it("come from the address, then this browser, then are the open ones", () => {
    expect(shownGroups("", "")).toEqual(["todo", "in_flight", "unverified"]);
    expect(shownGroups("", "resolved")).toEqual(["resolved"]);
    expect(shownGroups("wontfix,todo", "resolved")).toEqual(["todo", "wontfix"]);
    expect(shownGroups("nonsense", "")).toEqual([...OPEN_WORK]);
  });
  it("follow a link from the packs list this page replaced", () => {
    expect(groupsOfStatus("open")).toBe("todo");
    expect(groupsOfStatus("claimed,in_progress,wontfix")).toBe("in_flight,wontfix,duplicate");
    expect(groupsOfStatus("all").split(",")).toHaveLength(7);
    expect(groupsOfStatus("nonsense")).toBe("");
    expect(groupsOfStatus("constructor")).toBe("");
    expect(groupsOfStatus("toString")).toBe("");
    expect(groupsOfStatus("__proto__")).toBe("");
  });
  it("keep at least one", () => {
    expect(toggled(["todo"], "todo")).toEqual(["todo"]);
    expect(toggled(["todo", "resolved"], "todo")).toEqual(["resolved"]);
    expect(toggled(["todo"], "obsolete")).toEqual(["todo", "obsolete"]);
  });
  it("never hands over world-model reference packs", () => {
    expect(canHandOver("open", "nightly")).toBe(true);
    expect(canHandOver("unverified", "diff_audit")).toBe(true);
    expect(canHandOver("open", "world_model")).toBe(false);
    expect(canHandOver("claimed", "nightly")).toBe(false);
  });
});

describe("the trend", () => {
  const night = (date: string, todo: number) => ({ date, todo, in_flight: 1, unverified: 2 });
  it("adds up the last weeks only", () => {
    const week = (n: number) => ({ week: `2026-11-0${n}`, resolved: n, wontfix: 1, obsolete: 0 });
    expect(recent([week(1), week(2), week(3)], 2)).toEqual({ resolved: 5, wontfix: 2, obsolete: 0 });
    expect(recent([week(1), week(2), week(3)], 0)).toEqual({ resolved: 0, wontfix: 0, obsolete: 0 });
    expect(recent([week(1), week(2), week(3)], -1)).toEqual({ resolved: 0, wontfix: 0, obsolete: 0 });
    expect(totalOf(week(3))).toBe(4);
    expect(recent([], 4).resolved).toBe(0);
  });
  it("compares with the first night inside the window", () => {
    expect(openOf(night("2026-12-01", 5))).toBe(8);
    expect(backlogChange([night("2026-10-01", 99), night("2026-12-01", 5), night("2026-12-15", 2)], 28)).toEqual({ by: -3, since: "2026-12-01" });
    expect(backlogChange([night("2026-12-15", 2)], 28)).toBeNull();
    expect(backlogChange([], 28)).toBeNull();
  });
});

describe("a status's group and colour", () => {
  it("names the group of a status met outside the queue", () => {
    expect(groupOf("open")).toBe("todo");
    expect(groupOf("in_progress")).toBe("in_flight");
    expect(groupOf("wontfix")).toBe("wontfix");
    expect(groupOf("all")).toBeUndefined();
    expect(groupOf("constructor")).toBeUndefined();
  });
  it("gives every group a colour of its own", () => {
    expect(new Set(GROUPS.map(([g]) => GROUP_TOKEN[g])).size).toBe(GROUPS.length);
  });
});

describe("the pack loop's nights", () => {
  const tally = { sessions: 1, spent: 1, resolved: 1, prs: 1 };
  const night = (date: string, by_model: Record<string, typeof tally> = {}) => ({ ...tally, date, preflight_skipped: 0, by_model, by_billing: {} });
  it("keep a place for a night that never ran, oldest first", () => {
    const days = nightsInOrder([night("2026-12-12"), night("2026-12-10")]);
    expect(days.map((d) => d.date)).toEqual(["2026-12-10", "2026-12-11", "2026-12-12"]);
    expect(days.map((d) => !!d.night)).toEqual([true, false, true]);
    expect(nightsInOrder([])).toEqual([]);
  });
  it("keep the newest nights when history spans more than 400 days", () => {
    // 2025-01-01 to 2026-02-10 is 406 days: the window holds the newest 400, so the oldest night is left out
    const days = nightsInOrder([night("2026-02-10"), night("2025-01-01")]);
    expect(days).toHaveLength(400);
    expect(days[0]?.date).toBe("2025-01-07");
    expect(days[0]?.night).toBeUndefined();
    expect(days.at(-1)?.date).toBe("2026-02-10");
    expect(days.at(-1)?.night).toBeDefined();
    expect(days.filter((d) => d.night)).toHaveLength(1); // only the newest night is inside the window
  });
  it("give every stacked model a colour of its own", () => {
    const own = (m: string) => (m.startsWith("gemini-") ? "--series-5" : m.startsWith("opus") ? "--series-1" : "--neutral");
    // two of one family, and one the app doesn't know: the first by name keeps the family's colour, the others take free ones
    expect(modelColours(["gemini-neon", "made-up", "gemini-carbon", "opus"], own)).toEqual(["--series-2", "--series-3", "--series-5", "--series-1"]);
    expect(modelColours(["opus", "gemini-carbon", "made-up", "gemini-neon"], own)).toEqual(["--series-1", "--series-5", "--series-3", "--series-2"]); // whatever the order
    const many = modelColours(Array.from({ length: 7 }, (_, i) => `gemini-${i}`), own);
    expect(new Set(many).size).toBe(7);
    expect(many).not.toContain("--neutral"); // grey is left for "Other models"
  });
  it("list the models by what they spent", () => {
    expect(modelsOf([night("2026-12-10", { a: tally, b: { ...tally, spent: 3 } }), night("2026-12-11", { c: { ...tally, spent: 2 } })])).toEqual(["b", "c", "a"]);
  });
});
