import { describe, expect, it } from "vitest";
import { completed, hitPath, hitRows, menuRows, readRecent, unfence, withRecent } from "./search";

describe("the search box", () => {
  it("finds menu pages, best match first, and none for a filter", () => {
    expect(menuRows("run")[0]?.url).toBe("/ui/runs");
    expect(menuRows("labelling").length).toBeGreaterThan(1); // by group
    expect(menuRows("repo:forge")).toEqual([]);
    expect(menuRows("  ")).toEqual([]);
  });

  it("takes the agents' fence off a title, whatever its length, and leaves other text alone", () => {
    expect(unfence("```untrusted-repo-data\nA title\n```")).toBe("A title");
    expect(unfence("````untrusted-repo-data\nA ``` in it\n````")).toBe("A ``` in it");
    expect(unfence("plain")).toBe("plain");
  });

  it("links a hit only inside this app", () => {
    expect(hitPath("https://audit.example/ui/wiki/forge/index#a")).toBe("/ui/wiki/forge/index#a");
    for (const bad of ["https://evil.example/x", "javascript:alert(1)", "", "/audit/packs/x"]) expect(hitPath(bad)).toBe("");
  });

  it("leaves out hits already listed, and repeats", () => {
    const hits = [{ url: "/ui/packs/a", title: "A" }, { url: "/ui/packs/b", title: "B" }, { url: "/ui/packs/b", title: "B" }];
    expect(hitRows(hits, new Set(["/ui/packs/a"])).map((r) => r.url)).toEqual(["/ui/packs/b"]);
  });

  it("completes only the part being typed", () => {
    expect(completed("leak sev", "severity:")).toBe("leak severity:");
    expect(completed("leak repo:fo", "repo:forge")).toBe("leak repo:forge ");
  });

  it("keeps the last eight opened, newest first, once each, and only addresses on this site", () => {
    let raw = "";
    for (let i = 0; i < 10; i++) raw = withRecent(raw, { title: `t${i}`, note: "", url: `/ui/runs/${i}` });
    raw = withRecent(raw, { title: "t5", note: "", url: "/ui/runs/5" });
    expect(readRecent(raw).map((r) => r.title)).toEqual(["t5", "t9", "t8", "t7", "t6", "t4", "t3", "t2"]);
    expect(readRecent(JSON.stringify([{ title: "x", url: "//evil.example" }, { title: "y", url: "javascript:1" }]))).toEqual([]);
    expect(readRecent("not json")).toEqual([]);
  });
});
