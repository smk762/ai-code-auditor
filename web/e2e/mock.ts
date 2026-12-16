import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, type Page, test as base } from "@playwright/test";

const DIR = join(import.meta.dirname, "..", "fixtures");
const INDEX = JSON.parse(readFileSync(join(DIR, "index.json"), "utf8")) as Record<string, string>;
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
  /** Every API request made, as "METHOD /path?query". */
  calls: string[];
};

/** Tests run with every API path answered from fixtures/. One with no fixture is a 404, and any script error, refused
 *  inline script or uncaught rejection in the page fails the test. */
export const test = base.extend<{ api: Mock }>({
  api: [async ({ page }, use) => {
    const own = new Map<string, { json?: unknown; status?: number }>();
    const calls: string[] = [];
    const problems: string[] = [];
    page.on("pageerror", (e) => problems.push(String(e)));
    page.on("console", (m) => { if (/Content Security Policy|Hydration|hydrat/i.test(m.text())) problems.push(m.text()); });
    await page.route(/\/(audit|mcp|docs|reports)(\/|$|\?)/, async (route) => {
      const url = new URL(route.request().url());
      calls.push(`${route.request().method()} ${url.pathname}${url.search}`);
      const mine = own.get(url.pathname);
      const name = fixtureFor(url);
      if (mine) await route.fulfill({ status: mine.status ?? 200, contentType: "application/json", body: JSON.stringify(mine.json ?? {}) });
      else if (name) await route.fulfill({ contentType: "application/json", body: body(name) });
      else await route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: `no fixture for ${url.pathname}` }) });
    });
    await use({ answer: (path, reply) => { own.set(path, reply); }, calls });
    expect(problems).toEqual([]);
  }, { auto: true }],
});

export { expect };
export const fixture = <T>(name: string) => JSON.parse(body(name)) as T;
export const rows = (page: Page) => page.locator("table.rows tbody tr");
