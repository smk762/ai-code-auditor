import { describe, expect, it } from "vitest";
import { backlogChange, openOf, recent, totalOf } from "./history/trend";
import { canHandOver, packSlug } from "./packs";
import { groupsOfStatus, OPEN_WORK, shownGroups, toggled } from "./show";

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
  it("spells a repo as a pack id does", () => {
    expect(packSlug("forge")).toBe("forge");
    expect(packSlug("Argus_Core")).toBe("argus-core");
    expect(packSlug("-My.Repo-")).toBe("my-repo");
    expect(packSlug("a".repeat(40))).toHaveLength(32);
  });
});

describe("the trend", () => {
  const night = (date: string, todo: number) => ({ date, todo, in_flight: 1, unverified: 2 });
  it("adds up the last weeks only", () => {
    const week = (n: number) => ({ week: `2026-11-0${n}`, resolved: n, wontfix: 1, obsolete: 0 });
    expect(recent([week(1), week(2), week(3)], 2)).toEqual({ resolved: 5, wontfix: 2, obsolete: 0 });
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
