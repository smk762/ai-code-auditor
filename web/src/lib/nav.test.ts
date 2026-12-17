import { existsSync, readdirSync } from "node:fs";
import { join, relative, sep } from "node:path";
import { describe, expect, it } from "vitest";
import { ICONS } from "@/components/Icon";
import { DYNAMIC, REDIRECTS, resolveFile, STATIC } from "../../routes.mjs";
import { locations, redirects } from "../../scripts/nginx-routes.mjs";
import { GROUPS, LEFT_OUT, locate } from "./nav";

const APP = join(import.meta.dirname, "..", "app");

/** Every page in src/app, as its address: `ui/runs/[id]/page.tsx` → `/ui/runs/[id]`. */
const PAGES = readdirSync(APP, { recursive: true, encoding: "utf8" })
  .filter((f) => f.split(sep).at(-1) === "page.tsx")
  .map((f) => `/${relative(APP, join(APP, f)).split(sep).slice(0, -1).join("/")}`);
const FIXED = PAGES.filter((p) => !p.includes("["));
const IN_MENU = new Set(GROUPS.flatMap((g) => g.items).flatMap((i) => [i.href, ...(i.children ?? []).map((c) => c.href)]));
const OUT = new Set(LEFT_OUT.map((l) => l.path));

describe("the menu", () => {
  it("holds every page, or the left-out list says why not", () => {
    expect(PAGES.length).toBeGreaterThan(0);
    const missing = FIXED.filter((p) => !IN_MENU.has(p) && !OUT.has(p));
    const detail = DYNAMIC.filter(({ base }) => ![...OUT].some((o) => o.startsWith(`${base}/{`)));
    expect(missing).toEqual([]);
    expect(detail).toEqual([]);
    for (const l of LEFT_OUT) expect(l.why, l.path).not.toBe("");
  });

  it("lists nothing twice across items, and no page as both shown and left out", () => {
    const items = GROUPS.flatMap((g) => g.items).map((i) => i.href);
    expect(new Set(items).size).toBe(items.length);
    expect([...IN_MENU].filter((h) => OUT.has(h))).toEqual([]);
  });

  it("has an icon for every item", () => {
    expect(GROUPS.flatMap((g) => g.items).filter((i) => !(i.icon in ICONS)).map((i) => i.icon)).toEqual([]);
  });

  it("marks the deepest entry a page is under", () => {
    const at = (p: string) => { const x = locate(p); return x && [x.group.label, x.item.label, x.child?.label]; };
    expect(at("/")).toEqual(["Review", "Overview", undefined]);
    expect(at("/ui/packs/abc")).toEqual(["Agents", "Work", "Packs"]);
    expect(at("/ui/work")).toEqual(["Agents", "Work", "Packs"]);
    expect(at("/ui/topology")).toEqual(["Operations", "Architecture", "Topology"]);
    expect(at("/ui/trust/policy")?.[1]).toBe("Trust policy");
    expect(at("/ui/trust/comparisons")).toEqual(["Agents", "Trust", "Comparisons"]);
    expect(at("/ui/nothing-here")).toBeNull();
    expect(at("/ui/runsabc")).toBeNull();
  });
});

/** Every page address the API served before the app existed: links to them have been handed out. */
const OLD = [
  "/", "/ui", "/ui/runs", "/ui/runs/x", "/ui/findings", "/ui/repos", "/ui/work", "/ui/packs", "/ui/packs/x", "/ui/wiki",
  "/ui/wiki/x/y", "/ui/night", "/ui/architecture", "/ui/mcp", "/ui/pack-savings", "/ui/trust", "/ui/trust/policy",
  "/ui/trust/comparisons", "/ui/cost", "/ui/outcome-labels", "/ui/recurrence-labels", "/ui/harm-labels",
  "/ui/introduced-labels", "/ui/class-review", "/ui/class-relabel", "/ui/class-gold", "/ui/repro-labels",
  "/ui/reports/x.md", "/ui/topology", "/ui/timers", "/audit/usage", "/audit/prs", "/audit/agents/usage", "/audit/agents/tokens",
  "/ui/trust/tagging", "/ui/trust/evidence", "/ui/trust/activity",
  "/ui/usage/forecast",
];

describe("old addresses", () => {
  const files = new Set([...STATIC.map((p) => (p === "/" ? "/index.html" : `${p}.html`)), ...DYNAMIC.map((d) => `${d.base}${"/_".repeat(d.depth)}.html`)]);
  it.each(OLD)("%s still leads to a page", (old) => {
    expect(files.has(resolveFile(REDIRECTS[old] ?? old, (f) => files.has(f)) ?? "")).toBe(true);
  });
  it("redirects only to pages, in nginx too, and leaves the data routes alone", () => {
    for (const to of Object.values(REDIRECTS)) expect(STATIC).toContain(to);
    // reading only: POST /audit/agents/tokens issues a token
    expect(redirects({ "/audit/agents/tokens": "/ui/agents/tokens" })).toBe(
      "location = /audit/agents/tokens { if ($request_method ~ ^(GET|HEAD)$) { return 302 /ui/agents/tokens$is_args$args; }" +
      " proxy_pass $audit_api; include /etc/nginx/audit-proxy.conf; }\n");
    expect(() => redirects({ "/a;b": "/ui" })).toThrow();
  });
});

describe("routes.mjs", () => {
  it("lists exactly the fixed pages", () => expect([...STATIC].sort()).toEqual(FIXED.sort()));
  it("lists exactly the pages with an id", () => {
    const want = PAGES.filter((p) => p.includes("[")).map((p) => {
      const parts = p.split("/");
      const i = parts.findIndex((x) => x.startsWith("["));
      return `${parts.slice(0, i).join("/")}:${parts.length - i}`;
    });
    expect(DYNAMIC.map((d) => `${d.base}:${d.depth}`).sort()).toEqual(want.sort());
  });

  it("finds a page's file, the placeholder for an id, and nothing else", () => {
    const files = new Set(["/index.html", "/ui/runs.html", "/ui/runs/_.html", "/_next/a.js"]);
    const of = (p: string) => resolveFile(p, (f) => files.has(f));
    expect(of("/")).toBe("/index.html");
    expect(of("/ui/runs")).toBe("/ui/runs.html");
    expect(of("/ui/runs/")).toBe("/ui/runs.html");
    expect(of("/ui/runs/nightly-1")).toBe("/ui/runs/_.html");
    expect(of("/ui/runs/a/b")).toBeNull();
    expect(of("/ui/other")).toBeNull();
    expect(of("/_next/a.js")).toBe("/_next/a.js");
  });

  it("serves a base with ids at two depths", () => {
    const files = new Set(["/ui/wiki.html", "/ui/wiki/_.html", "/ui/wiki/_/_.html"]);
    const of = (p: string) => resolveFile(p, (f) => files.has(f));
    expect(["/ui/wiki", "/ui/wiki/forge", "/ui/wiki/forge/overview", "/ui/wiki/forge/overview/x"].map(of))
      .toEqual(["/ui/wiki.html", "/ui/wiki/_.html", "/ui/wiki/_/_.html", null]);
    const rules = locations(DYNAMIC).split("\n").filter((l) => l.includes("^/ui/wiki/"));
    expect(rules.map((l) => l.split(" ")[2])).toEqual(["^/ui/wiki/[^/]+$", "^/ui/wiki/[^/]+/[^/]+$"]);
  });
});

it("the app folder is where this test looks", () => expect(existsSync(join(APP, "layout.tsx"))).toBe(true));

it("nginx gets one rule per page with an id", () => {
  expect(locations([{ base: "/ui/wiki", depth: 2 }])).toContain("location ~ ^/ui/wiki/[^/]+/[^/]+$ { try_files $uri $uri.html /ui/wiki/_/_.html =404;");
  expect(locations(DYNAMIC).trim().split("\n").length).toBe(DYNAMIC.length);
  expect(() => locations([{ base: "/ui/x; }", depth: 1 }])).toThrow();
});
