import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { Page } from "@playwright/test";
import { expect, test } from "./mock";

// Moving between pages keeps every stylesheet the session has loaded, so one area's rule can restyle another's marks
// (a bar here once took its width from a rule of the page visited before). Each page of the menu is measured on a
// load of its own, then again at the end of one session that has been through them all.
type Item = { href: string; children?: { href: string }[] };
const NAV = JSON.parse(readFileSync(join(import.meta.dirname, "..", "src", "lib", "nav.json"), "utf8")) as { groups: { items: Item[] }[] };
const PAGES = NAV.groups.flatMap((g) => g.items).filter((i) => i.href === "/" || i.href.startsWith("/ui/"))
  .flatMap((i) => [i.href, ...(i.children ?? []).map((c) => c.href).filter((h) => h !== i.href)]);

/** The size of every mark in the page's body: bars, meters, keys, charts, drawings, headline numbers. */
const marks = (page: Page) => page.evaluate(() => [...document.querySelectorAll(
  "main :is([role='img'], .track, .fill, .meter, .legend, .bars, .dot, canvas, svg:not(.lucide), .kpi, table)")]
  .map((el) => {
    const r = el.getBoundingClientRect();
    return `${el.tagName.toLowerCase()}.${String(el.getAttribute("class") ?? "").trim().replace(/\s+/g, ".")} ${Math.round(r.width)}x${Math.round(r.height)}`;
  }));

/** Go to a page as a person does: by its link in the menu, opening its sub-menu when the link is in one. */
async function go(page: Page, href: string) {
  const link = page.locator(`#sidebar .side-scroll a[href="${href}"]`).first();
  if (!(await link.isVisible())) {
    const more = page.locator("#sidebar li").filter({ has: link }).first().locator(".side-more");
    await more.click();
  }
  await link.click();
  await expect(page).toHaveURL((u) => u.pathname === href);
}

test("no page's marks change size after a walk through every other page", async ({ page }) => {
  test.setTimeout(240_000);
  await page.clock.setFixedTime(new Date("2026-12-03T09:30:00Z"));
  expect(PAGES.length).toBeGreaterThan(40);

  const fresh = new Map<string, string[]>();
  for (const href of PAGES) {
    await page.goto(href);
    await page.waitForLoadState("networkidle");
    let last = await marks(page);
    await expect.poll(async () => { const was = last; last = await marks(page); return last.join("\n") === was.join("\n"); }, { intervals: [150] }).toBe(true);
    fresh.set(href, last);
  }
  expect([...fresh.values()].filter((m) => m.length).length).toBeGreaterThan(30);

  await page.goto("/");
  for (const href of PAGES) await go(page, href); // every area's stylesheet is now loaded
  for (const href of PAGES) {
    await go(page, href);
    await expect.poll(() => marks(page), { message: `the marks of ${href} after the walk` }).toEqual(fresh.get(href));
  }
});
