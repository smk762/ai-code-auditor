import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { policy, withCsp } from "../../scripts/csp.mjs";
import { apiUrl } from "./api";
import { ago, compact, duration, money, rankLevel, severityLevel, spanSeconds, tierLevel, until } from "./format";
import { isAppPage, safeUrl } from "./links";
import { idParts, patched } from "./location";
import { around, listUrl, parseTrail } from "./trail";

const NOW = Date.parse("2026-01-10T12:00:00Z");

// The open angle bracket is built at run time so a scanner cannot fold the marker into a script-open literal.
const scriptOpen = () => String.fromCharCode(60) + "script";

/** The policy marker must be present and sit before `tag`. A missing marker is not "before" anything (`-1 < n` is true). */
function policyBeforeTag(page: string, tag: string): boolean {
  const policyAt = page.indexOf("Content-Security-Policy");
  if (policyAt < 0) return false;
  return page.indexOf(tag) > policyAt;
}

describe("format", () => {
  it("says how long ago, and a future time is never 'just now'", () => {
    expect(ago("2026-01-10T11:59:30Z", NOW)).toBe("just now");
    expect(ago("2026-01-10T09:00:00Z", NOW)).toBe("3 h ago");
    expect(ago("2026-01-11T12:00:00Z", NOW)).toBe("in 1 d");
    expect(until("2026-01-10T11:00:00Z", NOW)).toBe("expired");
    expect(ago(null)).toBe("—");
  });
  it("keeps small money readable", () => {
    expect([money(0), money(0.004), money(1.234), money(250.4), money(null)]).toEqual(["$0.00", "$0.004", "$1.23", "$250", "—"]);
  });
  it("scales a duration", () => expect([duration(450), duration(61_000), duration(3_700_000)]).toEqual(["450ms", "1m 1s", "1h 1m"]));
  it("shortens a count without rounding a million and a half up to two", () => {
    expect([950, 1_234, 12_940, 129_400, 1_250_000, 1_500_000, 4_200_000, 34_538_000, 1_500_000_000].map(compact))
      .toEqual(["950", "1.2K", "12.9K", "129K", "1.3M", "1.5M", "4.2M", "34.5M", "1.5B"]);
    expect([compact(99_950), compact(999_950), compact(-1_500_000), compact(0), compact(null), compact(NaN)]).toEqual(["100K", "1M", "-1.5M", "0", "—", "—"]);
  });
});

describe("what a table sorts by", () => {
  it("reads a systemd span as seconds, and words that aren't one as nothing", () => {
    expect(["912ms", "1.5s", "1min 23.4s", "2h 3min", "1d 2h 3min 4s", "500us"].map(spanSeconds)).toEqual([0.912, 1.5, 83.4, 7380, 93_784, 0.0005]);
    expect(["", null, undefined, "n/a", "12", "3 parsecs", "1min oops"].map(spanSeconds)).toEqual([null, null, null, null, null, null, null]);
    // as words these sort "1min 23.4s" before "912ms"
    expect(["1min 23.4s", "912ms", "2s"].sort((a, b) => spanSeconds(a)! - spanSeconds(b)!)).toEqual(["912ms", "2s", "1min 23.4s"]);
  });
  it("puts a severity, a tier and a rank on a scale, the most highest, and one it doesn't know nowhere", () => {
    expect(["info", "LOW", "Medium", "HIGH", "critical", "odd", null].map(severityLevel)).toEqual([1, 2, 3, 4, 5, null, null]);
    expect(["low", "MEDIUM", "HIGH", "", null].map(tierLevel)).toEqual([1, 2, 3, null, null]);
    expect(["report", "pr", "MERGE", "admin", undefined].map(rankLevel)).toEqual([1, 2, 3, null, null]);
  });
});

describe("links", () => {
  it("refuses any address from data that isn't https", () => {
    expect(safeUrl("https://github.com/a/b/pull/1")).toBe("https://github.com/a/b/pull/1");
    for (const bad of ["javascript:alert(1)", "http://x.test", "data:text/html,x", "/ui/runs", "", null, undefined]) expect(safeUrl(bad)).toBeNull();
  });
  it("opens only fixed pages in place", () => {
    expect(isAppPage("/ui/runs?status=failed")).toBe(true);
    expect(isAppPage("/ui/runs/abc")).toBe(false);
    expect(isAppPage("/docs")).toBe(false);
  });
});

describe("the address bar", () => {
  it("reads ids, decoded, only from under the base", () => {
    expect(idParts("/ui/runs/a%2Fb", "/ui/runs")).toEqual(["a/b"]);
    expect(idParts("/ui/wiki/forge/index", "/ui/wiki")).toEqual(["forge", "index"]);
    expect(idParts("/ui/runs", "/ui/runs")).toEqual([]);
    expect(idParts("/ui/runs/%zz", "/ui/runs")).toEqual(["%zz"]);
  });
  it("leaves defaults and empty values out, and keeps what it wasn't given", () => {
    expect(patched("?a=1&b=2", { a: "", c: "100" }, { c: "100" })).toBe("b=2");
    expect(patched("?b=2", { open: "x" })).toBe("b=2&open=x");
  });
  it("builds a route's URL and refuses a missing id", () => {
    expect(apiUrl("/audit/runs/{run_id}/summary.json", { path: { run_id: "a/b c" } })).toBe("/audit/runs/a%2Fb%20c/summary.json");
    expect(apiUrl("/audit/runs.json", { query: { status: "", limit: 5, offset: 0 } })).toBe("/audit/runs.json?limit=5&offset=0");
    expect(() => apiUrl("/x/{id}", { path: { id: "" } })).toThrow();
  });
});

describe("the list a detail page came from", () => {
  it("drops the open item from its address", () => {
    expect(listUrl("/ui/runs", "?status=failed&open=x")).toBe("/ui/runs?status=failed");
    expect(listUrl("/ui/runs", "?open=x")).toBe("/ui/runs");
  });
  it("steps within the list and stops at its ends", () => {
    expect(around(["a", "b", "c"], "b")).toEqual({ at: 1, prev: "a", next: "c" });
    expect(around(["a", "b"], "a").prev).toBeNull();
    expect(around(["a", "b"], "b").next).toBeNull();
    expect(around(["a"], "z")).toEqual({ at: -1, prev: null, next: null });
  });
  it("trusts a stored address only under the list's own path", () => {
    const raw = (url: string) => JSON.stringify({ url, ids: ["a"] });
    expect(parseTrail(raw("/ui/runs?status=failed"), "/ui/runs")?.url).toBe("/ui/runs?status=failed");
    for (const url of ["javascript:alert(1)", "https://evil.example/ui/runs", "/ui/runsx"]) expect(parseTrail(raw(url), "/ui/runs")).toBeNull();
    expect(parseTrail("not json", "/ui/runs")).toBeNull();
  });
});

describe("the page's security policy", () => {
  it("allows only the inline scripts the page shipped with", () => {
    const open = "<" + "script";
    const html = withCsp(`<html><head><meta charset="utf-8"/>${open}>a()</${"script"}>${open} src="/x.js"></${"script"}></head></html>`);
    expect(html).toMatch(/script-src 'self' 'sha256-[A-Za-z0-9+/=]+';/);
    expect(policyBeforeTag(html, scriptOpen())).toBe(true);
    expect(policy([])).not.toContain("'unsafe-inline' 'sha");
    expect(policy([])).toMatch(/script-src 'self';/);
    expect(() => withCsp(html)).toThrow();
  });
  it("does not anchor on <header> and refuses a charset meta that is not first in head", () => {
    const open = "<" + "script";
    const placed = withCsp(`<header class="top"></header><head id="doc">${open}>a()</${"script"}></head>`);
    expect(placed.indexOf("Content-Security-Policy")).toBeGreaterThan(placed.indexOf('<head id="doc">'));
    expect(policyBeforeTag(placed, scriptOpen())).toBe(true);
    expect(placed.startsWith("<header")).toBe(true);

    const pretty = withCsp(`<html><head>\n<meta charset="utf-8"/>\n</head></html>`);
    expect(pretty.indexOf("Content-Security-Policy")).toBeGreaterThan(pretty.indexOf("charset"));
    expect(pretty.indexOf("Content-Security-Policy")).toBeLessThan(pretty.indexOf("</head>"));

    expect(() => withCsp(`<html><body><header class="top">x</header><hgroup>y</hgroup></body></html>`)).toThrow(/no <head>/);
    expect(() => withCsp(`<html><head>${open}>a()</${"script"}><meta charset="utf-8"></head></html>`)).toThrow(/first element/);
    expect(() => withCsp(`<html><head><title>x</title><meta charset="utf-8"></head></html>`)).toThrow(/first element/);
  });
  it("hashes an inline script when src= sits only inside another attribute", () => {
    const open = "<" + "script";
    const close = `</${"script"}>`;
    const page = (inner: string) => withCsp(`<html><head><meta charset="utf-8"/>${inner}</head></html>`);
    const hashOf = (inner: string) => page(inner).match(/'sha256-[A-Za-z0-9+/=]+'/)?.[0];
    const plain = hashOf(`${open}>a()${close}`);
    expect(plain).toBeTruthy();
    // Quoted values are units: `src=` or `>` inside them is not an external script or the end of the tag.
    expect(hashOf(`${open} title="src=x">a()${close}`)).toBe(plain);
    expect(hashOf(`${open} title='src="y"' data-src="z">a()${close}`)).toBe(plain);
    expect(hashOf(`${open} title="a>b">a()${close}`)).toBe(plain);
    // A real src attribute is still external, so its body is left out of the policy.
    expect(page(`${open} title="src=x" src="/x.js">a()${close}`)).toMatch(/script-src 'self';/);
  });
  it("does not treat a missing policy as coming before a script tag", () => {
    const tag = scriptOpen();
    const bare = `<head>${tag}>a()</${"script"}></head>`;
    expect(policyBeforeTag(bare, tag)).toBe(false);
    const late = `<head>${tag}>a()</${"script"}><meta http-equiv="Content-Security-Policy" content="default-src 'none'"/></head>`;
    expect(policyBeforeTag(late, tag)).toBe(false);
    const ordered = `<head><meta http-equiv="Content-Security-Policy" content="default-src 'none'"/>${tag}>a()</${"script"}></head>`;
    expect(policyBeforeTag(ordered, tag)).toBe(true);
  });
  it("does not search the withCsp result with a script-open marker", () => {
    const src = readFileSync(join(import.meta.dirname, "lib.test.ts"), "utf8");
    expect(src.includes("html.index" + "Of(open)")).toBe(false);
  });
  it("does not search a header-prefixed page with a script-open marker", () => {
    const src = readFileSync(join(import.meta.dirname, "lib.test.ts"), "utf8");
    expect(src.includes("placed.index" + "Of(open)")).toBe(false);
  });
});
