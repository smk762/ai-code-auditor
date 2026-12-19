import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, type Page, test as base } from "@playwright/test";

const DIR = join(import.meta.dirname, "..", "fixtures");
/** Each area's index.json: `<area>/<file>` → the request it answers. */
const INDEX: Record<string, string> = Object.fromEntries(readdirSync(DIR).flatMap((area) =>
  Object.entries(JSON.parse(readFileSync(join(DIR, area, "index.json"), "utf8")) as Record<string, string>)
    .map(([file, path]) => [`${area}/${file}`, path])));
const body = (name: string) => readFileSync(join(DIR, name), "utf8");

/** The fixture for a request: the same path, and the entry whose query values all match, most exact first. */
export function fixtureFor(url: URL): string | null {
  const fits = Object.entries(INDEX).filter(([, p]) => {
    const want = new URL(p, "http://x");
    return want.pathname === url.pathname && [...want.searchParams].every(([k, v]) => url.searchParams.get(k) === v);
  });
  const exact = (p: string) => new URL(p, "http://x").searchParams.size;
  return fits.sort((a, b) => exact(b[1]) - exact(a[1]))[0]?.[0] ?? null;
}

export type Mock = {
  /** Answer one path from now on with this body (or status), in place of its fixture. */
  answer: (path: string, reply: { json?: unknown; status?: number }) => void;
  /** Every API request the page made, as "METHOD /path?query". The alert bar's, the same on every page, is left out. */
  calls: string[];
  /** The JSON bodies of the writes, in order. */
  sent: unknown[];
};

/** Tests run with every API path answered from fixtures/. One with no fixture is a 404, and any script error, refused
 *  inline script or uncaught rejection in the page fails the test. */
export const test = base.extend<{ api: Mock }>({
  api: [async ({ page }, use) => {
    const own = new Map<string, { json?: unknown; status?: number }>();
    const calls: string[] = [];
    const sent: unknown[] = [];
    const problems: string[] = [];
    page.on("pageerror", (e) => problems.push(String(e)));
    page.on("console", (m) => { if (/Content Security Policy|Hydration|hydrat/i.test(m.text())) problems.push(m.text()); });
    await page.route(/^https?:\/\/[^/]+\/(audit|mcp|docs|reports)(\/|$|\?)/, async (route) => {
      if (route.request().isNavigationRequest()) return route.fallback(); // a page's old address: the server's to redirect
      const url = new URL(route.request().url());
      if (url.pathname !== "/audit/alerts.json") calls.push(`${route.request().method()} ${url.pathname}${url.search}`);
      if (route.request().method() !== "GET") sent.push(route.request().postDataJSON());
      const mine = own.get(url.pathname);
      const name = route.request().method() === "GET" ? fixtureFor(url) : null; // a write is answered only by answer()
      if (mine) await route.fulfill({ status: mine.status ?? 200, contentType: "application/json", body: JSON.stringify(mine.json ?? {}) });
      else if (name) await route.fulfill({ contentType: "application/json", body: body(name) });
      else await route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: `no fixture for ${url.pathname}` }) });
    });
    await use({ answer: (path, reply) => { own.set(path, reply); }, calls, sent });
    expect(problems).toEqual([]);
  }, { auto: true }],
});

export { expect };
export const fixture = <T>(name: string) => JSON.parse(body(name)) as T;
export const rows = (page: Page) => page.locator("table.rows tbody tr");
